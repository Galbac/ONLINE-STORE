#!/bin/sh
set -e
umask 077

cd "$(dirname "$0")/.."
stage=${1:-prod}
case "$stage" in
    prod|test) ;;
    *) echo "Usage: $0 prod|test" >&2; exit 2 ;;
esac
BACKUP_DIR="${BACKUP_DIR:-./backups/$stage/postgres}"
mkdir -p "$BACKUP_DIR"

TIMESTAMP=$(date +"%Y%m%d_%H%M%S")
FILENAME="grocery_store_${TIMESTAMP}.sql.gz"
DUMP_PATH="${BACKUP_DIR}/${FILENAME}.sql.tmp"
COMPRESSED_PATH="${BACKUP_DIR}/${FILENAME}.tmp"
trap 'rm -f "$DUMP_PATH" "$COMPRESSED_PATH"' EXIT
trap 'exit 1' HUP INT TERM

echo "### Starting PostgreSQL backup to ${BACKUP_DIR}/${FILENAME}..."

./scripts/compose.sh "$stage" exec -T postgres \
    sh -c 'exec pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$DUMP_PATH"
gzip -c "$DUMP_PATH" > "$COMPRESSED_PATH"
mv "$COMPRESSED_PATH" "${BACKUP_DIR}/${FILENAME}"

echo "### Backup created successfully: ${BACKUP_DIR}/${FILENAME}"

# Удаление бэкапов старше 14 дней для экономии дискового пространства
find "$BACKUP_DIR" -type f -name "*.sql.gz" -mtime +14 -delete
echo "### Cleaned up backups older than 14 days."
