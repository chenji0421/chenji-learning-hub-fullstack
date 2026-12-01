#!/usr/bin/env python3
"""v1.6.3 从同一份 manifest 完整恢复：数据库 + 学习笔记上传文件。

用法：
    python scripts/restore_bundle.py --backup-dir /backup-src --manifest latest --verify-only
    python scripts/restore_bundle.py --backup-dir /backup-src --manifest latest \\
        --db /app/data/chenji_hub.db --uploads-dir /app/data/uploads --yes
    python scripts/restore_bundle.py --backup-dir /backup-src --manifest latest \\
        --db /tmp/drill/chenji.db --uploads-dir /tmp/drill/uploads --yes
        # 隔离演练：恢复到临时目录，绝不触碰生产

恢复顺序与安全保证：
1. 只接受同一份 manifest 里的「数据库 + 上传归档」，版本不匹配直接拒绝；
2. 恢复前完整校验：SHA256、SQLite integrity_check、tar 头、路径安全、
   数据库必备业务表、以及每个 note_items.file_path 在归档里都存在；
3. 先恢复上传文件（保留原目录留底），最后恢复数据库（原子替换 + 恢复前留底）；
4. 如果数据库恢复失败，会尝试把上传目录回退到恢复前的状态。

线上恢复必须先停止写入（stop backend），并处理 -wal/-shm，具体见
docs/guides/数据库备份和恢复.md。
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backup_system import (  # noqa: E402
    REQUIRED_TABLES,
    V170_TABLES,
    check_db_archive_consistency,
)
from restore_db import (  # noqa: E402
    clean_wal_files,
    integrity_check,
    restore_database,
)
from restore_uploads import (  # noqa: E402
    default_uploads_dir,
    manifest_pair,
    resolve_dir,
    restore_archive,
    select_manifest,
)


def _within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except (ValueError, OSError):
        return False


def _check_target_paths(backup_dir: Path, db_target: Path, uploads_target: Path) -> None:
    """拒绝危险目标：备份目录内部、互相重叠、符号链接、根目录。"""
    for label, target in (("数据库", db_target), ("上传目录", uploads_target)):
        if str(target) in ("", "/") or target == Path(target.anchor):
            sys.exit(f"✗ {label}目标不能是根目录：{target}")
        if _within(target, backup_dir):
            sys.exit(f"✗ {label}目标位于备份目录内部，拒绝覆盖备份：{target}")
        if target.is_symlink():
            sys.exit(f"✗ {label}目标是符号链接，拒绝恢复：{target}")
        if target.exists() and not target.is_dir() and label == "上传目录":
            sys.exit(f"✗ 上传目录目标已存在但不是目录：{target}")
    if _within(db_target, uploads_target) or _within(uploads_target, db_target):
        sys.exit("✗ 数据库目标与上传目录目标互相重叠，拒绝恢复。")


def _rollback_database(pre_restore: Path, db_target: Path) -> None:
    """把恢复前留底原子放回目标位置；中途失败不会留下半个数据库。"""
    clean_wal_files(db_target)
    staging = db_target.with_name(db_target.name + ".rollback")
    staging.unlink(missing_ok=True)
    shutil.copy2(pre_restore, staging)
    if integrity_check(staging) != "ok":
        staging.unlink(missing_ok=True)
        raise RuntimeError("恢复前留底数据库校验失败，无法自动回退")
    os.replace(staging, db_target)


def _rollback_db_if_replaced(db_target: Path, state: dict) -> bool:
    """数据库已被替换时回退到恢复前留底；返回上传目录是否可以安全回退。"""
    if not state.get("replaced"):
        return True  # 数据库未被触碰，回退上传目录即可
    pre = state.get("pre_restore")
    try:
        if pre and Path(pre).exists():
            _rollback_database(Path(pre), db_target)
            print(f"  已回退数据库到恢复前状态（留底仍在 {pre}）", file=sys.stderr)
        else:
            # 恢复前目标不存在：移除本次新建的数据库，回到「无数据库」状态。
            clean_wal_files(db_target)
            db_target.unlink(missing_ok=True)
            print("  已移除本次新建的数据库（恢复前目标不存在）。", file=sys.stderr)
        return True
    except (OSError, RuntimeError) as rollback_exc:
        print(f"  ✗ 数据库自动回退失败：{rollback_exc}", file=sys.stderr)
        return False


def _rollback_uploads(uploads_result: dict, uploads_target: Path) -> None:
    try:
        replaced = uploads_result.get("replaced")
        if uploads_result.get("had_original") and replaced and Path(replaced).exists():
            failed = uploads_target.with_name(uploads_target.name + ".failed_restore")
            if failed.exists():
                shutil.rmtree(failed)
            os.replace(uploads_target, failed)
            os.replace(replaced, uploads_target)
            print("  已回退上传目录；失败的新目录保留在 " + str(failed), file=sys.stderr)
        elif not uploads_result.get("had_original") and uploads_target.exists():
            shutil.rmtree(uploads_target)
            print("  已移除本次新建的上传目录（恢复前本来不存在）。", file=sys.stderr)
    except OSError as rollback_exc:
        print(f"  ✗ 上传目录自动回退失败，请人工处理：{rollback_exc}", file=sys.stderr)


def _database_has_required_tables(db_file: Path) -> None:
    conn = sqlite3.connect(str(db_file))
    try:
        names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    finally:
        conn.close()
    required = list(REQUIRED_TABLES)
    # 升级后的库必须六张 v1.7.0 表齐全；旧库（首次升级前）允许没有新表
    if any(t in names for t in V170_TABLES):
        required.extend(t for t in V170_TABLES if t not in required)
    missing = [name for name in required if name not in names]
    if missing:
        sys.exit("✗ 备份数据库缺少必备业务表，拒绝恢复：" + "、".join(missing))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="从同一份 manifest 完整恢复数据库与上传文件"
    )
    parser.add_argument("--backup-dir", dest="backup_dir", required=True)
    parser.add_argument(
        "--manifest", default="latest",
        help="备份清单文件名 / latest（默认最新一份）",
    )
    parser.add_argument("--db", help="数据库恢复目标（默认自动探测）")
    parser.add_argument("--uploads-dir", dest="uploads_dir", help="上传目录恢复目标")
    parser.add_argument("--verify-only", action="store_true", help="只做完整校验，不恢复")
    parser.add_argument("--yes", action="store_true", help="跳过确认")
    args = parser.parse_args(argv)

    backup_dir = resolve_dir(args.backup_dir, Path(args.backup_dir)).resolve()
    if not backup_dir.is_dir():
        sys.exit(f"✗ 备份目录不存在：{backup_dir}")

    chosen = select_manifest(backup_dir, args.manifest)
    db_source, archive = manifest_pair(backup_dir, chosen)
    _database_has_required_tables(db_source)

    db_meta = chosen.data["database"]
    up_meta = chosen.data["uploads"]
    print("=== 完整恢复前检查 ===")
    print(f"  备份清单：{chosen.manifest_path.name}")
    print(f"  创建时间：{chosen.created.isoformat()}  类型：{chosen.kind}")
    print(f"  数据库：{db_meta['file']}（{db_meta.get('size', 0)} 字节）")
    print(f"  上传归档：{up_meta['file']}（{up_meta.get('file_count', 0)} 个文件）")
    print("  ✓ 清单 / SHA256 / integrity_check / tar 头 / PDF 引用关系全部通过")

    if args.verify_only:
        print("✓ --verify-only：未写入任何文件。")
        return

    db_target = (
        Path(args.db).expanduser().resolve()
        if args.db
        else Path("/app/data/chenji_hub.db")
    )
    uploads_target = (
        Path(args.uploads_dir).expanduser().resolve()
        if args.uploads_dir
        else default_uploads_dir().resolve()
    )
    _check_target_paths(backup_dir, db_target, uploads_target)

    if db_target == db_source.resolve():
        sys.exit("✗ 数据库恢复目标就是备份源文件，拒绝覆盖。")
    if uploads_target == archive.parent.resolve():
        sys.exit("✗ 上传目录目标就是备份目录，拒绝覆盖备份。")

    print(f"  数据库目标：{db_target}")
    print(f"  上传目录目标：{uploads_target}")
    print("  ⚠ 线上恢复前请先停止写入：docker compose stop backend")
    if not args.yes:
        answer = input("  这会同时替换数据库与上传目录，确认继续？[y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("  已取消。")
            return

    # 先恢复上传文件：失败时数据库完全未被触碰。
    uploads_result = restore_archive(archive, uploads_target, assume_yes=True)

    db_state: dict = {}
    try:
        db_result = restore_database(
            db_source, db_target, assume_yes=True, info=db_state
        )
        # 恢复后的最终一致性检查：数据库引用的 PDF 必须都在本次恢复的上传归档里。
        _, missing = check_db_archive_consistency(db_target, archive)
        if missing:
            raise RuntimeError(
                f"恢复后数据库仍引用 {len(missing)} 个不在上传归档中的 PDF"
            )
    except BaseException as exc:
        # 数据库替换前失败：数据库未被触碰；替换后/校验失败：回退到恢复前留底。
        # 只有数据库确认回到恢复前状态，才回退上传目录，避免新旧数据错配。
        print(f"✗ 完整恢复失败：{exc}", file=sys.stderr)
        if _rollback_db_if_replaced(db_target, db_state):
            print("  正在尝试回退上传目录…", file=sys.stderr)
            _rollback_uploads(uploads_result, uploads_target)
        else:
            print(
                "  ⚠ 数据库自动回退失败：保持恢复后的上传目录，避免数据库与 PDF 的新旧错配。"
                "请按文档人工处理。",
                file=sys.stderr,
            )
        raise

    print()
    print("=== 完整恢复完成 ===")
    print(f"  数据库：{db_result['target']}")
    if db_result.get("pre_restore"):
        print(f"  数据库恢复前留底：{db_result['pre_restore']}")
    if uploads_result.get("safety"):
        print(f"  上传目录恢复前归档：{uploads_result['safety']}")
    if uploads_result.get("replaced"):
        print(f"  原上传目录（未删除）：{uploads_result['replaced']}")
    print("  下一步：重启后端，并抽查登录、邮箱绑定、计划、文章与笔记 PDF 下载。")


if __name__ == "__main__":
    try:
        main()
    except (sqlite3.Error, RuntimeError, OSError, ValueError) as exc:
        sys.exit(f"✗ 完整恢复失败：{exc}")
