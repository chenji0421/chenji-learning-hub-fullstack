#!/usr/bin/env bash
# ============================================================
# v1.6.3 安装 / 更新卷外自动备份任务
#
#   bash scripts/install-backup-system.sh             # 安装或刷新（幂等）
#   bash scripts/install-backup-system.sh --init-only # 只创建目录，不写 crontab（部署前用）
#   bash scripts/install-backup-system.sh --uninstall # 只移除定时任务，保留备份
#
# 做的事：
#   1. 创建 /opt/chenji-backups/{daily,pre-deploy,manual,logs}，权限 0700；
#   2. 在当前部署用户的 crontab 中写入一段带标记的托管任务；
#   3. 打印验证结果（cron 服务、Docker 权限、托管块数量）。
#
# ★ 时间策略：cron 每小时第 7 分钟触发一次，由 backup-system.sh 用 UTC 换算北京时间，
#   只在 03-05 点窗口内真正执行，并按北京时间自然日保证每天最多一份每日备份。
#   这样服务器时区变化、夏令时、release 路径替换都不会让任务漂移或失效。
#
# ★ 权限策略：只使用当前部署用户自己的权限。不会自动 sudo，也不会改动系统级
#   sudo 配置；/opt 不可写时明确报错并停止，由服务器管理员一次性授权目录。
#
#   管理员只需执行一次：
#     sudo mkdir -p /opt/chenji-backups && sudo chown -R <部署用户> /opt/chenji-backups
#
# 该脚本不删除备份、不改数据库、不改 .env、不碰 Docker 卷。
# ============================================================
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# 始终以脚本自身位置推导部署目录。部署通道会把生产 DEPLOY_PATH 作为环境变量
# 传给远端 shell；部署前预检从 staging 目录调用本脚本，若沿用该变量会指向
# 尚未更新的生产目录（新脚本还不存在）而误报“找不到备份脚本”。
DEPLOY_PATH="$ROOT_DIR"
BASE_DIR="${CHENJI_BACKUP_DIR:-/opt/chenji-backups}"
BACKUP_SCRIPT="$DEPLOY_PATH/scripts/backup-system.sh"

MARK_BEGIN="# >>> chenji-backup managed >>>"
MARK_END="# <<< chenji-backup managed <<<"

UNINSTALL=0
INIT_ONLY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --uninstall) UNINSTALL=1 ;;
    --init-only) INIT_ONLY=1 ;;
    --base-dir) BASE_DIR="${2:?--base-dir 需要参数}"; shift ;;
    -h|--help)
      sed -n '2,28p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *) echo "未知参数：$1" >&2; exit 2 ;;
  esac
  shift
done

if [ ! -f "$BACKUP_SCRIPT" ]; then
  echo "✗ 找不到备份脚本：$BACKUP_SCRIPT" >&2
  echo "  请确认部署路径正确（DEPLOY_PATH=$DEPLOY_PATH）" >&2
  exit 1
fi

remove_managed_block() {
  local source_file="$1"
  awk -v begin="$MARK_BEGIN" -v end="$MARK_END" '
    $0 == begin { skip = 1; next }
    $0 == end   { skip = 0; next }
    skip != 1   { print }
  ' "$source_file"
}

if [ "$UNINSTALL" = "1" ]; then
  if ! command -v crontab >/dev/null 2>&1; then
    echo "系统没有 crontab，无需卸载。" >&2
    exit 0
  fi
  tmp="$(mktemp)"
  current="$(mktemp)"
  crontab -l 2>/dev/null > "$current" || true
  remove_managed_block "$current" > "$tmp"
  crontab "$tmp"
  rm -f "$tmp" "$current"
  echo "✓ 已移除自动备份定时任务。备份文件仍保留在 $BASE_DIR（未删除）。"
  exit 0
fi

# ---- 1. 备份目录（只用自己的权限，不自动 sudo）----
umask 077
if ! mkdir -p "$BASE_DIR/daily" "$BASE_DIR/pre-deploy" "$BASE_DIR/manual" "$BASE_DIR/logs" 2>/dev/null; then
  echo "✗ 无法创建备份目录：$BASE_DIR" >&2
  echo "  当前用户没有权限，且本脚本不会自动提权 / 修改 sudo 配置。" >&2
  echo "  请服务器管理员执行一次（只需一次）：" >&2
  echo "    sudo mkdir -p $BASE_DIR && sudo chown -R $(id -un):$(id -gn) $BASE_DIR" >&2
  echo "  然后重新运行本脚本。" >&2
  exit 1
fi
chmod 700 "$BASE_DIR" "$BASE_DIR/daily" "$BASE_DIR/pre-deploy" "$BASE_DIR/manual" "$BASE_DIR/logs" 2>/dev/null || true
if [ ! -w "$BASE_DIR/daily" ]; then
  echo "✗ 备份目录仍不可写：$BASE_DIR/daily" >&2
  echo "  请管理员修正所有者：sudo chown -R $(id -un):$(id -gn) $BASE_DIR" >&2
  exit 1
fi
echo "✓ 备份目录就绪：$BASE_DIR（权限 0700）"

# init-only：部署前只准备目录，定时任务留给部署完成后的完整安装。
if [ "$INIT_ONLY" = "1" ]; then
  echo "✓ --init-only：已创建目录，未修改 crontab。"
  exit 0
fi

# ---- 2. 环境检查：cron 服务、Docker 权限 ----
if ! command -v crontab >/dev/null 2>&1; then
  echo "✗ 系统没有 crontab 命令，无法安装定时任务。" >&2
  echo "  可改用 systemd timer（参考 docs/guides/数据库备份和恢复.md），" >&2
  echo "  或手动每天执行：bash $BACKUP_SCRIPT scheduled --force" >&2
  exit 1
fi

CRON_RUNNING="unknown"
if command -v systemctl >/dev/null 2>&1; then
  if systemctl is-active --quiet cron 2>/dev/null || systemctl is-active --quiet crond 2>/dev/null; then
    CRON_RUNNING="yes"
  else
    CRON_RUNNING="no"
  fi
fi
if [ "$CRON_RUNNING" = "no" ]; then
  echo "✗ cron / crond 服务未运行，定时任务不会触发。" >&2
  echo "  请系统管理员启动 cron 服务（本脚本不修改系统服务配置）。" >&2
  exit 1
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "✗ 找不到 docker 命令，定时任务无法执行备份。" >&2
  exit 1
fi
if ! docker info >/dev/null 2>&1; then
  echo "✗ 当前部署用户无权访问 Docker（请确认用户在 docker 组内且已重新登录）。" >&2
  exit 1
fi
DOCKER_DIR="$(dirname "$(command -v docker)")"

# ---- 3. 写入当前用户的 crontab（幂等）----
tmp="$(mktemp)"
existing_tmp="$(mktemp)"
crontab -l 2>/dev/null > "$existing_tmp" || true
remove_managed_block "$existing_tmp" > "$tmp"
{
  echo "$MARK_BEGIN"
  echo "SHELL=/bin/bash"
  echo "PATH=$DOCKER_DIR:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
  echo "# 每小时第 7 分钟触发；脚本内部按 UTC 换算北京时间，仅 03-05 点执行且每天最多一次"
  echo "7 * * * * /bin/bash \"$BACKUP_SCRIPT\" scheduled >> \"$BASE_DIR/logs/backup.log\" 2>&1"
  echo "$MARK_END"
} >> "$tmp"
crontab "$tmp"
rm -f "$tmp" "$existing_tmp"

if ! crontab -l 2>/dev/null | grep -qF "$BACKUP_SCRIPT"; then
  echo "✗ 定时任务写入后验证失败，请检查 crontab -l。" >&2
  exit 1
fi
block_count="$(crontab -l 2>/dev/null | grep -cF -- "$MARK_BEGIN" || true)"
if [ "${block_count:-0}" != "1" ]; then
  echo "✗ crontab 中出现 $block_count 个托管块（预期 1 个），请检查。" >&2
  exit 1
fi

echo "✓ 自动备份任务已安装（cron 每小时检查，实际执行窗口：北京时间 03:00-05:59，每天最多一次）"
echo "  任务：$BACKUP_SCRIPT scheduled"
echo "  日志：$BASE_DIR/logs/backup.log（自动轮转，权限 0600）"
echo "  cron 服务：$CRON_RUNNING   Docker 权限：ok"
echo ""
echo "--- 当前备份状态 ---"
bash "$BACKUP_SCRIPT" --status || true
echo ""
echo "提示：部署前备份由 scripts/pre-deploy-backup.sh 自动执行（fail closed）；"
echo "      首次安装后可立即验证一次："
echo "      bash $BACKUP_SCRIPT scheduled --force"
