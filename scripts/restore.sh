#!/usr/bin/env bash
# 智能会议助手 - 从 backup.sh 生成的备份目录恢复 MySQL 与 Docker 数据卷
# 用法: ./scripts/restore.sh [--yes] [备份目录]
# 不传备份目录时，默认使用 $BACKUP_ROOT/meeting_copilot_* 中按名称排序最新的目录。
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ENV_FILE:-$ROOT_DIR/docker/.env}"

MYSQL_CONTAINER="${MYSQL_CONTAINER:-meeting_copilot-mysql-1}"
MINIO_CONTAINER="${MINIO_CONTAINER:-meeting_copilot-minio-1}"
BACKEND_CONTAINER="${BACKEND_CONTAINER:-meeting_copilot-meeting_copilot_backend-1}"
MINIO_VOLUME="${MINIO_VOLUME:-meeting_copilot_minio_data}"
TEMPLATES_VOLUME="${TEMPLATES_VOLUME:-meeting_copilot_meeting_templates}"
ALPINE_IMAGE="${ALPINE_IMAGE:-alpine:3.20}"
BACKUP_ROOT="${BACKUP_ROOT:-$ROOT_DIR/backups}"

log() { printf '[restore] %s\n' "$*"; }
die() { printf '[restore] ERROR: %s\n' "$*" >&2; exit 1; }

env_get() {
  local key="$1" default="${2:-}" value=""
  if [[ -f "$ENV_FILE" ]]; then
    value="$(grep -E "^${key}=" "$ENV_FILE" | tail -n 1 | cut -d= -f2- | tr -d '\r' || true)"
    value="${value%\"}"; value="${value#\"}"
    value="${value%\'}"; value="${value#\'}"
  fi
  printf '%s' "${value:-$default}"
}

ASSUME_YES=0
BACKUP_DIR=""
for arg in "$@"; do
  case "$arg" in
    --yes|-y) ASSUME_YES=1 ;;
    -h|--help)
      sed -n '2,6p' "$0"
      exit 0
      ;;
    -*) die "未知参数: $arg" ;;
    *)
      [[ -z "$BACKUP_DIR" ]] || die "只能指定一个备份目录"
      BACKUP_DIR="$arg"
      ;;
  esac
done

if [[ -z "$BACKUP_DIR" ]]; then
  shopt -s nullglob
  candidates=("$BACKUP_ROOT"/meeting_copilot_*)
  shopt -u nullglob
  [[ ${#candidates[@]} -gt 0 ]] || die "未找到备份目录，请显式传入备份路径"
  BACKUP_DIR="${candidates[${#candidates[@]}-1]}"
fi

[[ -d "$BACKUP_DIR" ]] || die "备份目录不存在: $BACKUP_DIR"
BACKUP_DIR="$(cd "$BACKUP_DIR" && pwd)"
for f in mysql.sql.gz minio_data.tar.gz meeting_templates.tar.gz; do
  [[ -f "$BACKUP_DIR/$f" ]] || die "备份文件缺失: $BACKUP_DIR/$f"
done

MYSQL_ROOT_PASSWORD="${MYSQL_ROOT_PASSWORD:-$(env_get MYSQL_ROOT_PASSWORD)}"
DB_NAME="${DB_NAME:-$(env_get DB_NAME meeting_copilot_db)}"
[[ -n "$MYSQL_ROOT_PASSWORD" ]] || die "MYSQL_ROOT_PASSWORD 未设置（检查 $ENV_FILE）"
[[ "$DB_NAME" =~ ^[A-Za-z0-9_]+$ ]] || die "DB_NAME 含非法字符: $DB_NAME"

command -v docker >/dev/null 2>&1 || die "未找到 docker"
docker inspect -f '{{.State.Running}}' "$MYSQL_CONTAINER" 2>/dev/null | grep -qx true \
  || die "MySQL 容器 $MYSQL_CONTAINER 未运行"
docker volume inspect "$MINIO_VOLUME" >/dev/null 2>&1 \
  || die "数据卷 $MINIO_VOLUME 不存在"
docker volume inspect "$TEMPLATES_VOLUME" >/dev/null 2>&1 \
  || die "数据卷 $TEMPLATES_VOLUME 不存在"

log "即将从以下备份恢复: $BACKUP_DIR"
log "  - 数据库: $DB_NAME（将先 DROP 再重建）"
log "  - 数据卷: $MINIO_VOLUME / $TEMPLATES_VOLUME（将被清空后覆盖）"
if [[ "$ASSUME_YES" != "1" ]]; then
  read -r -p "此操作不可逆，输入 yes 继续: " answer
  [[ "$answer" == "yes" ]] || die "已取消"
fi

# 恢复期间暂停后端与 MinIO，避免写入数据库 / MinIO；完成后（含异常退出）自动拉起
BACKEND_STOPPED=0
MINIO_STOPPED=0
restart_services() {
  if [[ "$MINIO_STOPPED" == "1" ]]; then
    log "重新启动 MinIO 容器 $MINIO_CONTAINER ..."
    docker start "$MINIO_CONTAINER" >/dev/null || true
    MINIO_STOPPED=0
  fi
  if [[ "$BACKEND_STOPPED" == "1" ]]; then
    log "重新启动后端容器 $BACKEND_CONTAINER ..."
    docker start "$BACKEND_CONTAINER" >/dev/null || true
    BACKEND_STOPPED=0
  fi
}
trap restart_services EXIT

if docker inspect "$BACKEND_CONTAINER" >/dev/null 2>&1; then
  if [[ "$(docker inspect -f '{{.State.Running}}' "$BACKEND_CONTAINER")" == "true" ]]; then
    log "停止后端容器 $BACKEND_CONTAINER ..."
    docker stop "$BACKEND_CONTAINER" >/dev/null
    BACKEND_STOPPED=1
  fi
fi

if docker inspect "$MINIO_CONTAINER" >/dev/null 2>&1; then
  if [[ "$(docker inspect -f '{{.State.Running}}' "$MINIO_CONTAINER")" == "true" ]]; then
    log "停止 MinIO 容器 $MINIO_CONTAINER ..."
    docker stop "$MINIO_CONTAINER" >/dev/null
    MINIO_STOPPED=1
  fi
fi

log "1/3 恢复 MySQL 数据库 ($DB_NAME) ..."
docker exec -e MYSQL_PWD="$MYSQL_ROOT_PASSWORD" "$MYSQL_CONTAINER" \
  mysql -uroot -e "DROP DATABASE IF EXISTS \`$DB_NAME\`; CREATE DATABASE \`$DB_NAME\` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"
docker run --rm -i -v "$BACKUP_DIR:/backup:ro" "$ALPINE_IMAGE" \
  gzip -dc /backup/mysql.sql.gz \
  | docker exec -i -e MYSQL_PWD="$MYSQL_ROOT_PASSWORD" "$MYSQL_CONTAINER" \
      mysql -uroot --default-character-set=utf8mb4 "$DB_NAME"

restore_volume() {
  local volume="$1" archive="$2"
  docker run --rm \
    -v "$volume:/target" \
    -v "$BACKUP_DIR:/backup:ro" \
    "$ALPINE_IMAGE" \
    sh -c 'set -eu; find /target -mindepth 1 -delete; tar xzf "/backup/$1" -C /target' _ "$archive"
}

log "2/3 恢复 MinIO 数据卷 ($MINIO_VOLUME) ..."
restore_volume "$MINIO_VOLUME" "minio_data.tar.gz"

log "3/3 恢复会议纪要模板卷 ($TEMPLATES_VOLUME) ..."
restore_volume "$TEMPLATES_VOLUME" "meeting_templates.tar.gz"

restart_services
log "恢复完成。后端启动时会自动执行数据库结构幂等升级。"
