#!/usr/bin/env bash
# ============================================================
# v1.6.3 卷外自动备份（在宿主机运行）
#
#   bash scripts/backup-system.sh scheduled       # 定时任务：北京时间 03-05 点窗口内执行，每天最多一次
#   bash scripts/backup-system.sh scheduled --force  # 立即执行一次（部署后主动验证用）
#   bash scripts/backup-system.sh pre-deploy      # 部署前用；失败应中止部署
#   bash scripts/backup-system.sh manual          # 手动备份，不自动清理
#   bash scripts/backup-system.sh --status        # 查看安装 / 最近备份 / 磁盘
#   bash scripts/backup-system.sh scheduled --dry-run  # 只做窗口/去重判断，不执行备份
#   bash scripts/backup-system.sh verify-latest --subdir pre-deploy
#                                                  # 校验某目录下最新一份备份
#
# 数据流：
#   宿主机 $BACKUP_BASE_DIR/<daily|pre-deploy|manual>/
#     -> 挂载进一次性后端容器 /backup-target
#     -> backup_system.py 用 SQLite 在线 Backup API 备份 /app/data/chenji_hub.db
#        并打包 /app/data/uploads（学习笔记 PDF），做数据库/PDF 一致性校验
#     -> 写 SHA256 + manifest，校验通过后才按保留策略清理旧备份
#
# ★ 真实生产卷：脚本不再依赖 compose 项目名（cron 在 $HOME、release 路径替换都会
#   让项目名变化，可能挂到一个全新的空卷）。它直接从运行中的
#   chenji_hub_backend 容器读出 /app/data 对应的【真实命名卷/绑定目录】，
#   以只读方式挂给一次性容器。卷名会打印出来，便于人工核对。
#
# 该目录必须位于 Docker 卷、Git 仓库与 release 目录之外：
#   /opt/chenji-backups 不受 `docker compose down -v`、volume 删除或
#   release 目录整体替换影响。默认权限 0700，备份文件 0600。
# ============================================================
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# cron 的工作目录是 $HOME，必须切到项目目录，保证相对路径稳定。
cd "$ROOT_DIR"
BASE_DIR="${CHENJI_BACKUP_DIR:-/opt/chenji-backups}"
BACKEND_CONTAINER="${CHENJI_BACKEND_CONTAINER:-chenji_hub_backend}"
DATA_MOUNT="${CHENJI_DATA_MOUNT:-/app/data}"
MODES="scheduled pre-deploy manual"
MODE=""
STATUS=0
VERIFY_LATEST=0
VERIFY_SUBDIR="daily"
FORCE="${CHENJI_BACKUP_FORCE:-0}"
DRY_RUN=0
REQUIRE_RECENT_HOURS=0
NO_PRUNE=0
MIN_FREE_MB="${CHENJI_BACKUP_MIN_FREE_MB:-512}"
LOCK_WAIT="${CHENJI_BACKUP_LOCK_WAIT:-600}"
LOCK_STALE_MINUTES="${CHENJI_BACKUP_LOCK_STALE_MINUTES:-180}"
CONSISTENCY_RETRIES="${CHENJI_BACKUP_CONSISTENCY_RETRIES:-3}"
CONSISTENCY_DELAY="${CHENJI_BACKUP_CONSISTENCY_DELAY:-2}"

usage() {
  sed -n '2,29p' "$0" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
  case "$1" in
    scheduled|pre-deploy|manual) MODE="$1" ;;
    --status|status) STATUS=1 ;;
    verify-latest) VERIFY_LATEST=1 ;;
    --subdir) VERIFY_SUBDIR="${2:?--subdir 需要参数}"; shift ;;
    --force) FORCE=1 ;;
    --dry-run) DRY_RUN=1 ;;
    --require-recent-hours) REQUIRE_RECENT_HOURS="${2:-0}"; shift ;;
    --base-dir) BASE_DIR="${2:?--base-dir 需要参数}"; shift ;;
    --no-prune) NO_PRUNE=1 ;;
    --min-free-mb) MIN_FREE_MB="${2:?--min-free-mb 需要参数}"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "未知参数：$1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

LOG_DIR="$BASE_DIR/logs"
LOG_FILE="$LOG_DIR/backup.log"
MARK_BEGIN="# >>> chenji-backup managed >>>"
MARK_END="# <<< chenji-backup managed <<<"

# 真实生产卷 / 镜像识别逻辑与 pre-deploy-backup.sh 共用。
# shellcheck source=backup-context.sh
source "$ROOT_DIR/scripts/backup-context.sh"

# 日志超过 5MB 时原地保留最后 1MB；用 cat 截断而不是 mv，
# 这样 cron 已经打开的文件描述符仍然指向同一个 inode。
rotate_log() {
  [ -f "$LOG_FILE" ] || return 0
  local size
  size="$(stat -c '%s' "$LOG_FILE" 2>/dev/null || echo 0)"
  if [ "$size" -gt 5242880 ]; then
    local tmp
    tmp="$(mktemp)"
    tail -c 1048576 "$LOG_FILE" > "$tmp" || true
    cat "$tmp" > "$LOG_FILE"
    rm -f "$tmp"
  fi
  chmod 600 "$LOG_FILE" 2>/dev/null || true
}

print_status() {
  local rc=0
  echo "=== 沉积 Learning Hub 备份状态 ==="
  echo "备份根目录：$BASE_DIR"
  if [ ! -d "$BASE_DIR" ]; then
    echo "✗ 备份目录不存在（自动备份尚未安装）"
    echo "  安装：bash $ROOT_DIR/scripts/install-backup-system.sh"
    return 1
  fi
  stat -c '  权限：%a  所有者：%U:%G' "$BASE_DIR" 2>/dev/null || true
  echo "  磁盘：$(df -Pk "$BASE_DIR" | awk 'NR==2 {printf "剩余 %.1f MB / 共 %.1f MB（%s）", $4/1024, $2/1024, $6}')"

  echo "--- 生产数据卷 ---"
  if command -v docker >/dev/null 2>&1 && docker inspect "$BACKEND_CONTAINER" >/dev/null 2>&1; then
    if collect_prod_context >/dev/null 2>&1; then
      echo "  容器：$BACKEND_CONTAINER（启动于 $CONTAINER_STARTED）"
      echo "  镜像：$BACKEND_IMAGE"
      echo "  数据卷：$VOLUME_DESC"
    else
      echo "  ✗ 无法确认生产数据卷（备份会 fail closed）"
      rc=1
    fi
  else
    echo "  ✗ 容器 $BACKEND_CONTAINER 不存在或 Docker 不可用（备份会 fail closed）"
    rc=1
  fi

  echo "--- 定时任务 ---"
  local cron_ok=1
  if command -v systemctl >/dev/null 2>&1; then
    if systemctl is-active --quiet cron 2>/dev/null || systemctl is-active --quiet crond 2>/dev/null; then
      echo "  cron 服务：active"
    else
      echo "  ✗ cron 服务未运行"
      cron_ok=0
      rc=1
    fi
  else
    echo "  （无法通过 systemctl 判断 cron 服务，请人工确认）"
  fi
  if command -v crontab >/dev/null 2>&1; then
    local lines
    lines="$(crontab -l 2>/dev/null | grep -cF -- "$BACKUP_SCRIPT_MARK" || true)"
    if [ "${lines:-0}" = "1" ]; then
      echo "  托管任务：1 条（幂等）"
      crontab -l 2>/dev/null | sed -n "/$(printf '%s' "$MARK_BEGIN" | sed 's/[][\\.^$*+?(){}|]/\\&/g')/,/$(printf '%s' "$MARK_END" | sed 's/[][\\.^$*+?(){}|]/\\&/g')/p" | grep -v '^#' | sed 's/^/  /'
    elif [ "${lines:-0}" = "0" ]; then
      echo "  ✗ 未发现已安装的备份任务（可运行 scripts/install-backup-system.sh）"
      rc=1
    else
      echo "  ✗ 发现 $lines 条托管任务（预期 1 条），请重新运行安装脚本"
      rc=1
    fi
  else
    echo "  ✗ 系统没有 crontab"
    rc=1
  fi

  local newest=""
  newest="$(ls -1t "$BASE_DIR"/*/chenji_backup_*.json 2>/dev/null | head -1 || true)"
  echo "--- 最近一次备份 ---"
  if [ -n "$newest" ] && [ -f "$newest" ]; then
    stat -c '  文件：%n' "$newest" 2>/dev/null || ls -l "$newest"
    stat -c '  时间：%y  权限：%a' "$newest" 2>/dev/null || true
    stat -c '  大小：%s 字节' "$newest" 2>/dev/null || true
    if command -v python3 >/dev/null 2>&1; then
      python3 - "$newest" <<'PY' 2>/dev/null || true
import json, sys
try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception as exc:
    print(f"  ✗ 清单无法解析：{exc}")
    raise SystemExit(0)
print(f"  类型：{data.get('kind')}  创建：{data.get('created_at')}")
db = data.get("database") or {}
print(f"  数据库：{db.get('file')}（{db.get('size', 0)} 字节，integrity={db.get('integrity_check')}）")
uploads = data.get("uploads")
if uploads:
    print(f"  上传文件：{uploads.get('file')}（{uploads.get('file_count')} 个文件）")
else:
    print("  上传文件：无（备份时上传目录不存在或无文件）")
cons = data.get("consistency") or {}
if cons:
    missing = cons.get("missing_referenced_pdfs") or []
    print(f"  一致性：引用 PDF {cons.get('referenced_pdf_count', 0)} 个，缺失 {len(missing)} 个，重试 {cons.get('attempts', 1)} 次")
PY
    fi
    if [ "$REQUIRE_RECENT_HOURS" -gt 0 ] 2>/dev/null; then
      if [ -n "$(find "$newest" -mmin +$((REQUIRE_RECENT_HOURS * 60)) -print -quit 2>/dev/null)" ]; then
        echo "✗ 最近一次备份已超过 ${REQUIRE_RECENT_HOURS} 小时"
        rc=1
      else
        echo "✓ 最近一次备份在 ${REQUIRE_RECENT_HOURS} 小时内"
      fi
    fi
  else
    echo "  还没有备份（安装后等到北京时间 03 点，或手动执行 scripts/backup-system.sh manual）"
    [ "$REQUIRE_RECENT_HOURS" -gt 0 ] && rc=1
  fi

  echo "--- 各类型备份数量 ---"
  local dir
  for dir in daily pre-deploy manual; do
    local count=0
    count="$(find "$BASE_DIR/$dir" -maxdepth 1 -name 'chenji_backup_*.json' 2>/dev/null | wc -l | tr -d ' ')"
    echo "  $dir: $count 份"
  done
  if [ "$cron_ok" = "0" ]; then
    echo "⚠ cron 未运行：自动备份不会按时触发，需系统管理员启动 cron/crond。"
  fi
  return "$rc"
}

BACKUP_SCRIPT_MARK="backup-system.sh\" scheduled"

if [ "$STATUS" = "1" ]; then
  print_status
  exit $?
fi

# ---- verify-latest：校验某目录最新一份备份（部署前 / 部署后主动验证）----
if [ "$VERIFY_LATEST" = "1" ]; then
  [ -d "$BASE_DIR/$VERIFY_SUBDIR" ] || die "备份目录不存在：$BASE_DIR/$VERIFY_SUBDIR"
  newest="$(ls -1t "$BASE_DIR/$VERIFY_SUBDIR"/chenji_backup_*.json 2>/dev/null | head -1 || true)"
  [ -n "$newest" ] || die "$BASE_DIR/$VERIFY_SUBDIR 下没有可校验的备份"
  collect_prod_context
  docker run --rm \
    -v "$ROOT_DIR/scripts:/deploy-scripts:ro" \
    -v "$BASE_DIR/$VERIFY_SUBDIR:/backup-target:ro" \
    --entrypoint python "$BACKEND_IMAGE" \
    /deploy-scripts/backup_system.py verify --target /backup-target --latest
  exit $?
fi

if [ -z "$MODE" ]; then
  echo "必须指定模式：$MODES、--status 或 verify-latest" >&2
  usage >&2
  exit 2
fi
# MODE 只能由上面对应的 case 分支设置；这里用 shell case 再确认一次，
# 不依赖外部 grep（cron 最小环境 / 管道异常时不至于误判成“未知模式”）。
case "$MODE" in
  scheduled|pre-deploy|manual) ;;
  *)
    echo "未知模式：$MODE" >&2
    exit 2
    ;;
esac

case "$MODE" in
  scheduled) SUBDIR="daily";      KIND="daily" ;;
  pre-deploy) SUBDIR="pre-deploy"; KIND="pre-deploy" ;;
  manual)     SUBDIR="manual";     KIND="manual" ;;
esac

[ -f "$ROOT_DIR/scripts/backup_system.py" ] || die "找不到 $ROOT_DIR/scripts/backup_system.py"

# ---- 定时模式：北京时间 03-05 点窗口内运行，每个北京时间自然日最多一次 ----
# 用 UTC 纪元秒换算北京时间，服务器改时区 / 夏令时都不会让任务漂移。
# 去重按「北京时间日期」而不是「20 小时内」：部署后在晚间触发的主动备份
# 属于当天，不会把第二天凌晨 03:00 的窗口吃掉。
if [ "$MODE" = "scheduled" ] && [ "$FORCE" != "1" ]; then
  now_epoch="${CHENJI_NOW_EPOCH:-$(date +%s)}"
  [[ "$now_epoch" =~ ^[0-9]+$ ]] || { echo "CHENJI_NOW_EPOCH 必须是纪元秒：$now_epoch" >&2; exit 2; }
  utc_hour="$(date -u -d "@$now_epoch" +%H)"
  bj_hour=$(( (10#$utc_hour + 8) % 24 ))
  if [ "$bj_hour" -lt 3 ] || [ "$bj_hour" -gt 5 ]; then
    echo "跳过：当前北京时间 ${bj_hour} 点，不在 03-05 点自动备份窗口。"
    exit 0
  fi
  bj_today="$(date -u -d "@$(( now_epoch + 28800 ))" +%Y-%m-%d)"
  if [ -d "$BASE_DIR/daily" ]; then
    newest="$(ls -1t "$BASE_DIR/daily"/chenji_backup_*.json 2>/dev/null | head -1 || true)"
    if [ -n "$newest" ] && [ -f "$newest" ]; then
      newest_mtime="$(stat -c %Y "$newest" 2>/dev/null || echo 0)"
      bj_newest="$(date -u -d "@$(( newest_mtime + 28800 ))" +%Y-%m-%d)"
      if [ "$bj_newest" = "$bj_today" ]; then
        echo "跳过：北京时间 ${bj_today} 已有每日备份（$(basename "$newest")）。"
        exit 0
      fi
    fi
  fi
fi

# ---- 只做判断、不备份（用于回归测试与人工核对窗口/去重）----
if [ "$DRY_RUN" = "1" ]; then
  echo "dry-run：通过窗口与去重检查，将执行 $MODE 备份。"
  exit 0
fi

TARGET_HOST="$BASE_DIR/$SUBDIR"
mkdir -p "$TARGET_HOST" "$LOG_DIR"
chmod 700 "$BASE_DIR" "$BASE_DIR"/daily "$BASE_DIR"/pre-deploy "$BASE_DIR"/manual "$LOG_DIR" 2>/dev/null || true
if [ ! -w "$TARGET_HOST" ]; then
  die "没有写入权限：$TARGET_HOST（请管理员执行：sudo mkdir -p $BASE_DIR && sudo chown -R $(id -un):$(id -gn) $BASE_DIR）"
fi

rotate_log
touch "$LOG_FILE" 2>/dev/null || true
chmod 600 "$LOG_FILE" 2>/dev/null || true

# 宿主级 flock：定时任务与部署前备份不会同时写同一目录；
# 容器内的 backup_system.py 还有一层原子锁。flock 随进程退出自动释放，
# 不会因为异常退出留下需要人工清理的锁。
if command -v flock >/dev/null 2>&1; then
  exec 9>"$BASE_DIR/.backup.lock"
  chmod 600 "$BASE_DIR/.backup.lock" 2>/dev/null || true
  if ! flock -w "$LOCK_WAIT" 9; then
    if [ "$MODE" = "pre-deploy" ]; then
      die "等待备份锁超时，部署前备份未能执行 —— 中止部署。"
    fi
    echo "⚠ 另一个备份任务仍在运行，本次跳过（下一个周期会再执行）。"
    exit 0
  fi
fi

collect_prod_context

echo "=== 卷外备份开始（$MODE）$(date '+%Y-%m-%d %H:%M:%S %z') ==="
echo "  目标目录：$TARGET_HOST"
echo "  生产镜像：$BACKEND_IMAGE（容器启动于 $CONTAINER_STARTED）"
echo "  生产数据卷：$VOLUME_DESC"

EXTRA_ARGS=()
if [ "$NO_PRUNE" = "1" ]; then
  EXTRA_ARGS+=(--no-prune)
fi

DOCKER_RUN=(
  docker run --rm
  -v "$ROOT_DIR/scripts:/deploy-scripts:ro"
  -v "$TARGET_HOST:/backup-target"
  -v "$VOLUME_SPEC:$DATA_MOUNT:ro"
  --entrypoint python
)
if [ -n "$DB_URL" ]; then
  DOCKER_RUN+=(-e "DATABASE_URL=$DB_URL")
fi
if [ -n "$DATA_DIR_ENV" ]; then
  DOCKER_RUN+=(-e "DATA_DIR=$DATA_DIR_ENV")
fi
DOCKER_RUN+=("$BACKEND_IMAGE" /deploy-scripts/backup_system.py backup
  --target /backup-target
  --kind "$KIND"
  --min-free-mb "$MIN_FREE_MB"
  --lock-stale-minutes "$LOCK_STALE_MINUTES"
  --consistency-retries "$CONSISTENCY_RETRIES"
  --consistency-delay "$CONSISTENCY_DELAY"
  "${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}")

set +e
"${DOCKER_RUN[@]}"
rc=$?
set -e

if [ "$rc" -ne 0 ]; then
  echo "✗ 卷外备份失败（退出码 $rc）" >&2
  echo "  数据库与上传文件的时间点未被本次备份覆盖。请查看上面的错误信息。" >&2
  exit "$rc"
fi

newest="$(ls -1t "$TARGET_HOST"/chenji_backup_*.json 2>/dev/null | head -1 || true)"
echo "=== 卷外备份完成（$MODE）$(date '+%Y-%m-%d %H:%M:%S %z') ==="
[ -n "$newest" ] && echo "  清单：$newest"
exit 0
