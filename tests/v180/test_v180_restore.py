"""v1.8.0 完整备份 → 隔离目录恢复演练。

覆盖：首页配置、历史文章 / 笔记、资料文件与分类、回收站资料、知识笔记与关联文件、
AI 对话与消息、AI 用量记录，以及 v1.8.0 的队列 / 文档 / 分块 / 向量 / 知识点 /
关联 / Agent 执行记录。恢复后逐表核对，并校验文件引用与字节内容。
全部在临时目录完成，绝不接触生产数据库与真实备份。
"""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import backup_system as bs  # noqa: E402
import restore_bundle  # noqa: E402

TABLES = {
    "users": "CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT, is_admin INTEGER)",
    "articles": "CREATE TABLE articles(id INTEGER PRIMARY KEY, title TEXT, status TEXT)",
    "plans": "CREATE TABLE plans(id INTEGER PRIMARY KEY, date TEXT, title TEXT)",
    "note_sections": "CREATE TABLE note_sections(id INTEGER PRIMARY KEY, name TEXT)",
    "note_items": "CREATE TABLE note_items(id INTEGER PRIMARY KEY, title TEXT, file_path TEXT)",
    "about_profiles": "CREATE TABLE about_profiles(id INTEGER PRIMARY KEY, site_title TEXT, home_markdown TEXT)",
    "library_folders": "CREATE TABLE library_folders(id INTEGER PRIMARY KEY, name TEXT, ai_disabled INTEGER)",
    "library_files": "CREATE TABLE library_files(id INTEGER PRIMARY KEY, original_name TEXT, storage_path TEXT, is_deleted INTEGER, ai_excluded INTEGER)",
    "knowledge_notes": "CREATE TABLE knowledge_notes(id INTEGER PRIMARY KEY, title TEXT, library_file_id INTEGER, source TEXT)",
    "ai_conversations": "CREATE TABLE ai_conversations(id INTEGER PRIMARY KEY, title TEXT)",
    "ai_messages": "CREATE TABLE ai_messages(id INTEGER PRIMARY KEY, conversation_id INTEGER, role TEXT, content TEXT)",
    "ai_usage_logs": "CREATE TABLE ai_usage_logs(id INTEGER PRIMARY KEY, prompt_tokens INTEGER, estimated_cost REAL)",
    "app_settings": "CREATE TABLE app_settings(key TEXT PRIMARY KEY, value TEXT)",
    "knowledge_categories": "CREATE TABLE knowledge_categories(id INTEGER PRIMARY KEY, name TEXT, parent_id INTEGER, locked INTEGER)",
    "ingest_jobs": "CREATE TABLE ingest_jobs(id INTEGER PRIMARY KEY, library_file_id INTEGER, status TEXT, stage TEXT, attempts INTEGER)",
    "documents": "CREATE TABLE documents(id INTEGER PRIMARY KEY, library_file_id INTEGER, title TEXT, full_text TEXT, parse_status TEXT, category_id INTEGER, ai_note_id INTEGER)",
    "document_chunks": "CREATE TABLE document_chunks(id INTEGER PRIMARY KEY, document_id INTEGER, ord INTEGER, text TEXT, page_start INTEGER, section TEXT)",
    "document_embeddings": "CREATE TABLE document_embeddings(id INTEGER PRIMARY KEY, document_id INTEGER, chunk_id INTEGER, model TEXT, dim INTEGER, vector BLOB)",
    "knowledge_points": "CREATE TABLE knowledge_points(id INTEGER PRIMARY KEY, document_id INTEGER, category_id INTEGER, title TEXT, content TEXT)",
    "document_relations": "CREATE TABLE document_relations(id INTEGER PRIMARY KEY, src_document_id INTEGER, dst_document_id INTEGER, score REAL)",
    "agent_runs": "CREATE TABLE agent_runs(id INTEGER PRIMARY KEY, user_id INTEGER, conversation_id INTEGER, question TEXT, answer TEXT, status TEXT, tool_calls INTEGER, total_tokens INTEGER, estimated_cost REAL)",
    "agent_tool_calls": "CREATE TABLE agent_tool_calls(id INTEGER PRIMARY KEY, run_id INTEGER, step INTEGER, tool_name TEXT, arguments TEXT, ok INTEGER)",
    "ai_budget_reservations": "CREATE TABLE ai_budget_reservations(id INTEGER PRIMARY KEY, rid TEXT, owner TEXT, user_id INTEGER, tokens INTEGER, cost REAL, created_at TEXT, expires_at TEXT)",
}

EXPECTED_COUNTS = {
    "users": 1,
    "articles": 1,
    "plans": 1,
    "note_sections": 1,
    "note_items": 1,
    "about_profiles": 1,
    "library_folders": 1,
    "library_files": 2,
    "knowledge_notes": 2,
    "ai_conversations": 1,
    "ai_messages": 2,
    "ai_usage_logs": 1,
    "app_settings": 2,
    "knowledge_categories": 2,
    "ingest_jobs": 1,
    "documents": 1,
    "document_chunks": 2,
    "document_embeddings": 1,
    "knowledge_points": 2,
    "document_relations": 2,
    "agent_runs": 1,
    "agent_tool_calls": 1,
    "ai_budget_reservations": 2,
}


class FullRestoreV180Test(unittest.TestCase):
    def test_backup_and_restore_roundtrip(self):
        root = Path(tempfile.mkdtemp(prefix="chl_v180_full_"))
        db = root / "prod" / "chenji_hub.db"
        db.parent.mkdir(parents=True)
        uploads = root / "prod" / "uploads"
        (uploads / "notes").mkdir(parents=True)
        (uploads / "library").mkdir(parents=True)
        (uploads / "notes" / "old.pdf").write_bytes(b"%PDF-1.4 old")
        (uploads / "library" / "keep.bin").write_bytes(b"keep-v180")
        (uploads / "library" / "trash.bin").write_bytes(b"trash-v180")

        conn = sqlite3.connect(db)
        try:
            for ddl in TABLES.values():
                conn.execute(ddl)
            cur = conn.cursor()
            cur.execute("INSERT INTO users VALUES(1,'admin',1)")
            cur.execute("INSERT INTO articles VALUES(1,'历史文章','published')")
            cur.execute("INSERT INTO plans VALUES(1,'2026-12-01','历史计划')")
            cur.execute("INSERT INTO note_sections VALUES(1,'PDF 资料')")
            cur.execute("INSERT INTO note_items VALUES(1,'旧笔记',?)", (str(uploads / "notes" / "old.pdf"),))
            cur.execute("INSERT INTO about_profiles VALUES(1,'沉积 Learning Hub','# 首页正文')")
            cur.execute("INSERT INTO library_folders VALUES(1,'计算机',0)")
            cur.execute(
                "INSERT INTO library_files VALUES(1,'keep.bin',?,0,0)",
                (str(uploads / "library" / "keep.bin"),),
            )
            cur.execute(
                "INSERT INTO library_files VALUES(2,'trash.bin',?,1,0)",
                (str(uploads / "library" / "trash.bin"),),
            )
            cur.execute("INSERT INTO knowledge_notes VALUES(1,'人工笔记',1,'manual')")
            cur.execute("INSERT INTO knowledge_notes VALUES(2,'AI 整理',1,'ai_ingest')")
            cur.execute("INSERT INTO ai_conversations VALUES(1,'对话')")
            cur.execute("INSERT INTO ai_messages VALUES(1,1,'user','问题')")
            cur.execute("INSERT INTO ai_messages VALUES(2,1,'assistant','回答')")
            cur.execute("INSERT INTO ai_usage_logs VALUES(1,321,0.0004)")
            cur.execute("INSERT INTO app_settings VALUES('auto_ingest_enabled','true')")
            cur.execute("INSERT INTO app_settings VALUES('auto_ingest_consent_at','2026-12-02 10:00:00')")
            cur.execute("INSERT INTO knowledge_categories VALUES(1,'计算机',NULL,0)")
            cur.execute("INSERT INTO knowledge_categories VALUES(2,'Python',1,1)")
            cur.execute("INSERT INTO ingest_jobs VALUES(1,1,'completed','done',1)")
            cur.execute(
                "INSERT INTO documents VALUES(1,1,'Python 笔记','类是模板','ok',2,2)"
            )
            cur.execute("INSERT INTO document_chunks VALUES(1,1,0,'类是对象的模板',1,'')")
            cur.execute("INSERT INTO document_chunks VALUES(2,1,1,'对象是类的实例',1,'')")
            cur.execute(
                "INSERT INTO document_embeddings VALUES(1,1,1,'test-model',2,X'0000803F00000040')"
            )
            cur.execute("INSERT INTO knowledge_points VALUES(1,1,2,'类','模板')")
            cur.execute("INSERT INTO knowledge_points VALUES(2,1,2,'对象','实例')")
            cur.execute("INSERT INTO document_relations VALUES(1,1,2,0.9)")
            cur.execute("INSERT INTO document_relations VALUES(2,2,1,0.9)")
            cur.execute(
                "INSERT INTO agent_runs VALUES(1,1,1,'什么是类','类是模板','completed',1,321,0.0004)"
            )
            cur.execute(
                "INSERT INTO agent_tool_calls VALUES(1,1,0,'search_knowledge','{}',1)"
            )
            # 跨进程预算预留（含一条已过期）也要能被备份/恢复
            cur.execute(
                "INSERT INTO ai_budget_reservations VALUES"
                "(1,'rid-active','agent:1',1,4000,0.001,'2026-12-03 10:00:00','2026-12-03 10:10:00')"
            )
            cur.execute(
                "INSERT INTO ai_budget_reservations VALUES"
                "(2,'rid-expired','ingest:1',1,2000,0.0005,'2026-12-03 09:00:00','2026-12-03 09:10:00')"
            )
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

        # manifest 必须记录了 v1.8.0 schema 与全部新表
        manifest = sorted(backup_dir.glob("chenji_backup_*.json"))[-1]
        import json

        data = json.loads(manifest.read_text("utf-8"))
        self.assertEqual(data["database"]["schema_version"], "v1.8.0")
        for t in bs.V180_TABLES:
            self.assertIn(t, data["database"]["required_tables"])

        restore_root = root / "restored"
        restore_db = restore_root / "chenji_hub.db"
        restore_uploads = restore_root / "uploads"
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
            for table, expected in EXPECTED_COUNTS.items():
                count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                self.assertEqual(count, expected, table)
            # 首页配置、历史公开权限、回收站、分类锁定、AI 笔记关联、用量记录
            self.assertEqual(
                conn.execute("SELECT site_title FROM about_profiles WHERE id=1").fetchone()[0],
                "沉积 Learning Hub",
            )
            self.assertEqual(
                conn.execute("SELECT status FROM articles WHERE id=1").fetchone()[0],
                "published",
            )
            self.assertEqual(
                conn.execute("SELECT is_deleted FROM library_files WHERE id=2").fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute("SELECT locked FROM knowledge_categories WHERE id=2").fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute("SELECT ai_note_id FROM documents WHERE id=1").fetchone()[0],
                2,
            )
            self.assertEqual(
                conn.execute("SELECT value FROM app_settings WHERE key='auto_ingest_enabled'").fetchone()[0],
                "true",
            )
            self.assertEqual(
                conn.execute("SELECT total_tokens FROM agent_runs WHERE id=1").fetchone()[0],
                321,
            )
            self.assertEqual(
                conn.execute("SELECT estimated_cost FROM ai_usage_logs WHERE id=1").fetchone()[0],
                0.0004,
            )
            # 分块来源定位（页码 / 章节）保留
            self.assertEqual(
                conn.execute("SELECT page_start FROM document_chunks WHERE id=2").fetchone()[0],
                1,
            )
        finally:
            conn.close()

        for rel, content in {
            "notes/old.pdf": b"%PDF-1.4 old",
            "library/keep.bin": b"keep-v180",
            "library/trash.bin": b"trash-v180",
        }.items():
            restored = restore_uploads / rel
            self.assertTrue(restored.is_file(), rel)
            self.assertEqual(restored.read_bytes(), content, rel)


if __name__ == "__main__":
    unittest.main()
