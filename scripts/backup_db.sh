#!/bin/sh
set -e
umask 077

cd "$(dirname "$0")/.."
stage=${1:-prod}
case "$stage:${2:-}" in
    prod:|test:|prod:--with-media|test:--with-media) ;;
    *) echo "Usage: $0 prod|test [--with-media]" >&2; exit 2 ;;
esac
[ "$#" -le 2 ] || { echo "Usage: $0 prod|test [--with-media]" >&2; exit 2; }
BACKUP_DIR="${BACKUP_DIR:-./backups/$stage/postgres}"
mkdir -p "$BACKUP_DIR"

TIMESTAMP=$(date +"%Y%m%d_%H%M%S")
FILENAME="grocery_store_${TIMESTAMP}.sql.gz"
DUMP_PATH="${BACKUP_DIR}/${FILENAME}.sql.tmp"
COMPRESSED_PATH="${BACKUP_DIR}/${FILENAME}.tmp"
MEDIA_PATH="${BACKUP_DIR}/grocery_store_${TIMESTAMP}.media.tar.gz"
MEDIA_TEMP="${MEDIA_PATH}.tmp"
trap 'rm -f "$DUMP_PATH" "$COMPRESSED_PATH" "$MEDIA_TEMP"' EXIT
trap 'exit 1' HUP INT TERM

echo "### Starting PostgreSQL backup to ${BACKUP_DIR}/${FILENAME}..."

./scripts/compose.sh "$stage" exec -T postgres \
    sh -c 'exec pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$DUMP_PATH"
gzip -c "$DUMP_PATH" > "$COMPRESSED_PATH"
gzip -t "$COMPRESSED_PATH"
mv "$COMPRESSED_PATH" "${BACKUP_DIR}/${FILENAME}"

if [ "${2:-}" = "--with-media" ]; then
    if ./scripts/compose.sh "$stage" exec -T db_backup tar -czf - -C /media . > "$MEDIA_TEMP" \
        && gzip -t "$MEDIA_TEMP" && mv "$MEDIA_TEMP" "$MEDIA_PATH"; then
        echo "### Media archive: ${MEDIA_PATH}"
    else
        echo "ERROR: Media backup failed. Database dump saved: ${BACKUP_DIR}/${FILENAME}" >&2
        exit 1
    fi
    find "$BACKUP_DIR" -type f -name "grocery_store_*.media.tar.gz" -mtime +14 -delete
fi

echo "### Backup created successfully: ${BACKUP_DIR}/${FILENAME}"
find "$BACKUP_DIR" -type f -name "grocery_store_*.sql.gz" -mtime +14 -delete
echo "### Cleaned up backups older than 14 days."
