"""离线回归：备份一致性、fail closed、锁、保留策略、清单关联。"""
from __future__ import annotations

import os
import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.backup.support import (
    ROOT,
    backup_args,
    make_db,
    make_tar,
    make_uploads,
    manifests,
    sha256_file,
)
import backup_system as bs


class BackupSystemTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_fixture(self, note=True):
        uploads = make_uploads(self.root, ("notes/a.pdf",))
        db = make_db(
            self.root / "data" / "chenji_hub.db",
            uploads_root=uploads,
            note_relpaths=("notes/a.pdf",) if note else (),
        )
        return db, uploads

    def test_docker_run_never_uses_compose_only_flags(self):
        """`-T` 只属于 docker compose run；docker run 带上会被真实 Docker 拒绝。"""
        import re

        for name in ("backup-system.sh", "pre-deploy-backup.sh", "deploy-production.sh"):
            text = (ROOT / "scripts" / name).read_text(encoding="utf-8")
            joined = text.replace("\\\n", " ")
            for line in joined.splitlines():
                if "docker run" in line:
                    self.assertIsNone(
                        re.search(r"\s-T(\s|$)", line),
                        f"{name} 的 docker run 误用了 -T：{line.strip()}",
                    )

    def test_backup_creates_verified_bundle_with_linked_manifest(self):
        db, uploads = self._make_fixture()
        target = self.root / "backups" / "daily"
        self.assertEqual(bs.cmd_backup(backup_args(target, db, uploads)), 0)
        files = manifests(target)
        self.assertEqual(len(files), 1)

        sets = bs.load_sets(target)
        self.assertEqual(sets[0].full_problems(), [])
        data = sets[0].data
        self.assertEqual(data["consistency"]["referenced_pdf_count"], 1)
        self.assertEqual(data["consistency"]["missing_referenced_pdfs"], [])
        self.assertEqual(data["uploads"]["sha256"], data["consistency"]["uploads_sha256"])
        self.assertEqual(data["database"]["sha256"], data["consistency"]["db_sha256"])

        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)
            for name in ("chenji_hub_20261201_030000.db",
                         "chenji_hub_20261201_030000.db.sha256",
                         "chenji_uploads_20261201_030000.tar.gz",
                         "chenji_backup_20261201_030000.json"):
                self.assertEqual(
                    stat.S_IMODE((target / name).stat().st_mode), 0o600, name
                )

    def test_missing_database_fails_closed(self):
        uploads = make_uploads(self.root)
        target = self.root / "backups"
        with self.assertRaises(bs.BackupError):
            bs.cmd_backup(backup_args(target, self.root / "nope.db", uploads))
        self.assertEqual(manifests(target), [])

    def test_zero_byte_database_fails_closed(self):
        empty = self.root / "empty.db"
        empty.write_bytes(b"")
        target = self.root / "backups"
        with self.assertRaises(bs.BackupError):
            bs.cmd_backup(backup_args(target, empty, None))
        self.assertEqual(manifests(target), [])

    def test_verify_wal_backup_uses_readonly_immutable_open(self):
        """v1.8.0 起生产库为 WAL；备份校验必须以只读 + immutable 打开。"""
        db, uploads = self._make_fixture()
        conn = sqlite3.connect(db)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.commit()
        finally:
            conn.close()
        target = self.root / "backups" / "daily"
        self.assertEqual(bs.cmd_backup(backup_args(target, db, uploads)), 0)

        db_files = list(target.glob("chenji_hub_*.db"))
        self.assertEqual(len(db_files), 1)
        check = sqlite3.connect(db_files[0])
        try:
            self.assertEqual(
                check.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal"
            )
        finally:
            check.close()

        class VerifyArgs:
            pass

        args = VerifyArgs()
        args.target = str(target)
        args.latest = True
        args.name = None
        self.assertEqual(bs.cmd_verify(args), 0)

    @unittest.skipUnless(os.name == "posix", "只读目录权限语义仅 POSIX")
    def test_verify_wal_backup_in_readonly_mount(self):
        """verify-latest 在 :ro 挂载下读取 WAL 备份，不能报 unable to open database。"""
        db, uploads = self._make_fixture()
        conn = sqlite3.connect(db)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.commit()
        finally:
            conn.close()
        target = self.root / "backups" / "daily"
        self.assertEqual(bs.cmd_backup(backup_args(target, db, uploads)), 0)

        modes = {p: stat.S_IMODE(p.stat().st_mode) for p in target.iterdir()}
        for p in target.iterdir():
            os.chmod(p, 0o400)
        os.chmod(target, 0o500)
        try:
            class VerifyArgs:
                pass

            args = VerifyArgs()
            args.target = str(target)
            args.latest = True
            args.name = None
            self.assertEqual(bs.cmd_verify(args), 0)
        finally:
            os.chmod(target, 0o700)
            for p, mode in modes.items():
                os.chmod(p, mode)

    def test_missing_required_tables_fails_closed(self):
        db = make_db(self.root / "data" / "chenji_hub.db", with_required_tables=False)
        target = self.root / "backups"
        with self.assertRaises(bs.BackupError) as ctx:
            bs.cmd_backup(backup_args(target, db, None))
        self.assertIn("必备业务表", str(ctx.exception))
        self.assertEqual(manifests(target), [])

    def test_missing_referenced_pdf_fails_closed(self):
        uploads = make_uploads(self.root)  # uploads 目录存在，但里面没有 PDF
        db = make_db(
            self.root / "data" / "chenji_hub.db",
            uploads_root=uploads,
            note_relpaths=("notes/missing.pdf",),
        )
        target = self.root / "backups"
        with self.assertRaises(bs.BackupError) as ctx:
            bs.cmd_backup(backup_args(target, db, uploads, consistency_retries=1))
        self.assertIn("不一致", str(ctx.exception))
        self.assertEqual(manifests(target), [])

    def test_transient_upload_change_is_retried_then_succeeds(self):
        db, uploads = self._make_fixture()
        target = self.root / "backups"
        original = bs._build_uploads_archive
        calls = {"count": 0}

        def flaky(uploads_path, dest, expected=None):
            result = original(uploads_path, dest, expected)
            if calls["count"] == 0:
                calls["count"] += 1
                (uploads / "notes" / "late.pdf").write_bytes(b"%PDF-1.4 late")
            return result

        with mock.patch.object(bs, "_build_uploads_archive", side_effect=flaky):
            self.assertEqual(
                bs.cmd_backup(backup_args(target, db, uploads, consistency_retries=2)),
                0,
            )
        data = bs.load_sets(target)[0].data
        self.assertEqual(data["consistency"]["attempts"], 2)

    def test_persistent_upload_change_fails_without_manifest(self):
        db, uploads = self._make_fixture()
        target = self.root / "backups"
        original = bs._build_uploads_archive
        counter = {"n": 0}

        def always_changing(uploads_path, dest, expected=None):
            result = original(uploads_path, dest, expected)
            counter["n"] += 1
            (uploads / "notes" / f"race{counter['n']}.pdf").write_bytes(b"%PDF-1.4")
            return result

        with mock.patch.object(bs, "_build_uploads_archive", side_effect=always_changing):
            with self.assertRaises(bs.BackupError):
                bs.cmd_backup(
                    backup_args(target, db, uploads, consistency_retries=2)
                )
        self.assertEqual(manifests(target), [])

    def test_lock_prevents_concurrent_backup(self):
        db, uploads = self._make_fixture()
        target = self.root / "backups"
        target.mkdir(parents=True)
        with bs.BackupLock(target / ".backup.lock", stale_minutes=60):
            with self.assertRaises(bs.LockError):
                bs.cmd_backup(backup_args(target, db, uploads))

    def test_tampered_archive_is_detected(self):
        db, uploads = self._make_fixture()
        target = self.root / "backups"
        bs.cmd_backup(backup_args(target, db, uploads))
        archive = next(target.glob("chenji_uploads_*.tar.gz"))
        archive.write_bytes(archive.read_bytes() + b"tamper")
        problems = bs.load_sets(target)[0].full_problems()
        self.assertTrue(any("大小不符" in p or "SHA256" in p for p in problems), problems)

    def test_prune_keeps_newest_and_corrupted_but_removes_expired(self):
        db, uploads = self._make_fixture()
        target = self.root / "backups" / "daily"
        for now in ("2026-01-01T03:00:00Z", "2026-01-02T03:00:00Z",
                    "2026-01-03T03:00:00Z"):
            bs.cmd_backup(backup_args(target, db, uploads, now=now, no_prune=True))
        names = sorted(p.name for p in manifests(target))
        self.assertEqual(len(names), 3)

        oldest = target / names[0]
        oldest_db = sorted(target.glob("chenji_hub_20260101*.db"))[0]
        oldest_db.write_bytes(oldest_db.read_bytes() + b"corrupt")

        args = backup_args(target, db, uploads, now="2026-03-01T03:00:00Z",
                           no_prune=False, keep_daily=1, keep_weekly=0,
                           keep_monthly=0, keep_pre_deploy=0)
        bs._prune(target, bs._now_utc(args.now), args)
        remaining = sorted(p.name for p in manifests(target))
        self.assertIn(oldest.name, remaining)          # 损坏备份保留待排查
        self.assertIn(names[-1], remaining)            # 最新一份永远保留
        self.assertNotIn(names[1], remaining)          # 中间过期备份被清理

    def test_consistency_check_flags_missing_pdf_in_archive(self):
        uploads = make_uploads(self.root, ())
        db = make_db(
            self.root / "data" / "chenji_hub.db",
            uploads_root=uploads,
            note_relpaths=("notes/missing.pdf",),
        )
        empty_tar = make_tar(self.root / "empty.tar.gz", {})
        references, missing = bs.check_db_archive_consistency(db, empty_tar)
        self.assertEqual(len(references), 1)
        self.assertEqual(len(missing), 1)


if __name__ == "__main__":
    unittest.main()
