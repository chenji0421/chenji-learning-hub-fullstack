"""v1.8.0 备份一致性：按 schema 版本校验新表，升级后不再只查旧核心表。"""
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

# 本文件可能单独运行：先声明测试上下文，避免导入 app 时触碰真实数据库路径
os.environ.setdefault("CHENJI_TEST_MODE", "1")
os.environ.setdefault(
    "DATABASE_URL", f"sqlite:///{Path(tempfile.mkdtemp(prefix='v180_bk_env_')).as_posix()}/x.db"
)

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

import backup_system as bs  # noqa: E402

BASE = """
CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT);
CREATE TABLE articles(id INTEGER PRIMARY KEY, title TEXT);
CREATE TABLE plans(id INTEGER PRIMARY KEY, date TEXT);
CREATE TABLE note_sections(id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE note_items(id INTEGER PRIMARY KEY, title TEXT, file_path TEXT);
"""


def _ddl(tables):
    return "".join(f"CREATE TABLE {t}(id INTEGER PRIMARY KEY, x TEXT);\n" for t in tables)


def _make_db(tables) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="v180_bk_")) / "db.sqlite"
    conn = sqlite3.connect(str(tmp))
    try:
        conn.executescript(BASE + _ddl(tables))
        conn.commit()
    finally:
        conn.close()
    return tmp


class BackupSchemaTest(unittest.TestCase):
    def test_v180_tables_match_models(self):
        from app.kb_models import V180_TABLES

        self.assertEqual(tuple(V180_TABLES), tuple(bs.V180_TABLES))

    def test_legacy_db_allowed(self):
        db = _make_db([])
        self.assertEqual(bs._db_schema_version(db), "legacy")
        present, missing = bs._db_required_tables(db)
        self.assertEqual(missing, [])
        self.assertIn("users", present)

    def test_v170_db_requires_v170_tables(self):
        db = _make_db(bs.V170_TABLES)
        self.assertEqual(bs._db_schema_version(db), "v1.7.0")
        _present, missing = bs._db_required_tables(db)
        self.assertEqual(missing, [])
        manifest = bs._db_required_tables_for_manifest(db)
        self.assertNotIn("documents", manifest)

    def test_v180_db_requires_all_new_tables(self):
        db = _make_db(tuple(bs.V170_TABLES) + tuple(bs.V180_TABLES))
        self.assertEqual(bs._db_schema_version(db), "v1.8.0")
        _present, missing = bs._db_required_tables(db)
        self.assertEqual(missing, [])
        manifest = bs._db_required_tables_for_manifest(db)
        for t in bs.V180_TABLES:
            self.assertIn(t, manifest)

    def test_partial_v180_db_is_rejected(self):
        tables = list(bs.V170_TABLES) + list(bs.V180_TABLES)
        tables.remove("agent_tool_calls")
        db = _make_db(tables)
        _present, missing = bs._db_required_tables(db)
        self.assertIn("agent_tool_calls", missing)

    def test_missing_v170_also_required_when_v180_present(self):
        tables = list(bs.V180_TABLES)  # 有 v1.8 表但缺 v1.7 表
        db = _make_db(tables)
        _present, missing = bs._db_required_tables(db)
        self.assertIn("knowledge_notes", missing)


if __name__ == "__main__":
    unittest.main()
