"""离线回归：同一 manifest 配对恢复、版本不一致拒绝、恢复中途失败回退。"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.backup.support import (
    ROOT,
    backup_args,
    craft_set,
    make_db,
    make_tar,
    make_uploads,
    sha256_file,
)
import backup_system as bs
import restore_bundle
import restore_db
import restore_uploads


class RestoreBundleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.uploads = make_uploads(self.root, ("notes/a.pdf",))
        self.db = make_db(
            self.root / "data" / "chenji_hub.db",
            uploads_root=self.uploads,
            note_relpaths=("notes/a.pdf",),
        )
        self.backup_dir = self.root / "backups" / "daily"
        self.assertEqual(bs.cmd_backup(backup_args(self.backup_dir, self.db, self.uploads)), 0)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_bundle(self, *extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "restore_bundle.py"),
             "--backup-dir", str(self.backup_dir), "--manifest", "latest", *extra],
            capture_output=True, text=True, encoding="utf-8", cwd=str(ROOT),
        )

    def test_verify_only_passes_for_matched_bundle(self):
        result = self._run_bundle("--verify-only")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("未写入任何文件", result.stdout)

    def test_bundle_restores_matched_database_and_pdfs(self):
        drill = self.root / "drill"
        result = self._run_bundle(
            "--db", str(drill / "restored.db"),
            "--uploads-dir", str(drill / "uploads"),
            "--yes",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        restored_db = drill / "restored.db"
        self.assertTrue(restored_db.exists())
        conn = sqlite3.connect(restored_db)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0], 1)
            admins = conn.execute("SELECT COUNT(*) FROM users WHERE is_admin=1").fetchone()[0]
            self.assertEqual(admins, 1)
            paths = conn.execute("SELECT file_path FROM note_items").fetchall()
            self.assertEqual(len(paths), 1)
        finally:
            conn.close()
        restored_pdf = drill / "uploads" / "notes" / "a.pdf"
        self.assertTrue(restored_pdf.exists())
        self.assertEqual(restored_pdf.read_bytes(), (self.uploads / "notes" / "a.pdf").read_bytes())

    def test_bundle_rolls_back_database_and_uploads_when_post_restore_check_fails(self):
        """模拟：数据库已被替换、恢复后一致性校验失败 → 数据库与上传目录都要回退。"""
        drill = self.root / "rollback"
        db_target = drill / "chenji_hub.db"
        uploads_target = drill / "uploads"
        uploads_target.mkdir(parents=True)
        (uploads_target / "old.pdf").write_bytes(b"%PDF-1.4\noriginal")
        make_db(db_target, uploads_root=uploads_target, note_relpaths=())
        conn = sqlite3.connect(db_target)
        try:
            conn.execute("INSERT INTO users(username) VALUES('original')")
            conn.commit()
        finally:
            conn.close()

        def fake_restore(src, target, assume_yes=False, isolated=False, info=None):
            pre = restore_db.backup_target_side(target)
            if info is not None:
                info["pre_restore"] = pre
                info["replaced"] = False
            target.write_bytes(Path(src).read_bytes())
            if info is not None:
                info["replaced"] = True
            return {"target": target, "pre_restore": pre, "counts": {}}

        with mock.patch.object(restore_bundle, "restore_database", side_effect=fake_restore), \
             mock.patch.object(restore_bundle, "check_db_archive_consistency",
                               return_value=(1, ["notes/missing.pdf"])):
            with self.assertRaises(RuntimeError):
                restore_bundle.main([
                    "--backup-dir", str(self.backup_dir), "--manifest", "latest",
                    "--db", str(db_target), "--uploads-dir", str(uploads_target),
                    "--yes",
                ])

        # 数据库已回退为恢复前的 2 个用户，而不是备份里的 1 个
        conn = sqlite3.connect(db_target)
        try:
            users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(users, 2)
        # 上传目录也已回退：原 PDF 回来，备份里的 PDF 不存在
        self.assertTrue((uploads_target / "old.pdf").exists())
        self.assertFalse((uploads_target / "notes" / "a.pdf").exists())
        self.assertTrue(list(db_target.parent.glob("*.pre_restore_*")))

    def test_bundle_rejects_tampered_archive(self):
        archive = next(self.backup_dir.glob("chenji_uploads_*.tar.gz"))
        archive.write_bytes(archive.read_bytes() + b"tamper")
        result = self._run_bundle("--verify-only")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("拒绝恢复", result.stdout + result.stderr)

    def test_bundle_rejects_database_pdf_mismatch(self):
        """清单结构完整、但数据库引用了一个归档里没有的 PDF → 拒绝恢复。"""
        target = self.root / "crafted"
        bad_db = make_db(
            self.root / "crafted-src" / "chenji_hub.db",
            uploads_root=self.uploads,
            note_relpaths=("notes/missing.pdf",),
        )
        empty_tar = make_tar(self.root / "crafted-src" / "empty.tar.gz", {})
        craft_set(target, "20261201_030000", bad_db, empty_tar, references=1)
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "restore_bundle.py"),
             "--backup-dir", str(target), "--verify-only"],
            capture_output=True, text=True, encoding="utf-8", cwd=str(ROOT),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("版本不一致", result.stdout + result.stderr)

    def test_bundle_rejects_target_inside_backup_dir(self):
        result = self._run_bundle(
            "--db", str(self.backup_dir / "evil.db"),
            "--uploads-dir", str(self.root / "drill-uploads"),
            "--yes",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("备份目录内部", result.stdout + result.stderr)

    def test_database_restore_midfailure_keeps_target_and_pre_restore(self):
        target = self.root / "prod" / "chenji_hub.db"
        target.parent.mkdir(parents=True)
        target.write_bytes(self.db.read_bytes())
        before = target.read_bytes()
        backup = next(self.backup_dir.glob("chenji_hub_*.db"))

        real_backup = restore_db.sqlite_online_backup

        def fail_on_staging(src, dest):
            if str(dest).endswith(".restoring"):
                raise OSError("模拟恢复中途磁盘错误")
            return real_backup(src, dest)

        with mock.patch.object(restore_db, "sqlite_online_backup", side_effect=fail_on_staging):
            with self.assertRaises(OSError):
                restore_db.restore_database(backup, target, assume_yes=True)
        self.assertEqual(target.read_bytes(), before)
        self.assertTrue(list(target.parent.glob("*.pre_restore_*")))
        self.assertFalse((target.parent / (target.name + ".restoring")).exists())

    def test_uploads_restore_midfailure_rolls_back_original(self):
        target = self.root / "prod-uploads"
        target.mkdir()
        (target / "keep.txt").write_text("original", encoding="utf-8")
        archive = next(self.backup_dir.glob("chenji_uploads_*.tar.gz"))

        real_replace = os.replace

        def fail_replacing_staging(src, dst):
            if ".restoring-" in str(src):
                raise OSError("模拟解压后替换失败")
            return real_replace(src, dst)

        with mock.patch.object(restore_uploads.os, "replace", side_effect=fail_replacing_staging):
            with self.assertRaises(OSError):
                restore_uploads.restore_archive(archive, target, assume_yes=True)
        self.assertTrue(target.is_dir())
        self.assertEqual((target / "keep.txt").read_text(encoding="utf-8"), "original")

    def test_archive_path_traversal_is_rejected(self):
        evil = make_tar(self.root / "evil.tar.gz", {"../escape.txt": b"x"})
        with self.assertRaises(ValueError):
            restore_uploads.safe_members(evil)


if __name__ == "__main__":
    unittest.main()
