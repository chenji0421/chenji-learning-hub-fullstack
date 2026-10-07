#!/usr/bin/env python3
"""备份 SQLite 数据库到 backups/ 文件夹。

用法：
    python scripts/backup_db.py                          # 自动探测数据库并备份
    python scripts/backup_db.py --db path/to.db          # 指定数据库文件
    python scripts/backup_db.py --out /app/data/backups  # 指定备份输出目录
    python scripts/backup_db.py --keep 30                # 只保留最近 30 份备份
    python scripts/backup_db.py --allow-missing          # 【仅首次安装】库不存在时跳过

数据（文章 / 计划 / 用户）都存在 SQLite 里，把它备份到 backups/ 就能留下一个
可恢复的快照。建议配合任务计划定期运行。

安全说明：
- 使用 SQLite 官方在线备份 API（sqlite3 Connection.backup），数据库正在被写入时
  也能取到一致快照，不会像直接复制文件那样读到撕裂页。
- 备份完成后会对产物跑 PRAGMA integrity_check，校验不过就报错退出。
- 文件名带时间戳；万一同一秒内重复运行会自动加序号，绝不覆盖已有备份。
- 在线备份的产物是自包含的单文件，不再额外复制 -wal/-shm（那两个文件对在线备份
  产物来说是多余的，放在一起反而会让恢复时的状态不一致）。
- 默认 fail closed：库不存在 / 不是有效 SQLite / 校验不过 → 一律非 0 退出。

关于 --allow-missing：
- 它是【人工专用的首次安装开关】，只在"这台机器上从来没跑过本站"时使用。
- 正常生产部署【禁止】使用。scripts/backup-production-db.sh 就是刻意不传这个参数：
  站点已经在跑，数据库却不见了 = 出事了，必须停下来叫人，绝不能放行去让
  run_migrations() 新建一个空库冒充生产库。
- 不要把它理解成"库不存在就自动当成首次部署"的自动判断——它必须由人显式敲出来。
"""
import argparse
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

# 这个脚本现在是部署链上的闸门：它的退出码决定要不要重建容器。
# stdout 未必是 UTF-8（Windows 控制台默认 GBK 就会让 print("✓ …") 直接抛
# UnicodeEncodeError），绝不能因为"打印失败"把一次成功的备份变成部署中止。
# 退化成替换字符也好过误停部署。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

# scripts/backup_db.py -> scripts -> 项目根目录
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# 默认候选数据库路径（顺序探测，取第一个存在的）
DEFAULT_DB_CANDIDATES = [
    PROJECT_ROOT / "backend" / "chenji_hub.db",
    PROJECT_ROOT / "chenji_hub.db",
]


def _db_path_from_env() -> Path | None:
    """从 DATABASE_URL 环境变量解析 SQLite 文件路径。

    Docker 部署时 compose 会把 DATABASE_URL 传进容器，它就是 App 真正连的库，
    比按目录猜路径可靠。非 sqlite 的 URL（例如将来换 PostgreSQL）返回 None。
    """
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url.startswith("sqlite:///"):
        return None
    raw = url[len("sqlite:///"):]
    # sqlite:////app/data/chenji_hub.db -> /app/data/chenji_hub.db（绝对路径）
    # sqlite:///./chenji_hub.db         -> ./chenji_hub.db（相对路径）
    path = Path(raw)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path


def resolve_database_path(explicit: str | None) -> Path:
    """算出要备份的数据库路径（不保证该文件存在）。

    优先级：--db 参数 > DATABASE_URL 环境变量 > 候选路径探测。
    DATABASE_URL 一旦存在就不再回退到目录探测——容器里它指的就是 App 真正在用的
    那个库，回退反而可能备份到别的文件。
    """
    if explicit:
        db_path = Path(explicit)
        return db_path if db_path.is_absolute() else PROJECT_ROOT / db_path

    from_env = _db_path_from_env()
    if from_env is not None:
        return from_env

    for candidate in DEFAULT_DB_CANDIDATES:
        if candidate.exists():
            return candidate
    return DEFAULT_DB_CANDIDATES[0]


def find_database(explicit: str | None) -> Path:
    db_path = resolve_database_path(explicit)
    if not db_path.exists():
        sys.exit(
            f"✗ 找不到数据库文件：{db_path}\n"
            "  可用 --db 指定，例如：python scripts/backup_db.py --db backend/chenji_hub.db"
        )
    # 0 字节文件在 SQLite 眼里是"合法的空库"，integrity_check 也会返回 ok——
    # 但本站的生产库不可能为空。放行等于备份了个空壳，随后 migration 会把这个空壳
    # 填成新库，"备份成功"却什么都没保住。这里直接判为不可用。
    if db_path.stat().st_size == 0:
        sys.exit(f"✗ 数据库文件为空（0 字节），不是可用的生产库：{db_path}")
    return db_path


def unique_target(backup_dir: Path, base_name: str) -> Path:
    """挑一个尚未被占用的备份文件名——绝不覆盖已有备份。"""
    target = backup_dir / f"{base_name}.db"
    index = 2
    while target.exists():
        target = backup_dir / f"{base_name}_{index}.db"
        index += 1
    return target


def prune_old_backups(backup_dir: Path, keep: int) -> None:
    """只保留最近 keep 份正式备份（旧的删除），keep <= 0 表示全部保留。"""
    if keep <= 0:
        return
    # [0-9] 开头只匹配正式备份（chenji_hub_20260809_120000.db），
    # 不会误删恢复前自动留底的 chenji_hub_pre_restore_*.db
    backups = sorted(backup_dir.glob("chenji_hub_[0-9]*.db"))
    for old in backups[:-keep]:
        old.unlink()
        print(f"  清理旧备份：{old.name}")


def sqlite_online_backup(db_path: Path, target: Path) -> None:
    """用 SQLite 官方在线备份 API 生成一致快照。"""
    source = sqlite3.connect(str(db_path))
    try:
        dest = sqlite3.connect(str(target))
        try:
            source.backup(dest)
        finally:
            dest.close()
    finally:
        source.close()


def verify_backup(db_path: Path, target: Path) -> int:
    """校验备份可读且完整，返回文件字节数。校验不过直接退出（非 0）。"""
    if not target.exists() or target.stat().st_size == 0:
        sys.exit(f"✗ 备份文件缺失或为空：{target}")

    src = sqlite3.connect(str(db_path))
    dst = sqlite3.connect(str(target))
    try:
        integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            sys.exit(f"✗ 备份完整性校验失败：{integrity}")
        src_pages = src.execute("PRAGMA page_count").fetchone()[0]
        dst_pages = dst.execute("PRAGMA page_count").fetchone()[0]
    finally:
        src.close()
        dst.close()

    if dst_pages != src_pages:
        # 备份过程中源库恰好被写入时页数可能对不上，属于已知的正常竞态，
        # 只提示不阻断（完整性校验才是硬闸门）。
        print(f"  ⚠ 页数与源库不同（源 {src_pages} / 备份 {dst_pages}），源库在备份期间有写入")

    return target.stat().st_size


def main() -> None:
    parser = argparse.ArgumentParser(
        description="备份 SQLite 数据库到 backups/ 目录"
    )
    parser.add_argument(
        "--db", help="数据库文件路径（默认自动探测 backend/chenji_hub.db）"
    )
    parser.add_argument(
        "--out", "--backup-dir", dest="out",
        help="备份输出目录（默认 项目根/backups；容器里通常传 /app/data/backups）",
    )
    parser.add_argument(
        "--keep", type=int, default=0,
        help="只保留最近 N 份备份，0 表示全部保留（默认 0）",
    )
    parser.add_argument(
        "--allow-missing", action="store_true",
        help="【仅首次安装】数据库不存在时跳过备份并正常退出；"
             "正常生产部署禁止使用（正式站点库不见了必须 fail closed）",
    )
    args = parser.parse_args()

    backup_dir = Path(args.out) if args.out else PROJECT_ROOT / "backups"
    if not backup_dir.is_absolute():
        backup_dir = PROJECT_ROOT / backup_dir

    if args.allow_missing:
        # 只有人工显式传了 --allow-missing 才会走到这里。正常部署链
        # （backup-production-db.sh）不传，所以正式站点上库不见了会直接非 0 退出。
        probe = resolve_database_path(args.db)
        if not probe.exists():
            print(f"⚠ --allow-missing 已启用：未发现数据库 {probe}，跳过备份。")
            print("  这只适用于全新服务器的首次安装。")
            print("  若本站已经在运行，请立刻停下——生产库不见了，不要继续部署。")
            print(f"  备份目录：{backup_dir}")
            return

    db_path = find_database(args.db)
    backup_dir.mkdir(parents=True, exist_ok=True)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    target = unique_target(backup_dir, f"chenji_hub_{stamp}")

    print(f"  源数据库：{db_path}")
    print(f"  备份目录：{backup_dir}")

    sqlite_online_backup(db_path, target)
    size = verify_backup(db_path, target)
    prune_old_backups(backup_dir, args.keep)

    print(f"✓ 备份完成：{target}")
    print(f"  文件大小：{size / 1024:.1f} KB")
    print(f"  完成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

    count = len(list(backup_dir.glob("chenji_hub_[0-9]*.db")))
    print(f"  备份目录下现有 {count} 份正式备份")


if __name__ == "__main__":
    try:
        main()
    except sqlite3.Error as exc:
        sys.exit(f"✗ SQLite 备份失败：{exc}")
