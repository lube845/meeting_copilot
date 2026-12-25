#!/usr/bin/env bash
# 智能会议助手 - Docker 卷 / MySQL 逻辑备份
# 设计目标：宿主机零依赖（不需要安装 mysql-client / tar / gzip），全部操作通过 Docker 完成。
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ENV_FILE:-$ROOT_DIR/docker/.env}"

MYSQL_CONTAINER="${MYSQL_CONTAINER:-meeting_copilot-mysql-1}"
MINIO_VOLUME="${MINIO_VOLUME:-meeting_copilot_minio_data}"
TEMPLATES_VOLUME="${TEMPLATES_VOLUME:-meeting_copilot_meeting_templates}"
ALPINE_IMAGE="${ALPINE_IMAGE:-alpine:3.20}"
BACKUP_ROOT="${BACKUP_ROOT:-$ROOT_DIR/backups}"

log()  { printf '[backup] %s\n' "$*"; }
die()  { printf '[backup] ERROR: %s\n' "$*" >&2; exit 1; }

env_get() {
  local key="$1" default="${2:-}" value=""
  if [[ -f "$ENV_FILE" ]]; then
    value="$(grep -E "^${key}=" "$ENV_FILE" | tail -n 1 | cut -d= -f2- | tr -d '\r' || true)"
    # 去掉常见的外层引号
    value="${value%\"}"; value="${value#\"}"
    value="${value%\'}"; value="${value#\'}"
  fi
  printf '%s' "${value:-$default}"
}

if [[ $# -gt 0 ]]; then
  BACKUP_DIR="$1"
else
  BACKUP_DIR="$BACKUP_ROOT/meeting_copilot_$(date +%Y%m%d_%H%M%S)"
fi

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

mkdir -p "$BACKUP_DIR"
BACKUP_DIR="$(cd "$BACKUP_DIR" && pwd)"
log "备份目标目录: $BACKUP_DIR"

cleanup_on_error() {
  local code=$?
  if [[ $code -ne 0 ]]; then
    printf '[backup] 备份失败（退出码 %s），保留目录供排查: %s\n' "$code" "$BACKUP_DIR" >&2
  fi
}
trap cleanup_on_error EXIT

log "1/3 导出 MySQL 逻辑备份 ($DB_NAME) ..."
docker exec -e MYSQL_PWD="$MYSQL_ROOT_PASSWORD" "$MYSQL_CONTAINER" \
  mysqldump -uroot --single-transaction --routines --triggers \
  --default-character-set=utf8mb4 "$DB_NAME" \
  | docker run --rm -i -v "$BACKUP_DIR:/backup" "$ALPINE_IMAGE" \
      sh -c 'gzip > /backup/mysql.sql.gz'

log "2/3 打包 MinIO 数据卷 ($MINIO_VOLUME) ..."
docker run --rm \
  -v "$MINIO_VOLUME:/source:ro" \
  -v "$BACKUP_DIR:/backup" \
  "$ALPINE_IMAGE" \
  tar czf /backup/minio_data.tar.gz -C /source .

log "3/3 打包会议纪要模板卷 ($TEMPLATES_VOLUME) ..."
docker run --rm \
  -v "$TEMPLATES_VOLUME:/source:ro" \
  -v "$BACKUP_DIR:/backup" \
  "$ALPINE_IMAGE" \
  tar czf /backup/meeting_templates.tar.gz -C /source .

cat > "$BACKUP_DIR/manifest.txt" <<EOF
created_at=$(date -Iseconds)
db_name=$DB_NAME
mysql_container=$MYSQL_CONTAINER
minio_volume=$MINIO_VOLUME
templates_volume=$TEMPLATES_VOLUME
files=mysql.sql.gz,minio_data.tar.gz,meeting_templates.tar.gz
EOF

log "备份完成: $BACKUP_DIR"
log "  - mysql.sql.gz"
log "  - minio_data.tar.gz"
log "  - meeting_templates.tar.gz"
log "恢复示例: ./scripts/restore.sh --yes $BACKUP_DIR"
