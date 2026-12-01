"""v1.7.0 备份一致性回归：资料库文件（library_files.storage_path）必须纳入校验。

只用临时 SQLite 与虚拟文件，不接触生产数据。
"""
import sqlite3
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

from tests.v170 import support  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import backup_system as bs  # noqa: E402


class BackupConsistencyV170Test(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="chl_v170_bak_"))
        self.uploads = self.tmp / "uploads"
        (self.uploads / "library").mkdir(parents=True)
        self.lib_file = self.uploads / "library" / "abc123.txt"
        self.lib_file.write_bytes(b"hello library")

        self.db = self.tmp / "chenji.db"
        conn = sqlite3.connect(self.db)
        try:
            conn.executescript(
                """
                CREATE TABLE note_items(id INTEGER PRIMARY KEY, file_path TEXT);
                CREATE TABLE library_files(id INTEGER PRIMARY KEY, storage_path TEXT);
                """
            )
            conn.execute(
                "INSERT INTO library_files(storage_path) VALUES(?)",
                (str(self.lib_file).replace("\\", "/"),),
            )
            conn.commit()
        finally:
            conn.close()

    def _make_archive(self):
        archive = self.tmp / "uploads.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(self.lib_file, arcname="library/abc123.txt")
        return archive

    def test_library_file_included_in_consistency(self):
        archive = self._make_archive()
        references, missing = bs.check_db_archive_consistency(
            self.db, archive, self.uploads
        )
        self.assertTrue(any("library" in r.replace("\\", "/") for r in references))
        self.assertEqual(missing, [])

    def test_missing_archive_fails_consistency(self):
        references, missing = bs.check_db_archive_consistency(
            self.db, None, self.uploads
        )
        self.assertTrue(references)
        self.assertTrue(missing)


class BackupSchemaVersionTest(unittest.TestCase):
    """升级后的库必须校验 v1.7.0 新表；升级前的旧库允许没有新表。"""

    def _make_db(self, tables: dict[str, str]):
        tmp = Path(tempfile.mkdtemp(prefix="chl_v170_schema_"))
        db = tmp / "chenji.db"
        conn = sqlite3.connect(db)
        try:
            for ddl in tables.values():
                conn.execute(ddl)
            conn.commit()
        finally:
            conn.close()
        return db

    def test_legacy_db_allowed(self):
        db = self._make_db(
            {
                name: f"CREATE TABLE {name}(id INTEGER PRIMARY KEY)"
                for name in bs.REQUIRED_TABLES
            }
        )
        _, missing = bs._db_required_tables(db)
        self.assertEqual(missing, [])
        self.assertEqual(bs._db_schema_version(db), "legacy")

    def test_v170_partial_db_rejected(self):
        # 出现一张新表 → 视为升级后的库，其余五张缺失必须报错
        tables = {name: f"CREATE TABLE {name}(id INTEGER PRIMARY KEY)" for name in bs.REQUIRED_TABLES}
        tables["library_files"] = "CREATE TABLE library_files(id INTEGER PRIMARY KEY, storage_path TEXT)"
        db = self._make_db(tables)
        _, missing = bs._db_required_tables(db)
        self.assertIn("knowledge_notes", missing)
        self.assertIn("ai_usage_logs", missing)
        self.assertEqual(bs._db_schema_version(db), "v1.7.0")

    def test_v170_complete_db(self):
        tables = {name: f"CREATE TABLE {name}(id INTEGER PRIMARY KEY)" for name in (*bs.REQUIRED_TABLES, *bs.V170_TABLES)}
        db = self._make_db(tables)
        _, missing = bs._db_required_tables(db)
        self.assertEqual(missing, [])


class FullRestoreRehearsalTest(unittest.TestCase):
    """完整备份 → 隔离临时目录恢复 → 逐表 / 逐文件核对（不碰生产）。"""

    TABLES = {
        "users": "CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT, is_admin INTEGER)",
        "articles": "CREATE TABLE articles(id INTEGER PRIMARY KEY, title TEXT, status TEXT)",
        "plans": "CREATE TABLE plans(id INTEGER PRIMARY KEY, date TEXT, title TEXT)",
        "note_sections": "CREATE TABLE note_sections(id INTEGER PRIMARY KEY, title TEXT)",
        "note_items": "CREATE TABLE note_items(id INTEGER PRIMARY KEY, title TEXT, file_path TEXT)",
        "about_profiles": "CREATE TABLE about_profiles(id INTEGER PRIMARY KEY, site_title TEXT, home_markdown TEXT)",
        "library_folders": "CREATE TABLE library_folders(id INTEGER PRIMARY KEY, name TEXT)",
        "library_files": "CREATE TABLE library_files(id INTEGER PRIMARY KEY, original_name TEXT, storage_path TEXT, is_deleted INTEGER)",
        "knowledge_notes": "CREATE TABLE knowledge_notes(id INTEGER PRIMARY KEY, title TEXT, library_file_id INTEGER)",
        "ai_conversations": "CREATE TABLE ai_conversations(id INTEGER PRIMARY KEY, title TEXT)",
        "ai_messages": "CREATE TABLE ai_messages(id INTEGER PRIMARY KEY, conversation_id INTEGER, role TEXT, content TEXT)",
        "ai_usage_logs": "CREATE TABLE ai_usage_logs(id INTEGER PRIMARY KEY, prompt_tokens INTEGER, estimated_cost REAL)",
    }

    def test_backup_and_restore_roundtrip(self):
        root = Path(tempfile.mkdtemp(prefix="chl_v170_full_"))
        db = root / "prod" / "chenji_hub.db"
        db.parent.mkdir(parents=True)
        uploads = root / "prod" / "uploads"
        (uploads / "notes").mkdir(parents=True)
        (uploads / "library").mkdir(parents=True)
        (uploads / "notes" / "note.pdf").write_bytes(b"%PDF-1.4 notes")
        (uploads / "library" / "keep.bin").write_bytes(b"keep-data")
        (uploads / "library" / "trash.bin").write_bytes(b"trash-data")

        conn = sqlite3.connect(db)
        try:
            for ddl in self.TABLES.values():
                conn.execute(ddl)
            conn.execute("INSERT INTO users VALUES(1,'admin',1)")
            conn.execute("INSERT INTO articles VALUES(1,'旧文章','published')")
            conn.execute("INSERT INTO plans VALUES(1,'2026-11-01','计划')")
            conn.execute("INSERT INTO note_sections VALUES(1,'PDF')")
            conn.execute(
                "INSERT INTO note_items VALUES(1,'旧笔记',?)",
                (str(uploads / "notes" / "note.pdf"),),
            )
            conn.execute("INSERT INTO about_profiles VALUES(1,'标题','# 正文')")
            conn.execute("INSERT INTO library_folders VALUES(1,'数学')")
            conn.execute(
                "INSERT INTO library_files VALUES(1,'keep.bin',?,0)",
                (str(uploads / "library" / "keep.bin"),),
            )
            conn.execute(
                "INSERT INTO library_files VALUES(2,'trash.bin',?,1)",
                (str(uploads / "library" / "trash.bin"),),
            )
            conn.execute("INSERT INTO knowledge_notes VALUES(1,'知识',1)")
            conn.execute("INSERT INTO ai_conversations VALUES(1,'对话')")
            conn.execute("INSERT INTO ai_messages VALUES(1,1,'user','问题')")
            conn.execute("INSERT INTO ai_messages VALUES(2,1,'assistant','回答')")
            conn.execute("INSERT INTO ai_usage_logs VALUES(1,123,0.0001)")
            conn.commit()
        finally:
            conn.close()

        backup_dir = root / "backups"
        args = bs.build_parser().parse_args(
            [
                "backup", "--target", str(backup_dir), "--kind", "manual",
                "--db", str(db), "--uploads", str(uploads), "--no-prune",
            ]
        )
        self.assertEqual(int(args.func(args)), 0)

        # 隔离恢复目标（完全在项目外）
        restore_root = root / "restored"
        restore_db = restore_root / "chenji_hub.db"
        restore_uploads = restore_root / "uploads"
        import restore_bundle

        restore_bundle.main(
            [
                "--backup-dir", str(backup_dir),
                "--db", str(restore_db),
                "--uploads-dir", str(restore_uploads),
                "--yes",
            ]
        )

        conn = sqlite3.connect(restore_db)
        try:
            for table, expected in {
                "users": 1, "articles": 1, "plans": 1, "note_sections": 1,
                "note_items": 1, "about_profiles": 1, "library_folders": 1,
                "library_files": 2, "knowledge_notes": 1,
                "ai_conversations": 1, "ai_messages": 2, "ai_usage_logs": 1,
            }.items():
                count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                self.assertEqual(count, expected, table)
            # 历史公开文章权限与首页配置保持不变
            self.assertEqual(
                conn.execute("SELECT status FROM articles WHERE id=1").fetchone()[0],
                "published",
            )
            self.assertEqual(
                conn.execute("SELECT site_title FROM about_profiles WHERE id=1").fetchone()[0],
                "标题",
            )
            # 回收站资料与关联关系仍在
            self.assertEqual(
                conn.execute("SELECT is_deleted FROM library_files WHERE id=2").fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute("SELECT library_file_id FROM knowledge_notes WHERE id=1").fetchone()[0], 1
            )
        finally:
            conn.close()

        for rel, content in {
            "notes/note.pdf": b"%PDF-1.4 notes",
            "library/keep.bin": b"keep-data",
            "library/trash.bin": b"trash-data",
        }.items():
            restored = restore_uploads / rel
            self.assertTrue(restored.is_file(), rel)
            self.assertEqual(restored.read_bytes(), content, rel)


if __name__ == "__main__":
    unittest.main()
