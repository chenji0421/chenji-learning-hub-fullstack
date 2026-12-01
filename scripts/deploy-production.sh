#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [ ! -f .env ]; then
  echo "Missing .env. Copy .env.server.example to .env and fill production secrets first." >&2
  exit 1
fi

docker compose --env-file .env -f docker-compose.server.yml config --quiet

# 重建容器前先备份生产数据库：新容器一启动就会跑 run_migrations()。
# 备份是非 0 退出 → set -e 在这里就中止，不会执行下面的 up -d --build。
#
# 部署通道（deploy.yml）已经在「替换 release 目录之前」对真实生产卷执行过
# L1 + L2 + 全量校验（CHENJI_PRE_DEPLOY_BACKUP_DONE=1），这里不再重复；
# 手动运行本脚本时仍然完整执行，且卷外备份是 fail closed，不允许跳过。
if [ "${CHENJI_PRE_DEPLOY_BACKUP_DONE:-0}" = "1" ]; then
  echo "=== 部署前备份已在切换版本前完成，跳过重复备份 ==="
else
  bash scripts/backup-production-db.sh
fi

docker compose --env-file .env -f docker-compose.server.yml up -d --build
docker compose --env-file .env -f docker-compose.server.yml ps

DR_OK=1

# v1.6.3：安装 / 刷新每日自动备份任务（数据库 + 上传文件 -> /opt/chenji-backups）。
# 安装失败不回滚本次发布（网站已正常起来），但会打印醒目告警并把本步骤判为失败，
# 「灾备系统全部上线」绝不能在没有定时任务的情况下被当成成功。
if ! bash scripts/install-backup-system.sh; then
  echo "" >&2
  echo "::error::自动备份定时任务安装失败。网站仍在运行，但灾备系统未完整上线。" >&2
  echo "  请按 docs/guides/数据库备份和恢复.md 手动执行一次：" >&2
  echo "  bash $ROOT_DIR/scripts/install-backup-system.sh" >&2
  DR_OK=0
fi

# 用与 cron 相同的执行用户、工作目录、最小环境，立即触发一次真实备份，
# 不需要等到北京时间 03:00。这能验证：PATH / HOME / Docker 权限 / 真实卷 / 锁 / 文案
# 在 cron 场景下确实可用。
if [ "$DR_OK" = "1" ]; then
  echo "=== 用 cron 等价环境主动触发一次备份 ==="
  DAILY_DIR="${CHENJI_BACKUP_DIR:-/opt/chenji-backups}/daily"
  MANIFEST_BEFORE="$(ls -1t "$DAILY_DIR"/chenji_backup_*.json 2>/dev/null | head -1 || true)"
  CRON_PATH="$(dirname "$(command -v docker)"):/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
  TRIGGER_ENV=(env -i HOME="$HOME" PATH="$CRON_PATH" SHELL=/bin/bash)
  # 生产默认 /opt/chenji-backups；若显式改了目录，cron 等价触发也要用同一个。
  if [ -n "${CHENJI_BACKUP_DIR:-}" ]; then
    TRIGGER_ENV+=("CHENJI_BACKUP_DIR=$CHENJI_BACKUP_DIR")
  fi
  if (cd "$HOME" && "${TRIGGER_ENV[@]}" \
      /bin/bash "$ROOT_DIR/scripts/backup-system.sh" scheduled --force); then
    MANIFEST_AFTER="$(ls -1t "$DAILY_DIR"/chenji_backup_*.json 2>/dev/null | head -1 || true)"
    if [ -z "$MANIFEST_AFTER" ] || [ "$MANIFEST_AFTER" = "$MANIFEST_BEFORE" ]; then
      echo "::error::主动备份没有生成新的 manifest（可能复用了旧备份）。灾备系统未完整上线。" >&2
      DR_OK=0
    else
      echo "✓ 主动备份生成了新的 manifest：$(basename "$MANIFEST_AFTER")"
    fi
  else
    echo "::error::cron 等价的主动备份失败。灾备系统未完整上线。" >&2
    DR_OK=0
  fi
fi

if [ "$DR_OK" = "1" ]; then
  echo "=== 校验本次主动备份 + 最近备份新鲜度 ==="
  if ! bash "$ROOT_DIR/scripts/backup-system.sh" verify-latest --subdir daily; then
    echo "::error::主动备份全量校验失败。灾备系统未完整上线。" >&2
    DR_OK=0
  fi
  if ! bash "$ROOT_DIR/scripts/backup-system.sh" --status --require-recent-hours 1; then
    echo "::error::备份状态检查异常（最近备份超过 1 小时或任务缺失）。" >&2
    DR_OK=0
  fi
fi

if [ "$DR_OK" != "1" ]; then
  echo "" >&2
  echo "::error::发布已完成，但灾备系统未通过验证。请按上面提示人工处理；网站本身不受影响。" >&2
  exit 1
fi

echo "=== 部署完成，灾备系统已验证 ==="
