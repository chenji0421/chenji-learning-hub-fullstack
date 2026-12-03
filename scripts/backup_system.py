#!/usr/bin/env python3
"""v1.6.3 卷外自动备份：SQLite 数据库 + 学习笔记上传文件。

与旧的 scripts/backup_db.py 的分工：
- backup_db.py 仍负责「部署前的卷内备份闸门」（失败即中止部署），保持不动；
- 本脚本负责「卷外自动备份」：把数据库与 uploads 一起写到
  /opt/chenji-backups（由宿主机挂载进一次性容器），可选保留策略、SHA256、
  manifest、并发锁与磁盘空间检查。

用法（通常在宿主机由 scripts/backup-system.sh 调用）：

    python scripts/backup_system.py backup   --target /backup-target --kind daily
    python scripts/backup_system.py list     --target /backup-target
    python scripts/backup_system.py verify   --target /backup-target [--name NAME]
    python scripts/backup_system.py prune    --target /backup-target [--dry-run]

安全要点：
- 数据库一律用 SQLite 官方在线备份 API（sqlite3.Connection.backup）生成一致快照，
  绝不直接复制正在写入的 .db 文件；
- 备份完成后对数据库产物跑 PRAGMA integrity_check，对上传归档做 tar 头校验，
  并写 SHA256；任何一步失败都以非 0 退出，不留下「看起来成功」的半套备份；
- manifest 最后写入，manifest 存在才视为一套完整备份；
- 清理只删除「结构完整且 SHA256 校验通过」的旧备份，永远保留最新一份有效备份，
  有效备份只剩一份时一律不删；
- 并发锁使用 O_CREAT|O_EXCL 原子创建，跨平台（容器 Linux / 本地 Windows 演练）；
- 备份目录必须位于 Docker 卷、Git 仓库和 release 目录之外（由宿主机脚本保证）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import stat
import sys
import tarfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

# 与控制台编码打交道：容器里是 UTF-8，Windows 演练时可能是 GBK。
# 打印失败绝不能把一次成功的备份变成失败。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

TOOL_VERSION = "1.8.0"
MANIFEST_PREFIX = "chenji_backup_"
DB_PREFIX = "chenji_hub_"
UPLOADS_PREFIX = "chenji_uploads_"
CHUNK = 1024 * 1024
# 生产库必须具备这些业务表；缺任何一张都说明「备份到的不是本站生产库」，
# 或者库正处在异常状态，此时绝不能生成一份“看起来完整”的有效备份。
REQUIRED_TABLES = ("users", "articles", "plans", "note_sections", "note_items")
# v1.7.0 新增业务表。首次从 v1.6.3 升级时，部署前备份的仍是**旧库**（没有这些表），
# 必须允许；但一旦库里出现任意一张 v1.7.0 表（说明已是升级后的生产库），
# 就要求六张表齐全，避免升级后的备份继续只校验旧版核心表。
V170_TABLES = (
    "library_folders",
    "library_files",
    "knowledge_notes",
    "ai_conversations",
    "ai_messages",
    "ai_usage_logs",
)
# v1.8.0 自主知识库 Agent 新增表。首次从 v1.7.0 升级时部署前备份的仍是旧库
# （没有这些表），必须允许；一旦库里出现任意一张 v1.8.0 表，就要求这一组齐全，
# 避免升级后的备份继续只校验旧版 / v1.7.0 的表。
V180_TABLES = (
    "app_settings",
    "knowledge_categories",
    "ingest_jobs",
    "documents",
    "document_chunks",
    "document_embeddings",
    "knowledge_points",
    "document_relations",
    "agent_runs",
    "agent_tool_calls",
    "ai_budget_reservations",
)
# v1.8.1 多级知识体系新增表（单独成组：v1.8.0 生产库在部署前还没有这些表，
# 不能因此被判为「备份不完整」而阻塞部署闸门）。
V181_TABLES = (
    "document_category_links",
    "category_operations",
)
DEFAULT_CONSISTENCY_RETRIES = 3
DEFAULT_CONSISTENCY_DELAY = 2.0

# 复用 backup_db.py 的在线备份实现，避免两套写法各自演化
sys.path.insert(0, str(Path(__file__).resolve().parent))
from backup_db import sqlite_online_backup  # noqa: E402


class BackupError(RuntimeError):
    """备份流程中的可预期失败（打印后以非 0 退出）。"""


class LockError(BackupError):
    """已有另一个备份任务在运行。"""


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------
def _now_utc(explicit: str | None = None) -> datetime:
    """当前 UTC 时间；--now 仅用于测试保留策略，生产不要传。"""
    if explicit:
        raw = explicit.strip().replace("Z", "+00:00")
        value = datetime.fromisoformat(raw)
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    return datetime.now(timezone.utc)


def _parse_iso(raw: str) -> datetime:
    value = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _write_text_atomic(path: Path, text: str) -> None:
    tmp = path.parent / (path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _write_sha256(path: Path) -> str:
    digest = _sha256_file(path)
    _write_text_atomic(
        path.parent / (path.name + ".sha256"),
        f"{digest}  {path.name}\n",
    )
    return digest


def _read_expected_sha(path: Path) -> str | None:
    sidecar = path.parent / (path.name + ".sha256")
    if not sidecar.exists():
        return None
    try:
        first = sidecar.read_text(encoding="utf-8").split()[0].strip()
    except (OSError, IndexError, UnicodeDecodeError):
        return None
    return first or None


def _chmod(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


class BackupLock:
    """跨平台排他锁：O_CREAT|O_EXCL 原子创建，超过 stale_minutes 视为残留锁。"""

    def __init__(self, path: Path, stale_minutes: int = 180):
        self.path = path
        self.stale = timedelta(minutes=stale_minutes)
        self.held = False

    def __enter__(self) -> "BackupLock":
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(
                        json.dumps(
                            {
                                "pid": os.getpid(),
                                "started_at": datetime.now(timezone.utc).isoformat(),
                                "host": socket.gethostname(),
                            }
                        )
                    )
                self.held = True
                return self
            except FileExistsError:
                try:
                    age = datetime.now(timezone.utc) - datetime.fromtimestamp(
                        self.path.stat().st_mtime, tz=timezone.utc
                    )
                except OSError:
                    age = timedelta(0)
                if age > self.stale:
                    print(
                        f"⚠ 发现超过 {self.stale.total_seconds() / 60:.0f} 分钟的残留锁，"
                        f"按陈旧锁处理：{self.path}",
                        file=sys.stderr,
                    )
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                    continue
                raise LockError(
                    f"已有另一个备份任务在运行（锁文件：{self.path}，"
                    f"已存在 {age.total_seconds() / 60:.1f} 分钟）。"
                )
        raise LockError(f"无法获取备份锁：{self.path}")

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.held:
            try:
                self.path.unlink()
            except OSError:
                pass
            self.held = False


# ---------------------------------------------------------------------------
# 路径与容量
# ---------------------------------------------------------------------------
def _db_from_env() -> Path | None:
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url.startswith("sqlite:///"):
        return None
    raw = url[len("sqlite:///"):]
    path = Path(raw)
    if not path.is_absolute():
        path = Path.cwd() / path
    return path


def resolve_db(raw: str | None) -> Path:
    if raw:
        return Path(raw).expanduser().resolve()
    env_path = _db_from_env()
    if env_path is not None:
        return env_path.resolve()
    return Path("/app/data/chenji_hub.db")


def resolve_uploads(raw: str | None, db_path: Path) -> Path | None:
    if raw:
        return Path(raw).expanduser().resolve()
    data_dir = os.environ.get("DATA_DIR", "").strip()
    if data_dir:
        return (Path(data_dir) / "uploads").resolve()
    # 容器里的典型布局：/app/data/chenji_hub.db -> /app/data/uploads
    if db_path.parent.name == "data":
        return (db_path.parent / "uploads").resolve()
    return None


def _tree_stats(path: Path) -> tuple[int, int]:
    """返回 (文件数, 总字节数)，用于磁盘空间估算与清单。"""
    if not path.exists():
        return 0, 0
    files = 0
    total = 0
    for root, _dirs, names in os.walk(path):
        for name in names:
            item = Path(root) / name
            try:
                if item.is_file() and not item.is_symlink():
                    files += 1
                    total += item.stat().st_size
            except OSError:
                continue
    return files, total


def _check_disk_space(
    target: Path, need_bytes: int, min_free_mb: int
) -> int:
    free = shutil.disk_usage(target).free
    floor = min_free_mb * 1024 * 1024
    if free - need_bytes < floor:
        raise BackupError(
            "磁盘空间不足，已拒绝备份："
            f"目标 {target} 剩余 {free / 1024 / 1024:.1f} MB，"
            f"预计本次备份需要 {need_bytes / 1024 / 1024:.1f} MB，"
            f"且必须保留至少 {min_free_mb} MB 余量。"
            "请先清理磁盘或降低备份频率，不要删最后一份有效备份。"
        )
    return free


# ---------------------------------------------------------------------------
# 数据库与上传文件的一致性
# ---------------------------------------------------------------------------
def _uploads_listing(uploads: Path) -> dict[str, tuple[int, int]]:
    """列出上传目录里的普通文件：相对路径 -> (大小, mtime_ns)。

    符号链接一律不跟随、不纳入备份（防止把指向仓库外的文件带进来）。
    这份列表用于判断「备份期间上传目录有没有变化」，以及校验 PDF 引用。
    """
    listing: dict[str, tuple[int, int]] = {}
    if not uploads.exists():
        return listing
    for root, dirs, names in os.walk(uploads):
        # 不进入符号链接目录
        dirs[:] = sorted(
            name for name in dirs if not (Path(root) / name).is_symlink()
        )
        for name in sorted(names):
            item = Path(root) / name
            try:
                info = item.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue  # 跳过链接 / 设备文件 / FIFO
            rel = item.relative_to(uploads).as_posix()
            listing[rel] = (info.st_size, info.st_mtime_ns)
    return listing


def _connect_backup_readonly(db_file: Path) -> sqlite3.Connection:
    """以只读、不可变方式打开已完成的备份数据库。

    verify-latest 把备份目录以 :ro 挂载进一次性容器。SQLite 默认以读写方式
    打开；WAL 模式的数据库还要求同目录可写以创建 -shm，只读挂载下会报
    "unable to open database file"。备份文件在校验期间不会被修改，
    因此使用 mode=ro&immutable=1（同时兼容 WAL 与旧版 delete 日志模式）。
    """
    uri = db_file.resolve().as_uri() + "?mode=ro&immutable=1"
    return sqlite3.connect(uri, uri=True)


def _db_schema_version(db_file: Path) -> str:
    """按实际表结构判断库版本：出现任意 v1.7.0 新表即视为 v1.7.0 库。

    首次升级前的旧库（v1.6.3）不含任何新表，返回 "legacy"；
    部分迁移（只出现一部分新表）也返回 "v1.7.0"，由调用方要求表齐全后失败，
    绝不会把半迁移的库当作完整备份。
    """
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
    if any(t in names for t in V181_TABLES):
        return "v1.8.1"
    if any(t in names for t in V180_TABLES):
        return "v1.8.0"
    if any(t in names for t in V170_TABLES):
        return "v1.7.0"
    return "legacy"


def _db_required_tables(db_file: Path) -> tuple[list[str], list[str]]:
    """返回 (已存在的业务表, 缺失的必备表)。

    * 旧版核心表在任何版本都必须存在；
    * 若库已是 v1.7.0 结构，则六张 v1.7.0 新表也必须齐全；
    * 若库已是 v1.8.0 结构，则 v1.7.0 与 v1.8.0 的表都必须齐全。
    """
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
    missing = [name for name in REQUIRED_TABLES if name not in names]
    present = [name for name in REQUIRED_TABLES if name in names]
    is_v181 = any(t in names for t in V181_TABLES)
    is_v180 = any(t in names for t in V180_TABLES)
    if is_v180 or is_v181 or any(t in names for t in V170_TABLES):
        missing.extend(name for name in V170_TABLES if name not in names)
    if is_v180 or is_v181:
        missing.extend(name for name in V180_TABLES if name not in names)
    if is_v181:
        missing.extend(name for name in V181_TABLES if name not in names)
    return present, missing


def _db_required_tables_for_manifest(db_file: Path) -> list[str]:
    """manifest 里记录的必备表清单（按实际 schema 版本决定）。"""
    version = _db_schema_version(db_file)
    tables = list(REQUIRED_TABLES)
    if version in ("v1.7.0", "v1.8.0", "v1.8.1"):
        tables.extend(V170_TABLES)
    if version in ("v1.8.0", "v1.8.1"):
        tables.extend(V180_TABLES)
    if version == "v1.8.1":
        tables.extend(V181_TABLES)
    return tables


def _db_note_file_paths(db_file: Path) -> list[str]:
    """读出数据库里所有「磁盘文件引用」的非空值。

    v1.7.0 起除旧 note_items.file_path（PDF 笔记）外，还覆盖资料库
    library_files.storage_path（上传文件 / 回收站文件）。表不存在时自动跳过，
    因此兼容 v1.6.3 的旧库与旧测试夹具。
    """
    conn = sqlite3.connect(str(db_file))
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        paths: list[str] = []
        if "note_items" in tables:
            paths.extend(
                row[0]
                for row in conn.execute(
                    "SELECT file_path FROM note_items "
                    "WHERE file_path IS NOT NULL AND file_path != ''"
                ).fetchall()
            )
        if "library_files" in tables:
            paths.extend(
                row[0]
                for row in conn.execute(
                    "SELECT storage_path FROM library_files "
                    "WHERE storage_path IS NOT NULL AND storage_path != ''"
                ).fetchall()
            )
        return [str(p) for p in paths if p]
    finally:
        conn.close()


def _reference_candidates(raw: str) -> list[str]:
    """把数据库里记录的绝对路径换算成归档里的相对路径候选。

    生产环境形如 /app/data/uploads/notes/xxx.pdf，归档条目是 notes/xxx.pdf。
    恢复演练时保存路径可能来自另一台机器，因此按「从长到短的路径后缀」匹配；
    调用方只把它当候选，真正存在与否由归档成员集合决定。
    """
    parts = [p for p in PurePosixPath(raw.replace("\\", "/")).parts if p not in ("", "/")]
    if not parts or any(part == ".." for part in parts):
        return []
    candidates: list[str] = []
    for start in range(len(parts)):
        candidate = "/".join(parts[start:])
        if candidate and candidate not in candidates:
            candidates.append(candidate)
    return candidates


def _relative_reference(raw: str, uploads_root: Path) -> str | None:
    """备份时：把 DB 路径换算为相对 uploads 根的路径；不在根下则返回 None。"""
    try:
        path = Path(raw.replace("\\", "/"))
        if not path.is_absolute():
            # 相对路径按 uploads 根解释
            return PurePosixPath(path.as_posix()).as_posix()
        return path.resolve().relative_to(uploads_root.resolve()).as_posix()
    except (ValueError, OSError):
        return None


def _archive_member_sizes(archive: Path) -> dict[str, int]:
    """读取 tar.gz 成员名与大小（不解压），用于校验引用与稳定性。"""
    sizes: dict[str, int] = {}
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar.getmembers():
            if member.isfile():
                sizes[member.name.replace("\\", "/")] = member.size
    return sizes


def check_db_archive_consistency(
    db_file: Path,
    archive: Path | None,
    uploads_root: Path | None = None,
) -> tuple[list[str], list[str]]:
    """校验数据库里引用的文件（旧 PDF 笔记 + 资料库文件）是否都在上传归档中。

    返回 (引用路径列表, 缺失的引用列表)。archive 为 None 表示本次没有上传归档：
    只要数据库里存在文件引用，就算缺失（绝不放行不一致的备份）。
    """
    references = _db_note_file_paths(db_file)
    members = _archive_member_sizes(archive) if archive and archive.exists() else {}
    missing: list[str] = []
    for raw in references:
        if uploads_root is not None:
            rel = _relative_reference(raw, uploads_root)
            candidates = [rel] if rel else _reference_candidates(raw)
        else:
            candidates = _reference_candidates(raw)
        if not any(candidate in members for candidate in candidates):
            missing.append(raw)
    return references, missing


# ---------------------------------------------------------------------------
# manifest / 备份集
# ---------------------------------------------------------------------------
class BackupSet:
    def __init__(self, manifest_path: Path, data: dict):
        self.manifest_path = manifest_path
        self.data = data
        self.kind = str(data.get("kind", "unknown"))
        try:
            self.created = _parse_iso(str(data["created_at"]))
        except (KeyError, ValueError):
            self.created = datetime.fromtimestamp(
                manifest_path.stat().st_mtime, tz=timezone.utc
            )
        self.files: list[dict] = []
        for entry in data.get("files", []):
            if isinstance(entry, dict) and entry.get("name"):
                self.files.append(entry)

    @property
    def name(self) -> str:
        return self.manifest_path.name

    def paths(self) -> list[Path]:
        out = []
        for entry in self.files:
            name = str(entry["name"])
            if Path(name).name != name:  # 防止清单里出现 ../ 之类路径
                continue
            out.append(self.manifest_path.parent / name)
        return out

    def structural_problems(self) -> list[str]:
        problems = []
        if not self.files:
            problems.append("清单没有记录任何备份文件")
        by_name = {str(entry.get("name", "")): entry for entry in self.files}
        for entry in self.files:
            name = str(entry.get("name", ""))
            if Path(name).name != name:
                problems.append(f"非法文件名：{name!r}")
                continue
            path = self.manifest_path.parent / name
            if path.is_symlink():
                problems.append(f"拒绝符号链接：{name}")
                continue
            if not path.exists() or not path.is_file():
                problems.append(f"缺少文件：{name}")
                continue
            expected_size = entry.get("size")
            if isinstance(expected_size, int) and path.stat().st_size != expected_size:
                problems.append(f"大小不符：{name}")
            expected_sha = str(entry.get("sha256", ""))
            sidecar = _read_expected_sha(path)
            if sidecar is None:
                problems.append(f"缺少校验文件：{name}.sha256")
            elif expected_sha and sidecar != expected_sha:
                problems.append(f"校验文件与清单不一致：{name}")
            # 注意：这里刻意不做全量 SHA256 计算——list / prune 会遍历很多备份，
            # 每次重算大归档代价过高。SHA256 在 verify 与「删除前全量校验」时完成。

        # 清单必须能明确关联数据库与上传归档（同一套备份版本）
        db_meta = self.data.get("database")
        up_meta = self.data.get("uploads")
        for label, meta in (("数据库", db_meta), ("上传归档", up_meta)):
            if not isinstance(meta, dict):
                continue
            file_name = str(meta.get("file", ""))
            entry = by_name.get(file_name)
            if entry is None:
                problems.append(f"清单的{label}文件不在 files 列表中：{file_name!r}")
                continue
            if entry.get("sha256") != meta.get("sha256"):
                problems.append(f"清单的{label} SHA256 与 files 列表不一致")
        consistency = self.data.get("consistency")
        if isinstance(consistency, dict):
            if consistency.get("missing_referenced_pdfs"):
                problems.append("数据库引用的 PDF 在归档中缺失（备份不完整）")
            if consistency.get("db_sha256") and db_meta and isinstance(db_meta, dict):
                if consistency["db_sha256"] != db_meta.get("sha256"):
                    problems.append("一致性记录与数据库 SHA256 不一致")
            if (
                consistency.get("uploads_sha256")
                and up_meta
                and isinstance(up_meta, dict)
                and consistency["uploads_sha256"] != up_meta.get("sha256")
            ):
                problems.append("一致性记录与上传归档 SHA256 不一致")
        return problems

    def is_structurally_valid(self) -> bool:
        return not self.structural_problems()

    def full_problems(self) -> list[str]:
        """完整校验：文件/SHA256/关联关系 + integrity_check + tar 头。

        SHA256 与关联关系由 structural_problems() 负责，这里不重复计算大文件哈希。
        """
        problems = self.structural_problems()
        for entry in self.files:
            name = str(entry.get("name", ""))
            if Path(name).name != name:
                continue  # 非法路径已在 structural_problems 中记录，绝不越界读取
            path = self.manifest_path.parent / name
            if not path.exists() or path.is_symlink():
                continue
            expected = str(entry.get("sha256", ""))
            try:
                actual = _sha256_file(path)
            except OSError as exc:
                problems.append(f"读取失败：{name}（{exc}）")
                continue
            if expected and actual != expected:
                problems.append(f"SHA256 不符：{name}")
            if name.endswith(".db"):
                try:
                    conn = _connect_backup_readonly(path)
                    try:
                        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
                    finally:
                        conn.close()
                    if result != "ok":
                        problems.append(f"integrity_check 失败：{name}（{result}）")
                except sqlite3.Error as exc:
                    problems.append(f"无法打开数据库：{name}（{exc}）")
            elif name.endswith(".tar.gz"):
                try:
                    with tarfile.open(path, "r:gz") as tar:
                        tar.getmembers()
                except (tarfile.TarError, OSError) as exc:
                    problems.append(f"归档损坏：{name}（{exc}）")
        return problems


def load_sets(target: Path) -> list[BackupSet]:
    sets = []
    for manifest in sorted(target.glob(f"{MANIFEST_PREFIX}*.json")):
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"⚠ 跳过无法解析的清单 {manifest.name}：{exc}", file=sys.stderr)
            continue
        sets.append(BackupSet(manifest, data))
    sets.sort(key=lambda item: item.created)
    return sets


# ---------------------------------------------------------------------------
# 备份本体
# ---------------------------------------------------------------------------
def _unique_stem(target: Path, created: datetime, kind: str) -> tuple[str, str]:
    """返回 (数据库文件名主干, manifest 文件名主干)，绝不覆盖已有备份。"""
    stamp = created.strftime("%Y%m%d_%H%M%S")
    suffix = "" if kind == "daily" else f"_{kind.replace('-', '')}"
    stem = f"{stamp}{suffix}"
    index = 2
    while any(
        (target / name).exists()
        for name in (
            f"{DB_PREFIX}{stem}.db",
            f"{UPLOADS_PREFIX}{stem}.tar.gz",
            f"{MANIFEST_PREFIX}{stem}.json",
        )
    ):
        stem = f"{stamp}{suffix}_{index}"
        index += 1
    return f"{DB_PREFIX}{stem}", f"{MANIFEST_PREFIX}{stem}"


def _build_uploads_archive(
    uploads: Path,
    dest: Path,
    expected: dict[str, tuple[int, int]] | None = None,
) -> dict:
    """把 uploads 目录打成 tar.gz；返回文件数 / 大小 / 跳过与大小不符信息。

    expected 是打包前的目录快照（相对路径 -> 大小）。打包完成后逐项比对归档成员
    大小：任何被移走、替换或打包期间继续变化的文件都会进入 skipped/mismatched，
    由调用方判定为「快照不稳定」并重试，绝不让半截文件混进“完整备份”。
    """
    files_added = 0
    dirs_added = 0
    skipped: list[str] = []
    with tarfile.open(dest, "w:gz") as tar:
        for root, dirs, names in os.walk(uploads):
            # 不跟随符号链接目录
            dirs[:] = sorted(
                name for name in dirs if not (Path(root) / name).is_symlink()
            )
            names.sort()
            root_path = Path(root)
            rel_root = root_path.relative_to(uploads)
            if rel_root.as_posix() != ".":
                tar.add(root_path, arcname=rel_root.as_posix(), recursive=False)
                dirs_added += 1
            for name in names:
                item = root_path / name
                if item.is_symlink() or not item.is_file():
                    skipped.append((rel_root / name).as_posix())
                    continue
                arcname = (rel_root / name).as_posix()
                try:
                    tar.add(item, arcname=arcname, recursive=False)
                    files_added += 1
                except (OSError, tarfile.TarError):
                    # 备份期间文件被移除 / 替换：记录下来，由调用方重试或失败。
                    skipped.append(arcname)
    members = _archive_member_sizes(dest)  # 同时完成 tar 头校验
    mismatched: list[str] = []
    if expected is not None:
        for rel, (size, _mtime) in expected.items():
            if members.get(rel) != size:
                mismatched.append(rel)
    return {
        "file_count": files_added,
        "dir_count": dirs_added,
        "skipped_files": skipped,
        "mismatched_files": mismatched,
        "member_count": len(members),
        "size": dest.stat().st_size,
    }


def _table_counts(db_file: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    try:
        conn = sqlite3.connect(str(db_file))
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


class _Unstable(BackupError):
    """数据库快照与上传目录在备份期间发生变化，可安全重试。"""


def _references_missing(
    references: list[str],
    members: dict,
    uploads_root: Path | None,
) -> list[str]:
    missing: list[str] = []
    for raw in references:
        if uploads_root is not None:
            rel = _relative_reference(raw, uploads_root)
            candidates = [rel] if rel else _reference_candidates(raw)
        else:
            candidates = _reference_candidates(raw)
        if not any(candidate in members for candidate in candidates):
            missing.append(raw)
    return missing


def cmd_backup(args: argparse.Namespace) -> int:
    os.umask(0o077)
    created = _now_utc(args.now)
    kind = args.kind
    target = Path(args.target).expanduser().resolve()
    db_path = resolve_db(args.db)
    uploads_path = resolve_uploads(args.uploads, db_path)

    if not db_path.exists():
        raise BackupError(f"找不到数据库文件：{db_path}")
    if db_path.stat().st_size == 0:
        raise BackupError(f"数据库文件为空（0 字节），不是可用的生产库：{db_path}")
    if uploads_path is not None and not uploads_path.exists():
        print(
            f"⚠ 上传目录不存在：{uploads_path}（若数据库引用了 PDF，本次备份会失败）",
            file=sys.stderr,
        )
        uploads_path = None

    attempts = max(1, int(getattr(args, "consistency_retries", DEFAULT_CONSISTENCY_RETRIES)))
    delay = float(getattr(args, "consistency_delay", DEFAULT_CONSISTENCY_DELAY))

    target.mkdir(parents=True, exist_ok=True)
    _chmod(target, 0o700)

    uploads_files, uploads_size = (
        _tree_stats(uploads_path) if uploads_path else (0, 0)
    )
    need = db_path.stat().st_size + uploads_size + 64 * 1024 * 1024  # 64MB 临时余量
    free_before = _check_disk_space(target, need, args.min_free_mb)

    lock_path = target / ".backup.lock"
    with BackupLock(lock_path, args.lock_stale_minutes):
        db_stem, manifest_stem = _unique_stem(target, created, kind)
        db_file = target / f"{db_stem}.db"
        db_tmp = target / (db_file.name + ".tmp")
        archive_file = target / f"{UPLOADS_PREFIX}{db_stem[len(DB_PREFIX):]}.tar.gz"
        archive_tmp = target / (archive_file.name + ".tmp")
        manifest_file = target / f"{manifest_stem}.json"
        manifest_tmp = target / (manifest_file.name + ".tmp")

        files_meta: list[dict] = []
        created_paths: list[Path] = []
        free_after = 0
        archive_sha = ""
        info: dict = {"file_count": 0, "dir_count": 0, "member_count": 0,
                      "skipped_files": [], "mismatched_files": []}
        references: list[str] = []
        used_attempt = 1

        try:
            print(f"  源数据库：{db_path}")
            if uploads_path:
                print(f"  上传目录：{uploads_path}（{uploads_files} 个文件，"
                      f"{uploads_size / 1024:.1f} KB）")
            print(f"  备份目录：{target}（{kind}）")
            print(f"  磁盘剩余：{free_before / 1024 / 1024:.1f} MB")

            integrity = ""
            for attempt in range(1, attempts + 1):
                used_attempt = attempt
                try:
                    # 1) 拍目录快照 + SQLite 在线备份（一致读，绝不复制热文件）
                    before = _uploads_listing(uploads_path) if uploads_path else {}
                    sqlite_online_backup(db_path, db_tmp)
                    conn = sqlite3.connect(str(db_tmp))
                    try:
                        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
                    finally:
                        conn.close()
                    if integrity != "ok":
                        raise BackupError(f"数据库备份完整性校验失败：{integrity}")

                    # 2) 必备业务表：缺表 = 不是本站生产库，绝不生成有效备份
                    _present, missing_tables = _db_required_tables(db_tmp)
                    if missing_tables:
                        raise BackupError(
                            "数据库缺少必备业务表，拒绝生成有效备份："
                            + "、".join(missing_tables)
                        )

                    # 3) 数据库引用的 PDF 必须真实存在；目录在快照期间不能变化
                    references = _db_note_file_paths(db_tmp)
                    if references and uploads_path is None:
                        raise BackupError(
                            f"数据库引用了 {len(references)} 个 PDF，但上传目录不存在，"
                            "拒绝生成不一致的备份"
                        )
                    if uploads_path:
                        after = _uploads_listing(uploads_path)
                        if before != after:
                            raise _Unstable("上传目录在数据库快照期间发生变化")
                        missing_refs = _references_missing(references, after, uploads_path)
                        if missing_refs:
                            raise _Unstable(
                                f"数据库引用的 {len(missing_refs)} 个 PDF 暂时不在上传目录"
                                f"（可能正在上传 / 替换）：{missing_refs[:3]}"
                            )
                        # 4) 打包上传文件，并再次确认归档成员与快照一致
                        info = _build_uploads_archive(uploads_path, archive_tmp, after)
                        if info["skipped_files"] or info["mismatched_files"]:
                            raise _Unstable(
                                "打包期间文件被移走 / 替换 / 大小变化："
                                f"{info['skipped_files'][:3] or info['mismatched_files'][:3]}"
                            )
                        final = _uploads_listing(uploads_path)
                        if final != after:
                            raise _Unstable("上传目录在打包完成后又发生变化")
                        members = _archive_member_sizes(archive_tmp)
                        missing_in_archive = _references_missing(
                            references, members, uploads_path
                        )
                        if missing_in_archive:
                            raise _Unstable(
                                f"数据库引用的 {len(missing_in_archive)} 个 PDF "
                                "没有进入归档"
                            )
                    else:
                        after = {}
                        info = {"file_count": 0, "dir_count": 0,
                                "member_count": 0, "skipped_files": [],
                                "mismatched_files": []}
                    break
                except _Unstable as exc:
                    for path in (db_tmp, archive_tmp):
                        try:
                            path.unlink(missing_ok=True)
                        except OSError:
                            pass
                    if attempt < attempts:
                        print(
                            f"  ⚠ 第 {attempt}/{attempts} 次快照不稳定（{exc}），"
                            f"{delay:g}s 后重试…",
                            file=sys.stderr,
                        )
                        time.sleep(delay)
                        continue
                    raise BackupError(
                        f"连续 {attempts} 次尝试，上传文件与数据库始终不一致，"
                        f"拒绝生成不完整备份（{exc}）"
                    )

            # 5) 快照稳定后才落盘：数据库 -> 上传归档 -> SHA256 -> manifest（最后）
            os.replace(db_tmp, db_file)
            created_paths.append(db_file)
            db_sha = _write_sha256(db_file)
            db_size = db_file.stat().st_size
            files_meta.append(
                {"name": db_file.name, "size": db_size, "sha256": db_sha}
            )
            print(f"✓ 数据库备份：{db_file.name}（{db_size / 1024:.1f} KB，"
                  f"integrity_check = {integrity}）")

            uploads_meta = None
            if uploads_path is not None:
                os.replace(archive_tmp, archive_file)
                created_paths.append(archive_file)
                archive_sha = _write_sha256(archive_file)
                files_meta.append(
                    {
                        "name": archive_file.name,
                        "size": archive_file.stat().st_size,
                        "sha256": archive_sha,
                    }
                )
                uploads_meta = {
                    "file": archive_file.name,
                    "size": archive_file.stat().st_size,
                    "sha256": archive_sha,
                    "file_count": info["file_count"],
                    "dir_count": info["dir_count"],
                    "member_count": info["member_count"],
                    "skipped_files": info["skipped_files"],
                    "source": str(uploads_path),
                }
                print(f"✓ 上传文件备份：{archive_file.name}"
                      f"（{info['file_count']} 个文件，"
                      f"{archive_file.stat().st_size / 1024:.1f} KB）")

            free_after = shutil.disk_usage(target).free
            manifest = {
                "schema": 2,
                "tool_version": TOOL_VERSION,
                "created_at": created.isoformat(),
                "kind": kind,
                "hostname": socket.gethostname(),
                "bundle": db_stem[len(DB_PREFIX):],
                "database": {
                    "file": db_file.name,
                    "size": db_size,
                    "sha256": db_sha,
                    "integrity_check": integrity,
                    "schema_version": _db_schema_version(db_file),
                    "required_tables": _db_required_tables_for_manifest(db_file),
                    "table_counts": _table_counts(db_file),
                },
                "uploads": uploads_meta,
                "consistency": {
                    "checked": True,
                    "attempts": used_attempt,
                    "db_sha256": db_sha,
                    "uploads_sha256": archive_sha or None,
                    "referenced_pdf_count": len(references),
                    "missing_referenced_pdfs": [],
                    "uploads_snapshot_stable": True,
                },
                "disk_free_bytes_after": free_after,
                "files": files_meta,
            }
            _write_text_atomic(
                manifest_tmp, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
            )
            os.replace(manifest_tmp, manifest_file)
        except BaseException:
            # 只清理本次半成品；已经存在的旧备份绝不触碰。
            for path in (db_tmp, archive_tmp, manifest_tmp):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            for path in created_paths:
                try:
                    path.unlink(missing_ok=True)
                    (path.parent / (path.name + ".sha256")).unlink(missing_ok=True)
                except OSError:
                    pass
            raise

        sidecars = [target / (db_file.name + ".sha256")]
        if uploads_path:
            sidecars.append(target / (archive_file.name + ".sha256"))
        for path in [db_file, archive_file if uploads_path else None,
                     manifest_file, *sidecars]:
            if path is not None and path.exists():
                _chmod(path, 0o600)
        _chmod(lock_path, 0o600)

        print(f"✓ 清单：{manifest_file}")
        print(f"  校验值：{db_file.name}.sha256"
              + (f" / {archive_file.name}.sha256" if uploads_path else ""))
        print(f"  一致性：数据库引用 PDF {len(references)} 个，全部存在于归档中"
              if references else "  一致性：数据库没有 PDF 引用")
        print(f"  磁盘剩余（备份后）：{free_after / 1024 / 1024:.1f} MB")

        # 6) 验证成功后，才允许清理过期备份（仍在锁内，避免与并发备份交错）
        if not args.no_prune and kind in ("daily", "pre-deploy"):
            try:
                _prune(
                    target,
                    created,
                    args,
                    protect={manifest_file.name},
                )
            except Exception as exc:  # 清理失败不能把一次成功的备份报成失败
                print(f"⚠ 旧备份清理未完成（备份本身已成功）：{exc}", file=sys.stderr)

        print(
            f"BACKUP_OK kind={kind} manifest={manifest_file.name} "
            f"files={len(files_meta)} references={len(references)}"
        )
        print(f"BACKUP_MANIFEST={manifest_file}")
    return 0


# ---------------------------------------------------------------------------
# 保留策略
# ---------------------------------------------------------------------------
def _keep_names(
    sets: list[BackupSet], now: datetime, args: argparse.Namespace
) -> set[str]:
    """计算应保留的 manifest 文件名。

    daily：30 天每日 + 之后 12 周每周一份 + 再之后 12 个月每月一份；
    pre-deploy：最近 20 份；manual：全部保留；未知类型：全部保留。
    最新一份有效备份、仅剩一份时的最后备份，都由调用方额外保护。
    """
    keep: set[str] = set()
    valid = [item for item in sets if item.is_structurally_valid()]
    if not valid:
        return keep

    for item in valid:
        if item.kind == "manual" or item.kind == "unknown":
            keep.add(item.name)

    daily = [item for item in valid if item.kind == "daily"]
    weekly_best: dict[tuple[int, int], BackupSet] = {}
    monthly_best: dict[tuple[int, int], BackupSet] = {}
    daily_window = timedelta(days=args.keep_daily)
    weekly_window = timedelta(days=args.keep_daily + 7 * args.keep_weekly)
    monthly_window = timedelta(
        days=args.keep_daily + 7 * args.keep_weekly + args.keep_monthly * 31
    )
    for item in daily:
        age = now - item.created
        if age <= daily_window:
            keep.add(item.name)
        elif age <= weekly_window:
            key = item.created.isocalendar()[:2]
            current = weekly_best.get(key)
            if current is None or item.created > current.created:
                weekly_best[key] = item
        elif age <= monthly_window:
            key = (item.created.year, item.created.month)
            current = monthly_best.get(key)
            if current is None or item.created > current.created:
                monthly_best[key] = item
    keep.update(item.name for item in weekly_best.values())
    keep.update(item.name for item in monthly_best.values())

    predeploy = sorted(
        (item for item in valid if item.kind == "pre-deploy"),
        key=lambda item: item.created,
        reverse=True,
    )
    keep.update(item.name for item in predeploy[: args.keep_pre_deploy])

    return keep


def _delete_set(item: BackupSet) -> int:
    """删除一套过期备份。只删本目录内的普通文件，绝不跟随符号链接越界。"""
    base = item.manifest_path.parent.resolve()
    freed = 0

    def _safe_unlink(path: Path) -> None:
        nonlocal freed
        try:
            # 父目录必须是备份目录本身（paths() 已过滤 ../ 之类，这里是二次防线）
            if path.parent.resolve() != base:
                return
            if path.is_symlink():
                # 只删链接本身也不会跟随，但过期备份里出现链接本身就不正常，留给人工
                print(f"  ⚠ 跳过符号链接：{path.name}（保留待人工确认）")
                return
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                return
            freed += info.st_size
            path.unlink()
        except OSError:
            pass

    for path in item.paths():
        _safe_unlink(path)
        side = path.parent / (path.name + ".sha256")
        if side.exists():
            _safe_unlink(side)
    _safe_unlink(item.manifest_path)
    return freed


def _prune(
    target: Path,
    now: datetime,
    args: argparse.Namespace,
    protect: set[str] | None = None,
    dry_run: bool = False,
) -> int:
    protect = set(protect or ())
    sets = load_sets(target)
    if len(sets) <= 1:
        print("  当前只有一份或零份备份，按规则不清理。")
        return 0

    valid = [item for item in sets if item.is_structurally_valid()]
    if len(valid) <= 1:
        print("  有效备份只剩一份，按规则不清理。")
        return 0

    keep = _keep_names(sets, now, args)
    newest = max(valid, key=lambda item: item.created)
    keep.add(newest.name)
    keep.update(protect)
    # 结构不完整的备份一律保留，留给人工排查，绝不自动删除
    keep.update(item.name for item in sets if not item.is_structurally_valid())

    candidates = [
        item
        for item in sets
        if item.name not in keep and item.is_structurally_valid()
    ]
    if not candidates:
        print("  没有需要清理的过期备份。")
        return 0

    remaining = {item.name for item in valid} - set()
    freed_total = 0
    removed = 0
    for item in sorted(candidates, key=lambda item: item.created):
        # 删除前再完整校验一次：校验不过就保留，绝不删「不确定是否有效」的备份
        problems = item.full_problems()
        if problems:
            print(f"  ⚠ 保留 {item.name}：删除前校验未通过（{problems[0]}）")
            continue
        # 永远保留最后一份有效备份
        others = remaining - {item.name}
        if not others:
            print("  ⚠ 只剩这一份有效备份，停止清理。")
            break
        if dry_run:
            print(f"  [dry-run] 将删除 {item.name}")
            remaining.discard(item.name)
            continue
        freed = _delete_set(item)
        remaining.discard(item.name)
        removed += 1
        freed_total += freed
        print(f"  清理旧备份：{item.manifest_path.name}（释放 {freed / 1024:.1f} KB）")

    if dry_run:
        print("  dry-run 结束，未删除任何文件。")
    elif removed:
        print(f"✓ 清理完成：删除 {removed} 份，释放 {freed_total / 1024:.1f} KB")
    else:
        print("  没有实际删除任何备份。")
    return 0


# ---------------------------------------------------------------------------
# list / verify / prune 子命令
# ---------------------------------------------------------------------------
def cmd_list(args: argparse.Namespace) -> int:
    target = Path(args.target).expanduser().resolve()
    if not target.exists():
        print(f"备份目录不存在：{target}")
        return 1
    sets = load_sets(target)
    if not sets:
        legacy = sorted(target.glob(f"{DB_PREFIX}*.db"))
        if legacy:
            print(f"{target} 下没有带清单的 v1.6.3 备份，但有 {len(legacy)} 份旧备份：")
            for item in legacy:
                print(f"  - {item.name}（{item.stat().st_size / 1024:.1f} KB）")
        else:
            print(f"{target} 下还没有任何备份。")
        return 0

    print(f"备份目录：{target}")
    print("（按时间从新到旧；VALID = 结构完整，不代表刚刚做过 SHA256 全量校验）")
    for item in reversed(sets):
        db = item.data.get("database", {}) if isinstance(item.data.get("database"), dict) else {}
        uploads = item.data.get("uploads")
        db_size = int(db.get("size", 0)) / 1024
        upload_count = uploads.get("file_count") if isinstance(uploads, dict) else None
        problems = item.structural_problems()
        state = "VALID" if not problems else f"INVALID({problems[0]})"
        created = item.created.strftime("%Y-%m-%d %H:%M:%S")
        extra = (
            f"uploads={upload_count} 个文件"
            if upload_count is not None
            else "uploads=无"
        )
        print(
            f"  {created} UTC  {item.kind:<10}  "
            f"db={db_size:.1f}KB  {extra}  {state}  {item.manifest_path.name}"
        )
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    target = Path(args.target).expanduser().resolve()
    sets = load_sets(target)
    if not sets:
        print(f"{target} 下没有可校验的备份清单。")
        return 1
    if args.latest:
        selected = [sets[-1]]
    elif args.name:
        def _db_name(item: BackupSet) -> str | None:
            db_meta = item.data.get("database")
            if isinstance(db_meta, dict):
                value = db_meta.get("file")
                return str(value) if value else None
            return None

        selected = [
            item
            for item in sets
            if args.name in (item.manifest_path.name, _db_name(item))
        ]
        if not selected:
            print(f"找不到指定备份：{args.name}")
            return 1
    else:
        selected = sets

    failed = 0
    for item in selected:
        problems = item.full_problems()
        if problems:
            failed += 1
            print(f"✗ {item.manifest_path.name} 校验失败：")
            for problem in problems:
                print(f"    - {problem}")
        else:
            print(f"✓ {item.manifest_path.name} 校验通过（SHA256 + integrity_check）")
    if failed:
        print(f"共 {failed} 份备份校验失败。")
        return 1
    print(f"共 {len(selected)} 份备份全部校验通过。")
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    target = Path(args.target).expanduser().resolve()
    if not target.exists():
        print(f"备份目录不存在：{target}")
        return 1
    lock_path = target / ".backup.lock"
    with BackupLock(lock_path, args.lock_stale_minutes):
        return _prune(target, _now_utc(args.now), args, dry_run=args.dry_run)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _add_target(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--target", required=True, help="备份目录（宿主挂载点）")


def _add_retention(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--keep-daily", type=int, default=30, help="保留最近 N 天每日备份")
    parser.add_argument("--keep-weekly", type=int, default=12, help="每日窗口之后保留最近 N 周的每周备份")
    parser.add_argument("--keep-monthly", type=int, default=12, help="周窗口之后保留最近 N 月的每月备份")
    parser.add_argument("--keep-pre-deploy", type=int, default=20, help="部署前备份保留最近 N 份")
    parser.add_argument("--now", help="测试用：覆盖当前 UTC 时间（ISO 格式）")
    parser.add_argument("--lock-stale-minutes", type=int, default=180, help="锁超过 N 分钟视为残留（默认 180）")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="沉积 Learning Hub v1.6.3 卷外备份工具（SQLite + 上传文件）"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    backup = sub.add_parser("backup", help="执行一次备份")
    _add_target(backup)
    _add_retention(backup)
    backup.add_argument("--db", help="数据库文件（默认取 DATABASE_URL）")
    backup.add_argument("--uploads", help="上传目录（默认取 DATA_DIR/uploads）")
    backup.add_argument(
        "--kind",
        choices=("daily", "pre-deploy", "manual"),
        default="daily",
        help="备份类型，决定保留策略",
    )
    backup.add_argument("--min-free-mb", type=int, default=512, help="备份后至少保留的磁盘余量")
    backup.add_argument("--no-prune", action="store_true", help="本次不清理旧备份")
    backup.add_argument(
        "--consistency-retries", type=int, default=DEFAULT_CONSISTENCY_RETRIES,
        help="数据库与上传目录不一致时的重试次数（默认 3）",
    )
    backup.add_argument(
        "--consistency-delay", type=float, default=DEFAULT_CONSISTENCY_DELAY,
        help="每次重试前等待秒数（默认 2）",
    )
    backup.set_defaults(func=cmd_backup)

    listing = sub.add_parser("list", help="列出备份清单")
    _add_target(listing)
    listing.set_defaults(func=cmd_list)

    verify = sub.add_parser("verify", help="全量校验备份（SHA256 + integrity_check）")
    _add_target(verify)
    verify.add_argument("--name", help="只校验指定 manifest 或数据库文件名")
    verify.add_argument("--latest", action="store_true", help="只校验最新一份备份")
    verify.set_defaults(func=cmd_verify)

    prune = sub.add_parser("prune", help="按保留策略清理（删除前会完整校验）")
    _add_target(prune)
    _add_retention(prune)
    prune.add_argument("--dry-run", action="store_true", help="只打印将要删除的内容")
    prune.set_defaults(func=cmd_prune)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        return int(args.func(args))
    except LockError as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 2
    except BackupError as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 1
    except sqlite3.Error as exc:
        print(f"✗ SQLite 备份失败：{exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"✗ 文件系统错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
