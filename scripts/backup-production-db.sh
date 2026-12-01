#!/usr/bin/env bash
# ============================================================
# 部署前：给正在使用的生产 SQLite 数据库做一份在线备份
#
# 必须在 `docker compose up -d --build` 之前运行——新容器一启动，
# FastAPI 就会执行 run_migrations()，那时再备份就已经晚了。
#
# 备份失败 → 本脚本非 0 退出 → deploy-production.sh 的 set -e 会立刻中止，
# 既不会重建容器，也不会执行 migration。
#
# ★ fail closed：这里【绝不】传 --allow-missing，也【绝不】跳过卷外备份。
#   本站已经是在跑的正式站点，数据库必须存在、卷外目录必须可用。
#   若库不见了或 /opt/chenji-backups 不可写就放行，`up -d --build` 之后
#   run_migrations() 会重建出一个全新的空库并当成生产库用，那是在
#   "看起来部署成功"的表象下丢掉全部数据。任何一项不达标都要停下来叫人。
#
# ★ 本脚本以「真实生产卷」为准（见 backup-context.sh）：
#   直接从运行中的 chenji_hub_backend 读取 /app/data 的命名卷，
#   不依赖当前目录 / compose 项目名，避免备份到另一个空卷。
# ============================================================
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

COMPOSE=(docker compose --env-file .env -f docker-compose.server.yml)
BACKEND_CONTAINER=chenji_hub_backend
BACKUP_DIR_IN_CONTAINER=/app/data/backups
EXTERNAL_BASE="${CHENJI_BACKUP_DIR:-/opt/chenji-backups}"

echo "=== 生产数据库备份（migration 之前）==="

# 交叉确认：容器在跑时，用 App 自己的配置确认它连的是哪一个库。
# 只展示 sqlite 的路径，避免把可能带密码的连接串打进日志。
if docker ps --format '{{.Names}}' | grep -qx "$BACKEND_CONTAINER"; then
  live_db="$(docker exec "$BACKEND_CONTAINER" python -c \
    'from app.config import settings; print(settings.database_url)' 2>/dev/null || true)"
  case "$live_db" in
    sqlite:*) echo "  运行中容器使用的数据库：$live_db" ;;
    "")       echo "  （未能读取运行中容器的 DATABASE_URL，继续用 compose 环境变量）" ;;
    *)        echo "  （运行中容器用的不是 sqlite，未展示连接串细节）" ;;
  esac
fi

# 用本次 release 里的 backup_db.py（挂进一次性容器），而不是旧镜像里那份——
# 旧镜像里的脚本是上一个版本，可能还没有在线备份与完整性校验。
# 一次性容器由 compose 自己创建，命名卷 / DATABASE_URL 都由 compose 解析，无需猜。
#
# 必须全部满足才算通过：库存在 → 是有效 SQLite → 备份成功 → integrity_check = ok。
# 任意一项不过，backup_db.py 非 0 退出，下面的分支立刻中止整个部署。
if ! "${COMPOSE[@]}" run --rm -T --no-deps \
  -v "$ROOT_DIR/scripts:/deploy-scripts:ro" \
  --entrypoint python backend \
  /deploy-scripts/backup_db.py --out "$BACKUP_DIR_IN_CONTAINER"; then
  echo "" >&2
  echo "✗ 生产数据库备份失败 —— 部署已中止。" >&2
  echo "  未执行 docker compose up -d --build，migration 不会运行，生产库保持原样。" >&2
  echo "  请先查清数据库为何不可用，再重新部署。" >&2
  echo "  （若这确实是全新服务器的首次安装，请人工显式执行 backup_db.py --allow-missing）" >&2
  exit 1
fi

# ------------------------------------------------------------------
# v1.6.3 卷外备份：数据库 + uploads 写到 /opt/chenji-backups/pre-deploy/
# 必须在容器重建之前完成。目录不存在时先初始化；初始化或备份失败都中止部署，
# 任何情况下都不允许「没有卷外备份就继续」。
# ------------------------------------------------------------------
echo "=== 初始化卷外备份目录（只建目录，不写 crontab）==="
if ! bash "$ROOT_DIR/scripts/install-backup-system.sh" --init-only --base-dir "$EXTERNAL_BASE"; then
  echo "" >&2
  echo "✗ 卷外备份目录不可用 —— 部署已中止。" >&2
  echo "  未执行 docker compose up -d --build，生产数据保持原样。" >&2
  exit 1
fi

echo "=== 卷外备份（$EXTERNAL_BASE，部署前，失败即中止）==="
if ! CHENJI_BACKUP_DIR="$EXTERNAL_BASE" bash "$ROOT_DIR/scripts/backup-system.sh" pre-deploy --base-dir "$EXTERNAL_BASE"; then
  echo "" >&2
  echo "✗ 卷外备份失败 —— 部署已中止。" >&2
  echo "  未执行 docker compose up -d --build，migration 不会运行，生产数据保持原样。" >&2
  echo "  请先排查 /opt/chenji-backups 的磁盘空间、权限或 Docker 状态。" >&2
  exit 1
fi

echo "=== 校验刚生成的卷外备份 ==="
if ! CHENJI_BACKUP_DIR="$EXTERNAL_BASE" bash "$ROOT_DIR/scripts/backup-system.sh" verify-latest --subdir pre-deploy --base-dir "$EXTERNAL_BASE"; then
  echo "✗ 卷外备份校验失败 —— 部署已中止。" >&2
  exit 1
fi

echo "=== 备份完成，可以继续部署 ==="
