#!/usr/bin/env python3
"""从 backups/ 目录恢复 SQLite 数据库（chenji_hub.db）。

用法：
    python scripts/restore_db.py                          # 用最新备份恢复（会先确认）
    python scripts/restore_db.py --backup 文件名           # 用指定备份恢复
    python scripts/restore_db.py --yes                    # 跳过确认
    python scripts/restore_db.py --list                   # 只列出可用备份，不恢复
    python scripts/restore_db.py --backup-dir /app/data/backups   # 指定备份目录
    python scripts/restore_db.py --db /app/data/chenji_hub.db     # 指定数据库文件

安全机制：恢复前会把当前数据库自动备份到备份目录（chenji_hub_pre_restore_*），
万一恢复错了还能反悔。恢复会覆盖目标数据库，操作前请确认。

线上恢复请先停掉后端容器，否则 App 还握着连接，恢复出来的文件会被覆盖回去：
    docker compose -f docker-compose.server.yml stop backend
    docker compose -f docker-compose.server.yml run --rm -T --no-deps \\
      -v "$PWD/scripts:/deploy-scripts:ro" --entrypoint python backend \\
      /deploy-scripts/restore_db.py --backup-dir /app/data/backups --list
"""
import argparse
import os
import sys
from datetime import datetime
from pathlib import Path

# 复用 backup_db.py 的在线备份实现，避免两套写法各自演化
sys.path.insert(0, str(Path(__file__).resolve().parent))
from backup_db import _db_path_from_env, sqlite_online_backup, unique_target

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


def backup_current(db_path: Path, backup_dir: Path) -> None:
    """恢复前把当前数据库留个底，防止误恢复后无法反悔。"""
    if not db_path.exists():
        return
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    pre = unique_target(backup_dir, f"chenji_hub_pre_restore_{stamp}")
    sqlite_online_backup(db_path, pre)
    print(f"  已保存当前数据库副本：{pre.name}")


def clean_wal_files(db_path: Path) -> None:
    """恢复前清掉旧 -wal / -shm，避免和恢复出来的主文件状态不一致。"""
    for suffix in ("-wal", "-shm"):
        leftover = Path(str(db_path) + suffix)
        if leftover.exists():
            leftover.unlink()


def main() -> None:
    parser = argparse.ArgumentParser(description="从 backups/ 恢复 SQLite 数据库")
    parser.add_argument("--backup", help="备份文件名（不填则用最新的）")
    parser.add_argument("--db", help="目标数据库文件路径（默认自动探测）")
    parser.add_argument(
        "--backup-dir", dest="backup_dir",
        help="备份所在目录（默认 项目根/backups；线上是 /app/data/backups）",
    )
    parser.add_argument("--yes", action="store_true", help="跳过恢复确认")
    parser.add_argument("--list", action="store_true", help="只列出可用备份，不恢复")
    args = parser.parse_args()

    backup_dir = resolve_dir(args.backup_dir, PROJECT_ROOT / "backups")
    backups = list_backups(backup_dir)

    if args.list:
        if not backups:
            print(f"{backup_dir} 下还没有任何备份。先运行：python scripts/backup_db.py")
            return
        print(f"可用备份（{backup_dir}）：")
        for i, b in enumerate(backups, 1):
            size_kb = b.stat().st_size / 1024
            print(f"  {i}. {b.name}（{size_kb:.1f} KB）")
        return

    if not backups:
        sys.exit(f"✗ {backup_dir} 下没有备份。先运行：python scripts/backup_db.py")

    if args.backup:
        chosen = backup_dir / args.backup
        if not chosen.exists():
            sys.exit(f"✗ 找不到备份：{args.backup}（备份都在 {backup_dir} 下）")
    else:
        chosen = backups[-1]  # 最新的

    db_path = find_database(args.db)
    print(f"  将用 {chosen.name} 恢复到：{db_path}")

    if not args.yes:
        answer = input("  这会覆盖当前数据库，确认继续？[y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("  已取消。")
            return

    backup_current(db_path, backup_dir)
    clean_wal_files(db_path)

    db_path.parent.mkdir(parents=True, exist_ok=True)
    # 先写到同目录的临时文件再原子改名，中途失败也不会留下半个数据库
    staging = db_path.with_name(db_path.name + ".restoring")
    if staging.exists():
        staging.unlink()
    sqlite_online_backup(chosen, staging)
    os.replace(staging, db_path)
    print(f"✓ 恢复完成：{db_path}")

    pre_files = sorted(backup_dir.glob("chenji_hub_pre_restore_*.db"))
    if pre_files:
        print(f"  如需反悔，可恢复：{pre_files[-1].name}")


if __name__ == "__main__":
    main()
