#!/usr/bin/env python3
"""从 v1.6.3 备份归档恢复学习笔记上传文件（/app/data/uploads）。

用法：
    python scripts/restore_uploads.py --backup-dir /backup-src --list
    python scripts/restore_uploads.py --backup-dir /backup-src --verify --all
    python scripts/restore_uploads.py --backup-dir /backup-src \\
        --uploads-dir /tmp/drill/uploads --archive <文件名> --yes
    python scripts/restore_uploads.py --backup-dir /backup-src \\
        --manifest latest --uploads-dir /tmp/drill/uploads --yes
        # 从 manifest 里取同一套备份的上传归档，并对照同套数据库校验 PDF 引用

安全机制：
- 恢复前校验 SHA256（如有）与 tar 头，拒绝绝对路径、`..`、符号链接等可疑条目；
- 使用 --manifest 时：先对整份 manifest 做全量校验，再核对「同套数据库引用的 PDF」
  全部存在于该归档中，版本不匹配或引用缺失一律拒绝恢复；
- 先解压到目标同级的临时目录，成功后再改名替换；
- 目标已存在时，先把现有 uploads 打成 tar.gz 留底，并把原目录重命名为
  `<uploads>.replaced_<时间>`（不删除，供人工确认后手动清理）；
- 只写 --uploads-dir 指定目录，可用临时目录做隔离演练。

线上恢复请先停掉后端容器，避免 App 还在读写上传目录。
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sys
import tarfile
from datetime import datetime
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backup_system import (  # noqa: E402
    UPLOADS_PREFIX,
    BackupSet,
    _build_uploads_archive,
    check_db_archive_consistency,
    load_sets,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def resolve_dir(raw: str | None, default: Path) -> Path:
    if not raw:
        return default
    path = Path(raw)
    return path if path.is_absolute() else PROJECT_ROOT / path


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def expected_sha(path: Path) -> str | None:
    sidecar = path.parent / (path.name + ".sha256")
    if not sidecar.exists():
        return None
    try:
        return sidecar.read_text(encoding="utf-8").split()[0]
    except (OSError, IndexError, UnicodeDecodeError):
        return None


def list_archives(backup_dir: Path) -> list[Path]:
    return sorted(backup_dir.glob(f"{UPLOADS_PREFIX}*.tar.gz"))


def safe_members(archive: Path) -> list[tarfile.TarInfo]:
    """打开归档并检查条目；返回成员列表，可疑条目直接报错。"""
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
    for member in members:
        name = member.name.replace("\\", "/")
        pure = PurePosixPath(name)
        if pure.is_absolute() or ".." in pure.parts:
            raise ValueError(f"归档包含非法路径：{name}")
        if member.issym() or member.islnk():
            raise ValueError(f"归档包含链接条目（已拒绝）：{name}")
        if not (member.isfile() or member.isdir()):
            raise ValueError(f"归档包含非普通文件条目：{name}")
    return members


def verify_archive(archive: Path, verbose: bool = True) -> bool:
    problems: list[str] = []
    if not archive.exists() or archive.stat().st_size == 0:
        problems.append(f"归档缺失或为空：{archive}")
    else:
        want = expected_sha(archive)
        if want:
            got = sha256_file(archive)
            if got != want:
                problems.append(f"SHA256 不符：期望 {want[:12]}…，实际 {got[:12]}…")
        elif verbose:
            print(f"  ⚠ {archive.name} 没有 .sha256 校验文件，仅做归档头校验")
        try:
            members = safe_members(archive)
        except (tarfile.TarError, OSError, ValueError) as exc:
            problems.append(f"归档不可用：{exc}")
        else:
            if verbose:
                files = sum(1 for item in members if item.isfile())
                print(f"  ✓ {archive.name} 校验通过（{files} 个文件）")
    if problems:
        if verbose:
            for problem in problems:
                print(f"  ✗ {problem}")
        return False
    return True


def select_archive(archives: list[Path], backup_dir: Path, raw: str | None) -> Path:
    if raw is None:
        return archives[-1]
    if raw.isdigit():
        index = int(raw)
        if index < 1 or index > len(archives):
            sys.exit(f"✗ 序号 {index} 超出范围（共 {len(archives)} 份）。")
        return archives[index - 1]
    candidate = backup_dir / raw
    if not candidate.exists():
        sys.exit(f"✗ 找不到归档：{raw}（目录：{backup_dir}）")
    return candidate


def select_manifest(backup_dir: Path, raw: str | None) -> BackupSet:
    """按 manifest 文件名 / latest 选择一套备份，并做全量校验。"""
    sets = load_sets(backup_dir)
    if not sets:
        sys.exit(f"✗ {backup_dir} 下没有 v1.6.3 备份清单。")
    if not raw or raw == "latest":
        chosen = sets[-1]
    else:
        matches = [
            item
            for item in sets
            if raw in (item.manifest_path.name, item.manifest_path.stem,
                       str(item.data.get("bundle", "")))
        ]
        if not matches:
            sys.exit(f"✗ 找不到备份清单：{raw}")
        chosen = matches[-1]
    problems = chosen.full_problems()
    if problems:
        print(f"✗ 备份清单未通过全量校验，拒绝恢复：{chosen.manifest_path.name}")
        for problem in problems:
            print(f"    - {problem}")
        sys.exit(1)
    return chosen


def manifest_pair(backup_dir: Path, chosen: BackupSet) -> tuple[Path, Path | None]:
    """从 manifest 取出 (数据库文件, 上传归档)，并校验两者属于同一套且引用完整。"""
    db_meta = chosen.data.get("database")
    up_meta = chosen.data.get("uploads")
    if not isinstance(db_meta, dict) or not db_meta.get("file"):
        sys.exit("✗ 清单缺少数据库文件信息。")
    db_file = backup_dir / str(db_meta["file"])
    if not db_file.exists():
        sys.exit(f"✗ 清单记录的数据库文件不存在：{db_file}")
    if not isinstance(up_meta, dict) or not up_meta.get("file"):
        sys.exit("✗ 清单里没有上传归档（该备份不含上传文件），无法做配对恢复。")
    archive = backup_dir / str(up_meta["file"])
    if not archive.exists():
        sys.exit(f"✗ 清单记录的上传归档不存在：{archive}")
    references, missing = check_db_archive_consistency(db_file, archive)
    if missing:
        print(
            f"✗ 同套数据库引用的 {len(missing)} 个 PDF 不在该归档中，"
            "数据库与上传文件版本不一致，拒绝恢复。"
        )
        for item in missing[:10]:
            print(f"    - {item}")
        sys.exit(1)
    print(f"  配对校验通过：数据库引用 PDF {len(references)} 个，全部在归档中")
    return db_file, archive


def default_uploads_dir() -> Path:
    data_dir = os.environ.get("DATA_DIR", "").strip()
    if data_dir:
        return Path(data_dir) / "uploads"
    return Path("/app/data/uploads")


def unique_sibling(path: Path) -> Path:
    if not path.exists():
        return path
    index = 2
    while True:
        candidate = path.with_name(f"{path.name}_{index}")
        if not candidate.exists():
            return candidate
        index += 1


def restore_archive(
    chosen: Path,
    target: Path,
    assume_yes: bool = False,
    write_safety: bool = True,
) -> dict:
    """把上传归档恢复到 target；返回留底 / 替换目录信息，供 bundle 回退使用。

    失败时：若已移走原目录，会尽力把原目录换回来；新目录不会被留下半个。
    """
    if not verify_archive(chosen, verbose=False):
        print(f"✗ 归档未通过校验，拒绝恢复：{chosen}", file=sys.stderr)
        verify_archive(chosen)
        raise RuntimeError("上传归档校验失败")

    if target.exists() and not target.is_dir():
        raise RuntimeError(f"目标已存在但不是目录：{target}")
    print(f"  将把 {chosen.name} 恢复到：{target}")
    print("  ⚠ 线上请先 stop backend，避免 App 同时读写上传目录。")
    if not assume_yes:
        answer = input("  这会替换目标上传目录，确认继续？[y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            raise RuntimeError("用户取消")

    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.parent / f".{target.name}.restoring-{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    replaced: Path | None = None
    safety: Path | None = None
    try:
        with tarfile.open(chosen, "r:gz") as tar:
            safe_members(chosen)  # 再检查一次，防止 TOCTOU
            kwargs = {"filter": "data"} if sys.version_info >= (3, 12) else {}
            tar.extractall(staging, **kwargs)

        if target.exists():
            if write_safety:
                safety = target.parent / f"{target.name}.pre_restore_{stamp}.tar.gz"
                _build_uploads_archive(target, safety)
                digest = sha256_file(safety)
                (safety.parent / (safety.name + ".sha256")).write_text(
                    f"{digest}  {safety.name}\n", encoding="utf-8"
                )
                print(f"  恢复前安全归档：{safety}")
            replaced = unique_sibling(target.parent / f"{target.name}.replaced_{stamp}")
            os.replace(target, replaced)
            print(f"  原上传目录已移到：{replaced}（未删除）")

        os.replace(staging, target)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        # 如果已经移走原目录但替换失败，尽力恢复原目录
        if replaced is not None and replaced.exists() and not target.exists():
            try:
                os.replace(replaced, target)
                print("  已回滚：恢复原上传目录。", file=sys.stderr)
            except OSError:
                pass
        raise

    files = sum(1 for item in target.rglob("*") if item.is_file())
    print(f"✓ 上传文件恢复完成：{target}（{files} 个文件）")
    if safety:
        print("  如需回退：运行 restore_uploads.py 指向上面的安全归档。")
    return {
        "target": target,
        "files": files,
        "safety": safety,
        "replaced": replaced,
        "had_original": replaced is not None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="恢复学习笔记上传文件")
    parser.add_argument("--backup-dir", dest="backup_dir", help="归档所在目录")
    parser.add_argument("--uploads-dir", dest="uploads_dir", help="恢复目标目录")
    parser.add_argument("--archive", help="归档文件名，或列表中的序号（从 1 开始）")
    parser.add_argument(
        "--manifest",
        help="从同一份备份清单选择归档（文件名 / latest），并与同套数据库核对 PDF 引用",
    )
    parser.add_argument("--list", action="store_true", help="只列出归档")
    parser.add_argument("--verify", action="store_true", help="只校验归档")
    parser.add_argument("--all", action="store_true", help="配合 --verify：校验全部")
    parser.add_argument("--yes", action="store_true", help="跳过确认")
    args = parser.parse_args()

    backup_dir = resolve_dir(args.backup_dir, PROJECT_ROOT / "backups")

    if args.manifest is not None:
        chosen_set = select_manifest(backup_dir, args.manifest)
        _db_file, chosen = manifest_pair(backup_dir, chosen_set)
        if args.verify:
            sys.exit(0 if verify_archive(chosen) else 1)
        target = resolve_dir(args.uploads_dir, default_uploads_dir())
        try:
            restore_archive(chosen, target, assume_yes=args.yes)
        except RuntimeError as exc:
            sys.exit(f"✗ {exc}")
        return

    archives = list_archives(backup_dir)

    if args.list:
        if not archives:
            print(f"{backup_dir} 下还没有上传文件归档。")
            return
        print(f"可用归档（{backup_dir}，按时间从旧到新）：")
        for i, archive in enumerate(archives, 1):
            sha_state = "SHA256" if expected_sha(archive) else "无校验文件"
            print(
                f"  {i}. {archive.name}"
                f"（{archive.stat().st_size / 1024:.1f} KB，{sha_state}）"
            )
        return

    if not archives:
        sys.exit(f"✗ {backup_dir} 下没有上传文件归档。")

    if args.verify:
        targets = archives if (args.all or not args.archive) else [
            select_archive(archives, backup_dir, args.archive)
        ]
        print(f"校验 {len(targets)} 份归档：")
        failed = sum(0 if verify_archive(item) else 1 for item in targets)
        if failed:
            sys.exit(f"✗ {failed} 份归档校验失败。")
        print(f"✓ 全部通过（{len(targets)} 份）。")
        return

    chosen = select_archive(archives, backup_dir, args.archive)
    target = resolve_dir(args.uploads_dir, default_uploads_dir())
    try:
        restore_archive(chosen, target, assume_yes=args.yes)
    except RuntimeError as exc:
        sys.exit(f"✗ {exc}")


if __name__ == "__main__":
    try:
        main()
    except (tarfile.TarError, ValueError, OSError) as exc:
        sys.exit(f"✗ 上传文件恢复失败：{exc}")
