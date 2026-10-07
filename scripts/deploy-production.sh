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
bash scripts/backup-production-db.sh

docker compose --env-file .env -f docker-compose.server.yml up -d --build
docker compose --env-file .env -f docker-compose.server.yml ps
