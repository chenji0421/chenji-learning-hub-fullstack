#!/usr/bin/env bash
# ============================================================
# v1.6.3 部署前备份（在 release 目录替换 / 容器重建之前执行，fail closed）
#
#   bash scripts/pre-deploy-backup.sh [release_dir]
#
# 顺序（任何一步失败都立即中止部署，不切换版本、不重建容器、不跑 migration）：
#   1. 核对运行中的旧版本容器与它使用的真实生产数据卷；
#   2. 安全初始化 /opt/chenji-backups（只建目录，不写 crontab、不 sudo）；
#   3. 在真实数据卷上执行原有 L1 卷内数据库备份（/app/data/backups）；
#   4. 用新工具做首次 / 本次 L2 卷外备份（数据库 + 上传 PDF + SHA256 + manifest）；
#   5. 全量校验 L2 备份（SHA256 + SQLite integrity_check + tar 头 + 清单关联）；
#   6. 全部通过才返回 0，部署流程继续替换版本。
#
# 不使用 --allow-missing；不写入 /opt 以外的系统配置；不自动提权。
# ============================================================
set -euo pipefail

RELEASE_DIR="${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
RELEASE_DIR="$(cd "$RELEASE_DIR" && pwd)"
BASE_DIR="${CHENJI_BACKUP_DIR:-/opt/chenji-backups}"
BACKEND_CONTAINER="${CHENJI_BACKEND_CONTAINER:-chenji_hub_backend}"
DATA_MOUNT="${CHENJI_DATA_MOUNT:-/app/data}"

# shellcheck source=backup-context.sh
source "$RELEASE_DIR/scripts/backup-context.sh"

echo "=== 部署前备份（真实生产卷，fail closed）==="
collect_prod_context || die "无法确认生产容器 / 数据卷 —— 中止部署，生产保持不变"

echo "  运行中镜像：$BACKEND_IMAGE（容器启动于 $CONTAINER_STARTED）"
echo "  真实数据卷：$VOLUME_DESC（来源：docker inspect .Mounts）"

# 0) 只读环境预检：部署用户、目录状态、cron、磁盘。不 sudo、不改系统配置。
echo "--- 部署环境预检 ---"
echo "  部署用户：$(id -un)；附加组：$(id -Gn)"
if [ -d "$BASE_DIR" ]; then
  echo "  备份目录：$(ls -ld "$BASE_DIR" | awk '{print $1" "$3":"$4" "$9}')"
else
  echo "  备份目录：$BASE_DIR 尚不存在（将用当前用户权限初始化）"
fi
if [ -d "$(dirname "$BASE_DIR")" ]; then
  echo "  上级目录：$(ls -ld "$(dirname "$BASE_DIR")" | awk '{print $1" "$3":"$4" "$9}')"
fi
if command -v systemctl >/dev/null 2>&1; then
  if systemctl is-active --quiet cron 2>/dev/null || systemctl is-active --quiet crond 2>/dev/null; then
    echo "  cron 服务：running"
  else
    echo "  cron 服务：未运行（部署后安装定时任务会失败，灾备不会标记为上线成功）"
  fi
fi
if command -v df >/dev/null 2>&1 && [ -d "$(dirname "$BASE_DIR")" ]; then
  echo "  磁盘：$(df -Pk "$(dirname "$BASE_DIR")" 2>/dev/null | awk 'NR==2 {print $4" KB 剩余（"$5" 已用）"}')"
fi
[ -n "$DB_PATH_IN_CONTAINER" ] || die "运行中容器的 DATABASE_URL 不是 SQLite 路径，无法安全备份 —— 中止部署"
echo "  数据库路径：$DB_PATH_IN_CONTAINER"

# 交叉核对：运行容器与一次性容器看到的是同一个数据库文件（同一体积）。
live_size="$(docker exec "$BACKEND_CONTAINER" python -c \
  'import os, sys; print(os.stat(sys.argv[1]).st_size)' \
  "$DB_PATH_IN_CONTAINER" 2>/dev/null)" \
  || die "无法读取运行中容器的数据库文件大小 —— 中止部署"
oneoff_size="$(docker run --rm \
  -v "$VOLUME_SPEC:$DATA_MOUNT:ro" \
  --entrypoint python "$BACKEND_IMAGE" -c \
  'import os, sys; print(os.stat(sys.argv[1]).st_size)' \
  "$DB_PATH_IN_CONTAINER")" \
  || die "一次性容器无法读取数据库文件 —— 可能不是同一个卷，中止部署"
if [ "$live_size" != "$oneoff_size" ]; then
  echo "✗ 运行容器数据库 ${live_size} 字节，一次性容器 ${oneoff_size} 字节 —— 不是同一个卷，中止部署。" >&2
  exit 1
fi
echo "  ✓ 卷核对：运行容器与一次性容器读取到同一个数据库（${oneoff_size} 字节）"

# 1) 初始化卷外目录（只建目录；失败 = 不可写 / 权限不足 → 中止）
bash "$RELEASE_DIR/scripts/install-backup-system.sh" --init-only --base-dir "$BASE_DIR" \
  || die "无法初始化 $BASE_DIR —— 中止部署（不放行无卷外备份的版本切换）"

# 2) L1：原有卷内备份（仍然 fail closed，不使用 --allow-missing）
echo "--- L1 卷内数据库备份 ---"
L1_ARGS=(--out "$DATA_MOUNT/backups")
docker run --rm \
  -v "$RELEASE_DIR/scripts:/deploy-scripts:ro" \
  -v "$VOLUME_SPEC:$DATA_MOUNT" \
  ${DB_URL:+-e "DATABASE_URL=$DB_URL"} \
  ${DATA_DIR_ENV:+-e "DATA_DIR=$DATA_DIR_ENV"} \
  --entrypoint python "$BACKEND_IMAGE" \
  /deploy-scripts/backup_db.py "${L1_ARGS[@]}" \
  || die "L1 卷内数据库备份失败 —— 中止部署"

# 3) L2：本发布版本的首次 / 本次卷外备份（数据库 + PDF，一致性校验）
echo "--- L2 卷外备份（pre-deploy）---"
CHENJI_BACKUP_DIR="$BASE_DIR" CHENJI_BACKEND_CONTAINER="$BACKEND_CONTAINER" \
  CHENJI_DATA_MOUNT="$DATA_MOUNT" \
  bash "$RELEASE_DIR/scripts/backup-system.sh" pre-deploy --base-dir "$BASE_DIR" \
  || die "L2 卷外备份失败 —— 中止部署"

# 4) 全量校验最新一份（SHA256 + integrity_check + tar 头 + 数据库/PDF 引用关联）
echo "--- 校验最新 L2 备份 ---"
CHENJI_BACKUP_DIR="$BASE_DIR" CHENJI_BACKEND_CONTAINER="$BACKEND_CONTAINER" \
  CHENJI_DATA_MOUNT="$DATA_MOUNT" \
  bash "$RELEASE_DIR/scripts/backup-system.sh" verify-latest --subdir pre-deploy --base-dir "$BASE_DIR" \
  || die "L2 备份校验失败 —— 中止部署"

newest="$(ls -1t "$BASE_DIR/pre-deploy"/chenji_backup_*.json 2>/dev/null | head -1 || true)"
[ -n "$newest" ] || die "L2 备份目录没有 manifest —— 中止部署"
echo "=== 部署前备份全部通过：$newest ==="
echo "=== 可以继续切换版本 / 重建容器 ==="
