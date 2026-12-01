#!/usr/bin/env bash
# ============================================================
# v1.6.3 共享：识别运行中容器的真实生产数据卷 / 镜像 / 路径
#
# 由 backup-system.sh 与 pre-deploy-backup.sh source 使用。
# 调用方需先定义：
#   BACKEND_CONTAINER（默认 chenji_hub_backend）
#   DATA_MOUNT（默认 /app/data）
#
# 成功后导出：
#   BACKEND_IMAGE       运行中容器使用的镜像
#   CONTAINER_STARTED   容器启动时间
#   VOLUME_SPEC         传给 docker run -v 的卷名或绑定目录
#   VOLUME_DESC         人类可读描述（用于日志）
#   DB_URL              容器的 DATABASE_URL（可能为空）
#   DATA_DIR_ENV        容器的 DATA_DIR（可能为空）
#
# 为什么不用 compose：cron 在 $HOME 运行、release 目录每次被替换，
# Compose 项目名会随之变化并解析到另一个（可能是全新的空）卷。
# 直接从运行中的生产容器读取挂载信息，才能保证备份的是真实数据。
# ============================================================

die() { echo "✗ $*" >&2; exit 1; }

container_env() {
  docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$BACKEND_CONTAINER" 2>/dev/null \
    | sed -n "s/^$1=//p" | head -1
}

collect_prod_context() {
  command -v docker >/dev/null 2>&1 || die "找不到 docker 命令（cron 的 PATH 可能不完整）"
  docker info >/dev/null 2>&1 || die "当前用户无权访问 Docker（请确认部署用户在 docker 组内）"
  docker inspect "$BACKEND_CONTAINER" >/dev/null 2>&1 \
    || die "找不到运行中的容器 $BACKEND_CONTAINER，无法确认真实生产数据卷"
  BACKEND_IMAGE="$(docker inspect -f '{{.Config.Image}}' "$BACKEND_CONTAINER")"
  CONTAINER_STARTED="$(docker inspect -f '{{.State.StartedAt}}' "$BACKEND_CONTAINER" 2>/dev/null || echo unknown)"
  local mount_info
  mount_info="$(docker inspect -f \
    "{{range .Mounts}}{{if eq .Destination \"$DATA_MOUNT\"}}{{.Type}}|{{.Name}}|{{.Source}}{{end}}{{end}}" \
    "$BACKEND_CONTAINER")"
  [ -n "$mount_info" ] || die "运行中容器没有挂载 $DATA_MOUNT，无法定位真实生产数据卷"
  local mount_type mount_name mount_source
  IFS='|' read -r mount_type mount_name mount_source <<< "$mount_info"
  case "$mount_type" in
    volume)
      [ -n "$mount_name" ] || die "无法确定 $DATA_MOUNT 的 Docker 卷名"
      docker volume inspect "$mount_name" >/dev/null 2>&1 || die "Docker 卷不存在：$mount_name"
      VOLUME_SPEC="$mount_name"
      VOLUME_DESC="docker volume $mount_name"
      ;;
    bind)
      [ -n "$mount_source" ] && [ -d "$mount_source" ] || die "绑定挂载目录不存在：$mount_source"
      VOLUME_SPEC="$mount_source"
      VOLUME_DESC="bind $mount_source"
      ;;
    *)
      die "无法识别的 $DATA_MOUNT 挂载类型：$mount_type"
      ;;
  esac
  DB_URL="$(container_env DATABASE_URL)"
  DATA_DIR_ENV="$(container_env DATA_DIR)"

  # 容器内的数据库路径：sqlite:////app/data/chenji_hub.db -> /app/data/chenji_hub.db
  case "$DB_URL" in
    sqlite:///*) DB_PATH_IN_CONTAINER="${DB_URL#sqlite:///}" ;;
    "")          DB_PATH_IN_CONTAINER="$DATA_MOUNT/chenji_hub.db" ;;
    *)           DB_PATH_IN_CONTAINER="" ;;
  esac
}
