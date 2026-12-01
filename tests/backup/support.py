"""备份 / 恢复回归测试的公共工具：只生成临时 SQLite 与假 PDF，不含真实数据。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

REQUIRED_SCHEMA = """
CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT, password_hash TEXT,
                   is_admin INTEGER, recovery_email TEXT, email_verified_at TEXT,
                   session_epoch INTEGER DEFAULT 0);
CREATE TABLE articles(id INTEGER PRIMARY KEY, title TEXT, status TEXT);
CREATE TABLE plans(id INTEGER PRIMARY KEY, date TEXT, title TEXT);
CREATE TABLE note_sections(id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE note_items(id INTEGER PRIMARY KEY, title TEXT, file_path TEXT, file_size INTEGER);
"""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_sha(path: Path) -> str:
    digest = sha256_file(path)
    path.with_name(path.name + ".sha256").write_text(
        f"{digest}  {path.name}\n", encoding="utf-8"
    )
    return digest


def make_db(
    path: Path,
    uploads_root: Path | None = None,
    note_relpaths: tuple[str, ...] = (),
    with_note_table: bool = True,
    with_required_tables: bool = True,
) -> Path:
    """建一个最小测试库：用户 / 文章 / 计划 / 笔记分区 / 笔记条目。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        script = REQUIRED_SCHEMA
        if not with_required_tables:
            script = "CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT);"
        if not with_note_table:
            script = script.replace(
                "CREATE TABLE note_items(id INTEGER PRIMARY KEY, title TEXT, "
                "file_path TEXT, file_size INTEGER);",
                "",
            )
        conn.executescript(script)
        if not with_required_tables:
            conn.execute("INSERT INTO users(username) VALUES('tester')")
        else:
            conn.execute(
                "INSERT INTO users(username, password_hash, is_admin, recovery_email, "
                "email_verified_at, session_epoch) VALUES('tester','hash',1,"
                "'tester@example.invalid','2026-01-01T00:00:00',3)"
            )
            conn.execute("INSERT INTO articles(title, status) VALUES('测试文章','published')")
            conn.execute("INSERT INTO plans(date, title) VALUES('2026-12-01','测试计划')")
            conn.execute("INSERT INTO note_sections(name) VALUES('测试分区')")
        if uploads_root is not None:
            for rel in note_relpaths:
                abs_path = uploads_root / rel
                conn.execute(
                    "INSERT INTO note_items(title, file_path, file_size) VALUES(?,?,?)",
                    (rel, str(abs_path).replace("\\", "/"), abs_path.stat().st_size
                     if abs_path.exists() else 0),
                )
        conn.commit()
    finally:
        conn.close()
    return path


def make_uploads(root: Path, relpaths: tuple[str, ...] = ("notes/a.pdf",)) -> Path:
    uploads = root / "uploads"
    for rel in relpaths:
        item = uploads / rel
        item.parent.mkdir(parents=True, exist_ok=True)
        item.write_bytes(b"%PDF-1.4\n" + rel.encode("utf-8"))
    return uploads


def backup_args(target: Path, db: Path, uploads: Path | None, **overrides):
    class Args:
        pass

    args = Args()
    args.target = str(target)
    args.db = str(db)
    args.uploads = str(uploads) if uploads else None
    args.kind = "daily"
    args.now = "2026-12-01T03:00:00Z"
    args.min_free_mb = 0
    args.lock_stale_minutes = 60
    args.no_prune = True
    args.keep_daily = 30
    args.keep_weekly = 12
    args.keep_monthly = 12
    args.keep_pre_deploy = 20
    args.consistency_retries = 2
    args.consistency_delay = 0
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


def manifests(target: Path) -> list[Path]:
    return sorted(target.glob("chenji_backup_*.json"))


def craft_set(
    target: Path,
    stem: str,
    db_file: Path,
    archive_file: Path | None,
    missing: list[str] | None = None,
    references: int = 0,
) -> Path:
    """手工拼一套“结构上完整”的备份，用于测试恢复侧的交叉校验。"""
    target.mkdir(parents=True, exist_ok=True)
    dest_db = target / f"chenji_hub_{stem}.db"
    dest_db.write_bytes(db_file.read_bytes())
    db_sha = write_sha(dest_db)
    files = [{"name": dest_db.name, "size": dest_db.stat().st_size, "sha256": db_sha}]
    uploads_meta = None
    up_sha = None
    if archive_file is not None:
        dest_tar = target / f"chenji_uploads_{stem}.tar.gz"
        dest_tar.write_bytes(archive_file.read_bytes())
        up_sha = write_sha(dest_tar)
        files.append(
            {"name": dest_tar.name, "size": dest_tar.stat().st_size, "sha256": up_sha}
        )
        uploads_meta = {
            "file": dest_tar.name,
            "size": dest_tar.stat().st_size,
            "sha256": up_sha,
            "file_count": 0,
        }
    manifest = {
        "schema": 2,
        "tool_version": "1.6.3",
        "created_at": "2026-12-01T03:00:00+00:00",
        "kind": "daily",
        "bundle": stem,
        "database": {
            "file": dest_db.name,
            "size": dest_db.stat().st_size,
            "sha256": db_sha,
            "integrity_check": "ok",
            "required_tables": [],
            "table_counts": {},
        },
        "uploads": uploads_meta,
        "consistency": {
            "checked": True,
            "attempts": 1,
            "db_sha256": db_sha,
            "uploads_sha256": up_sha,
            "referenced_pdf_count": references,
            "missing_referenced_pdfs": missing or [],
            "uploads_snapshot_stable": True,
        },
        "files": files,
    }
    manifest_path = target / f"chenji_backup_{stem}.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                             encoding="utf-8")
    return manifest_path


def make_tar(path: Path, members: dict[str, bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "w:gz") as tar:
        for name, data in members.items():
            import io

            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path
