"""回归：定时任务幂等、--init-only、部署前备份失败时 fail closed。

这些用例通过假的 docker / crontab / systemctl 在 POSIX 上运行（CI 为 ubuntu）。
Windows 本地测试会跳过；备份核心逻辑由 test_backup_system.py / test_restore.py 覆盖。
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from tests.backup.support import ROOT

POSIX = os.name == "posix" and shutil.which("bash") is not None


def _write_exec(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


FAKE_DOCKER_OK = """#!/usr/bin/env bash
if [ "$1" = "info" ]; then exit 0; fi
if [ "$1" = "inspect" ]; then
  if [ "$2" = "-f" ]; then
    tmpl="$3"; shift 3
    case "$tmpl" in
      *Config.Image*) echo "fake-image" ;;
      *Mounts*) echo "volume|fake_data|/var/lib/docker/volumes/fake_data/_data" ;;
      *State.StartedAt*) echo "2026-12-01T00:00:00Z" ;;
      *) echo "" ;;
    esac
    exit 0
  fi
  exit 0
fi
if [ "$1" = "volume" ]; then exit 0; fi
exit 0
"""

FAKE_DOCKER_NO_CONTAINER = """#!/usr/bin/env bash
if [ "$1" = "info" ]; then exit 0; fi
if [ "$1" = "inspect" ]; then exit 1; fi
exit 0
"""

FAKE_CRONTAB = """#!/usr/bin/env bash
file="${FAKE_CRON_FILE:?}"
if [ "$1" = "-l" ]; then
  if [ -f "$file" ]; then cat "$file"; exit 0; fi
  exit 1
fi
cp "$1" "$file"
"""

FAKE_SYSTEMCTL = """#!/usr/bin/env bash
if [ "$1" = "is-active" ] && [ "$2" = "--quiet" ]; then exit 0; fi
exit 0
"""


@unittest.skipUnless(POSIX, "需要 POSIX bash（CI ubuntu 会执行）")
class ShellScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        _write_exec(self.bin / "docker", FAKE_DOCKER_OK)
        _write_exec(self.bin / "crontab", FAKE_CRONTAB)
        _write_exec(self.bin / "systemctl", FAKE_SYSTEMCTL)
        self.cron_file = self.root / "crontab.txt"
        self.env = {
            **os.environ,
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "FAKE_CRON_FILE": str(self.cron_file),
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", *args],
            capture_output=True, text=True, encoding="utf-8",
            env=env or self.env, cwd=str(ROOT),
        )

    def _daily_manifest(self, base: Path, mtime_epoch: int) -> Path:
        daily = base / "daily"
        daily.mkdir(parents=True, exist_ok=True)
        path = daily / "chenji_backup_20261201_030000.json"
        path.write_text("{}", encoding="utf-8")
        os.utime(path, (mtime_epoch, mtime_epoch))
        return path

    def _epoch(self, year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
        return int(datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp())

    def test_scheduled_dedupe_uses_beijing_natural_date(self):
        """晚间主动备份属于当天，不能吃掉次日 03:00 窗口。"""
        base = self.root / "backups"
        # 12-01 20:00 北京时间（UTC 12:00）的主动备份
        self._daily_manifest(base, self._epoch(2026, 12, 1, 12))
        # 次日（12-02）03:07 北京时间（UTC 12-01 19:07）
        now = self._epoch(2026, 12, 1, 19, 7)
        result = self._run(
            str(ROOT / "scripts" / "backup-system.sh"),
            "scheduled", "--base-dir", str(base), "--dry-run",
            env={**self.env, "CHENJI_NOW_EPOCH": str(now)},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("dry-run", result.stdout)
        self.assertNotIn("跳过", result.stdout)

    def test_scheduled_dedupe_skips_same_beijing_date(self):
        base = self.root / "backups"
        # 12-01 03:00 北京时间（UTC 11-30 19:00）已有一份
        self._daily_manifest(base, self._epoch(2026, 11, 30, 19))
        # 同日 05:07 北京时间（UTC 11-30 21:07）
        now = self._epoch(2026, 11, 30, 21, 7)
        result = self._run(
            str(ROOT / "scripts" / "backup-system.sh"),
            "scheduled", "--base-dir", str(base), "--dry-run",
            env={**self.env, "CHENJI_NOW_EPOCH": str(now)},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("跳过", result.stdout)

    def test_installer_is_idempotent_and_uninstall_removes_block(self):
        base = self.root / "backups"
        installer = str(ROOT / "scripts" / "install-backup-system.sh")
        for _ in range(2):
            result = self._run(installer, "--base-dir", str(base))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        content = self.cron_file.read_text(encoding="utf-8")
        self.assertEqual(content.count("# >>> chenji-backup managed >>>"), 1)
        self.assertIn("scheduled", content)

        result = self._run(installer, "--base-dir", str(base), "--uninstall")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        content = self.cron_file.read_text(encoding="utf-8")
        self.assertNotIn("# >>> chenji-backup managed >>>", content)

    def test_init_only_never_touches_crontab(self):
        base = self.root / "backups"
        # 部署通道会导出生产 DEPLOY_PATH；staging 预检必须忽略它，按脚本位置推导。
        env = {**self.env, "DEPLOY_PATH": str(self.root / "stale-production-path")}
        result = self._run(
            str(ROOT / "scripts" / "install-backup-system.sh"),
            "--base-dir", str(base), "--init-only",
            env=env,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((base / "daily").is_dir())
        self.assertFalse(self.cron_file.exists())

    def test_predeploy_backup_stops_when_container_missing(self):
        env = dict(self.env)
        _write_exec(self.bin / "docker", FAKE_DOCKER_NO_CONTAINER)
        result = self._run(
            str(ROOT / "scripts" / "pre-deploy-backup.sh"), str(ROOT),
            env={**env, "CHENJI_BACKUP_DIR": str(self.root / "backups")},
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("生产数据卷", result.stdout + result.stderr)

    def test_predeploy_step_runs_before_version_switch_in_deploy_workflow(self):
        workflow = (ROOT / ".github" / "workflows" / "deploy.yml").read_text(encoding="utf-8")
        pre_index = workflow.index('pre-deploy-backup.sh" "$staging_dir"')
        switch_index = workflow.index('mv "$DEPLOY_PATH" "$backup_dir"')
        self.assertLess(pre_index, switch_index)

    def test_backup_scripts_never_pass_allow_missing(self):
        for name in ("backup-production-db.sh", "pre-deploy-backup.sh",
                     "backup-system.sh", "deploy-production.sh"):
            for line in (ROOT / "scripts" / name).read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                # 注释与提示文案可以提到这个参数（说明为什么不用），实际执行的命令行绝不带上
                if stripped.startswith("#") or stripped.startswith("echo"):
                    continue
                self.assertNotIn("--allow-missing", stripped, f"{name}: {line}")


if __name__ == "__main__":
    unittest.main()
