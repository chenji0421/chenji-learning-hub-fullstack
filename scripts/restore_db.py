#!/usr/bin/env python3
"""从备份恢复 SQLite 数据库（chenji_hub.db）。

用法：
    python scripts/restore_db.py                          # 用最新备份恢复（会先确认）
    python scripts/restore_db.py --backup 文件名           # 用指定备份恢复
    python scripts/restore_db.py --backup 3               # 用列表中第 3 份（从旧到新）
    python scripts/restore_db.py --yes                    # 跳过确认
    python scripts/restore_db.py --list                   # 列出可用备份（含 SHA256 / 清单状态）
    python scripts/restore_db.py --verify --backup 文件名   # 只校验，不恢复
    python scripts/restore_db.py --verify --all           # 校验目录下全部备份
    python scripts/restore_db.py --backup-dir /app/data/backups   # 指定备份目录
    python scripts/restore_db.py --db /app/data/chenji_hub.db     # 指定数据库文件
    python scripts/restore_db.py --restore-target /tmp/drill/chenji.db --yes
                                                          # 隔离演练：恢复到临时文件，
                                                          # 绝不碰生产库
    python scripts/restore_db.py --backup-dir /opt/chenji-backups/pre-deploy \\
        --manifest latest --restore-target /tmp/drill/chenji.db --yes
        # 从同一份 manifest 选择数据库，并核对同套上传归档的 PDF 引用

安全机制：
- 恢复前强制校验备份：有 .sha256 就比对；没有也必须通过 PRAGMA integrity_check；
- --manifest：先对整份清单（数据库 + 上传归档 + 关联关系）做全量校验，
  再核对数据库引用的 PDF 全部在归档中，否则拒绝恢复；
- 恢复前把当前数据库在线备份到数据库同目录（`<db>.pre_restore_*`）——
  不写备份源目录，因为线上备份目录通常是只读挂载；
- 先写同目录临时文件、校验通过后再原子改名，中途失败不会留下半个数据库；
- 使用 --restore-target 时只写指定路径，可用于隔离演练。

线上恢复请先停掉后端容器，否则 App 还握着连接，恢复出来的文件会被覆盖回去：
    docker compose -f docker-compose.server.yml stop backend
    docker compose -f docker-compose.server.yml run --rm -T --no-deps \\
      -v "$PWD/scripts:/deploy-scripts:ro" \\
      -v /opt/chenji-backups/daily:/backup-src:ro \\
      --entrypoint python backend \\
      /deploy-scripts/restore_db.py --backup-dir /backup-src --list
"""
import argparse
import hashlib
import os
import sqlite3
import stat
import sys
from datetime import datetime
from pathlib import Path

# 复用 backup_db.py 的在线备份实现，避免两套写法各自演化
sys.path.insert(0, str(Path(__file__).resolve().parent))
from backup_db import _db_path_from_env, sqlite_online_backup  # noqa: E402
from backup_system import (  # noqa: E402
    BackupSet,
    check_db_archive_consistency,
    load_sets,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# 默认候选数据库路径（顺序探测，取第一个存在的；都不存在则用 backend 下的）
DEFAULT_DB_CANDIDATES = [
    PROJECT_ROOT / "backend" / "chenji_hub.db",
    PROJECT_ROOT / "chenji_hub.db",
]


def resolve_dir(raw: str | None, default: Path) -> Path:
    """把命令行给的目录解析成绝对路径（相对路径按项目根目录算）。"""
    if not raw:
        return default
    path = Path(raw)
    return path if path.is_absolute() else PROJECT_ROOT / path


def resolve_path(raw: str | None, default: Path) -> Path:
    if not raw:
        return default
    path = Path(raw)
    return path if path.is_absolute() else PROJECT_ROOT / path


def find_database(explicit: str | None) -> Path:
    """定位数据库：--db > DATABASE_URL 环境变量 > 候选路径 > 默认 backend 下的。"""
    if explicit:
        path = Path(explicit)
        return path if path.is_absolute() else PROJECT_ROOT / path

    from_env = _db_path_from_env()
    if from_env is not None:
        return from_env

    for candidate in DEFAULT_DB_CANDIDATES:
        if candidate.exists():
            return candidate
    # 数据库还不存在也没关系——恢复本身就是创建它
    return PROJECT_ROOT / "backend" / "chenji_hub.db"


def list_backups(backup_dir: Path) -> list[Path]:
    """正式备份列表（按文件名升序，即按时间从旧到新）。"""
    return sorted(backup_dir.glob("chenji_hub_[0-9]*.db"))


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


def manifest_for(backup: Path) -> Path | None:
    """按文件名时间戳找到同一套备份的 manifest（v1.6.3 卷外目录里通常有）。"""
    name = backup.name
    if not name.startswith("chenji_hub_"):
        return None
    stem = name[len("chenji_hub_"):]
    if stem.endswith(".db"):
        stem = stem[:-3]
    candidate = backup.parent / f"chenji_backup_{stem}.json"
    return candidate if candidate.exists() else None


def integrity_check(path: Path) -> str:
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        conn.close()


def verify_backup(path: Path, verbose: bool = True) -> bool:
    """校验单个备份：SHA256（若有）+ 非空 + PRAGMA integrity_check。"""
    problems: list[str] = []
    if not path.exists():
        problems.append(f"文件不存在：{path}")
    elif path.stat().st_size == 0:
        problems.append(f"文件为空：{path}")
    else:
        want = expected_sha(path)
        if want:
            got = sha256_file(path)
            if got != want:
                problems.append(f"SHA256 不符：期望 {want[:12]}…，实际 {got[:12]}…")
        elif verbose:
            print(f"  ⚠ {path.name} 没有 .sha256 校验文件，仅做 integrity_check")
        try:
            result = integrity_check(path)
            if result != "ok":
                problems.append(f"integrity_check 失败：{result}")
        except sqlite3.Error as exc:
            problems.append(f"无法作为 SQLite 打开：{exc}")

    if problems:
        if verbose:
            for problem in problems:
                print(f"  ✗ {problem}")
        return False
    if verbose:
        sha_note = "SHA256 + integrity_check" if expected_sha(path) else "integrity_check"
        print(f"  ✓ {path.name} 校验通过（{sha_note}）")
    return True


def table_counts(db_path: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            names = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                )
            ]
            for name in names:
                try:
                    counts[name] = conn.execute(
                        f'SELECT COUNT(*) FROM "{name}"'
                    ).fetchone()[0]
                except sqlite3.Error:
                    continue
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return counts


def backup_target_side(target: Path) -> Path | None:
    """恢复前把当前目标数据库留底，放在数据库同目录。

    不写到 --backup-dir：线上备份源常以 `:ro` 只读挂载，写入会失败；
    数据库同目录（chenji_data 卷）才是恢复前留底的正确位置。
    """
    if not target.exists() or target.stat().st_size == 0:
        return None
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    pre = target.parent / f"{target.name}.pre_restore_{stamp}"
    sqlite_online_backup(target, pre)
    result = integrity_check(pre)
    if result != "ok":
        pre.unlink(missing_ok=True)
        raise RuntimeError(f"目标数据库恢复前留底校验失败：{result}")
    print(f"  已保存目标现有数据库副本：{pre}")
    return pre


def clean_wal_files(db_path: Path) -> None:
    """恢复前清掉旧 -wal / -shm，避免和恢复出来的主文件状态不一致。"""
    for suffix in ("-wal", "-shm"):
        leftover = Path(str(db_path) + suffix)
        if leftover.exists():
            leftover.unlink()


def select_backup(backups: list[Path], backup_dir: Path, raw: str | None) -> Path:
    if raw is None:
        return backups[-1]
    if raw.isdigit():
        index = int(raw)
        if index < 1 or index > len(backups):
            sys.exit(f"✗ 序号 {index} 超出范围（共 {len(backups)} 份，从 1 开始）。")
        return backups[index - 1]
    candidate = backup_dir / raw
    if not candidate.exists():
        sys.exit(f"✗ 找不到备份：{raw}（备份都在 {backup_dir} 下）")
    return candidate


def select_manifest(backup_dir: Path, raw: str | None) -> BackupSet:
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


def manifest_database(backup_dir: Path, chosen: BackupSet) -> Path:
    """从 manifest 取数据库文件；若同套含上传归档，则校验 PDF 引用完整。"""
    db_meta = chosen.data.get("database")
    if not isinstance(db_meta, dict) or not db_meta.get("file"):
        sys.exit("✗ 清单缺少数据库文件信息。")
    db_file = backup_dir / str(db_meta["file"])
    if not db_file.exists():
        sys.exit(f"✗ 清单记录的数据库文件不存在：{db_file}")

    up_meta = chosen.data.get("uploads")
    if isinstance(up_meta, dict) and up_meta.get("file"):
        archive = backup_dir / str(up_meta["file"])
        if not archive.exists():
            sys.exit(f"✗ 清单记录的上传归档不存在：{archive}")
        references, missing = check_db_archive_consistency(db_file, archive)
        if missing:
            print(
                f"✗ 同套数据库引用的 {len(missing)} 个 PDF 不在上传归档中，"
                "数据库与上传文件版本不一致，拒绝恢复。"
            )
            for item in missing[:10]:
                print(f"    - {item}")
            sys.exit(1)
        print(f"  配对校验通过：数据库引用 PDF {len(references)} 个，全部在归档中")
    return db_file


def print_list(backup_dir: Path, backups: list[Path]) -> None:
    print(f"可用备份（{backup_dir}，按时间从旧到新）：")
    for i, backup in enumerate(backups, 1):
        size_kb = backup.stat().st_size / 1024
        sha_state = "SHA256" if expected_sha(backup) else "无校验文件"
        manifest = manifest_for(backup)
        manifest_state = f"清单={manifest.name}" if manifest else "无清单（旧格式）"
        kind = "pre-deploy" if "pre_restore" not in backup.name and "predeploy" in backup.name else ""
        if "pre_restore" in backup.name:
            kind = "恢复前留底"
        elif "manual" in backup.name:
            kind = "manual"
        elif kind == "":
            kind = "daily"
        print(
            f"  {i}. {backup.name}（{size_kb:.1f} KB，{kind}，{sha_state}，{manifest_state}）"
        )
    print("  提示：恢复前会强制校验 SHA256（如有）与 integrity_check。")


def restore_database(
    chosen: Path,
    db_path: Path,
    assume_yes: bool = False,
    isolated: bool = False,
    info: dict | None = None,
) -> dict:
    """把备份恢复到 db_path；返回恢复前留底路径等信息，供 bundle 回退使用。

    info 会在替换前记录 pre_restore、替换后记录 replaced=True，
    这样调用方即使在本函数抛出异常时，也能判断数据库是否已被替换并回退。
    """
    # 恢复前硬闸门：备份本身必须先校验通过
    if not verify_backup(chosen, verbose=False):
        print(f"✗ 备份未通过校验，拒绝恢复：{chosen}", file=sys.stderr)
        verify_backup(chosen)
        raise RuntimeError("备份校验失败")

    try:
        if chosen.resolve() == db_path.resolve():
            raise RuntimeError("备份文件和目标数据库是同一个文件，拒绝覆盖。")
    except OSError:
        pass

    print(f"  将用 {chosen.name} 恢复到：{db_path}")
    if not isolated:
        print("  ⚠ 这是正式数据库路径；线上请先 stop backend，避免连接覆盖恢复结果。")

    if not assume_yes:
        answer = input("  这会覆盖目标数据库，确认继续？[y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            raise RuntimeError("用户取消")

    db_path.parent.mkdir(parents=True, exist_ok=True)
    pre_restore = backup_target_side(db_path)
    if info is not None:
        info["pre_restore"] = pre_restore
        info["replaced"] = False
    clean_wal_files(db_path)

    # 先写到同目录的临时文件再原子改名，中途失败也不会留下半个数据库
    staging = db_path.with_name(db_path.name + ".restoring")
    if staging.exists():
        staging.unlink()
    try:
        sqlite_online_backup(chosen, staging)
        result = integrity_check(staging)
        if result != "ok":
            raise RuntimeError(f"恢复产物完整性校验失败：{result}")
        if db_path.exists():
            mode = stat.S_IMODE(db_path.stat().st_mode)
            os.chmod(staging, mode)
        os.replace(staging, db_path)
        if info is not None:
            info["replaced"] = True
    except BaseException:
        staging.unlink(missing_ok=True)
        raise

    print(f"✓ 恢复完成：{db_path}")
    counts = table_counts(db_path)
    interesting = [
        key
        for key in ("users", "articles", "plans", "note_items", "note_sections")
        if key in counts
    ]
    if interesting:
        print("  数据行数：" + " / ".join(f"{key}={counts[key]}" for key in interesting))
        if "users" in counts:
            try:
                conn = sqlite3.connect(str(db_path))
                try:
                    admins = conn.execute(
                        "SELECT COUNT(*) FROM users WHERE is_admin = 1"
                    ).fetchone()[0]
                finally:
                    conn.close()
                print(f"  管理员账号数：{admins}")
            except sqlite3.Error:
                pass

    if not isolated:
        print("  恢复后请重启后端，让连接池使用恢复后的数据。")
    else:
        print("  这是隔离恢复产物，未触碰生产数据库。可继续检查或删除该临时文件。")
    return {"target": db_path, "pre_restore": pre_restore, "counts": counts}


def main() -> None:
    parser = argparse.ArgumentParser(description="从备份恢复 SQLite 数据库")
    parser.add_argument("--backup", help="备份文件名，或列表中的序号（从 1 开始）")
    parser.add_argument("--db", help="目标数据库文件路径（默认自动探测）")
    parser.add_argument(
        "--backup-dir", dest="backup_dir",
        help="备份所在目录（默认 项目根/backups；线上常用 /opt/chenji-backups/daily）",
    )
    parser.add_argument(
        "--manifest",
        help="从 v1.6.3 备份清单选择数据库（文件名 / latest），并核对同套上传归档",
    )
    parser.add_argument("--yes", action="store_true", help="跳过恢复确认")
    parser.add_argument("--list", action="store_true", help="只列出可用备份，不恢复")
    parser.add_argument("--verify", action="store_true", help="只校验备份，不恢复")
    parser.add_argument("--all", action="store_true", help="配合 --verify：校验目录下全部备份")
    parser.add_argument(
        "--restore-target",
        help="隔离演练：把备份恢复到指定文件，绝不接触生产数据库",
    )
    args = parser.parse_args()

    backup_dir = resolve_dir(args.backup_dir, PROJECT_ROOT / "backups")

    if args.manifest is not None:
        chosen_set = select_manifest(backup_dir, args.manifest)
        chosen = manifest_database(backup_dir, chosen_set)
        if args.verify:
            sys.exit(0 if verify_backup(chosen) else 1)
        if args.restore_target:
            db_path = resolve_path(args.restore_target, PROJECT_ROOT / args.restore_target)
            isolated = True
        else:
            db_path = find_database(args.db)
            isolated = False
        try:
            restore_database(chosen, db_path, assume_yes=args.yes, isolated=isolated)
        except RuntimeError as exc:
            sys.exit(f"✗ 恢复失败：{exc}")
        return

    backups = list_backups(backup_dir)

    if args.list:
        if not backups:
            print(f"{backup_dir} 下还没有任何备份。先运行：python scripts/backup_db.py")
            return
        print_list(backup_dir, backups)
        return

    if not backups:
        sys.exit(f"✗ {backup_dir} 下没有备份。先运行：python scripts/backup_db.py")

    if args.verify:
        if args.all or not args.backup:
            targets = backups
        else:
            targets = [select_backup(backups, backup_dir, args.backup)]
        print(f"校验 {len(targets)} 份备份：")
        failed = sum(0 if verify_backup(item) else 1 for item in targets)
        if failed:
            sys.exit(f"✗ {failed} 份备份校验失败。")
        print(f"✓ 全部通过（{len(targets)} 份）。")
        return

    chosen = select_backup(backups, backup_dir, args.backup)

    if args.restore_target:
        db_path = resolve_path(args.restore_target, PROJECT_ROOT / args.restore_target)
        isolated = True
    else:
        db_path = find_database(args.db)
        isolated = False

    try:
        restore_database(chosen, db_path, assume_yes=args.yes, isolated=isolated)
    except RuntimeError as exc:
        sys.exit(f"✗ 恢复失败：{exc}")


if __name__ == "__main__":
    try:
        main()
    except (sqlite3.Error, RuntimeError, OSError) as exc:
        sys.exit(f"✗ 恢复失败：{exc}")
