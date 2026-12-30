#!/bin/sh
set -e
umask 077

BACKUP_DIR="${BACKUP_DIR:-/backups}"
mkdir -p "$BACKUP_DIR"

INTERVAL="${BACKUP_INTERVAL_HOURS:-6}"
KEEP_DAYS="${BACKUP_KEEP_DAYS:-14}"
INCLUDE_MEDIA="${BACKUP_INCLUDE_MEDIA:-false}"
MEDIA_DIR="${BACKUP_MEDIA_DIR:-/media}"
MEDIA_TEMP=""
DUMP_PATH=""
COMPRESSED_PATH=""
cleanup() {
    [ -z "$MEDIA_TEMP" ] || rm -f "$MEDIA_TEMP"
    [ -z "$DUMP_PATH" ] || rm -f "$DUMP_PATH"
    [ -z "$COMPRESSED_PATH" ] || rm -f "$COMPRESSED_PATH"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

echo "### PostgreSQL Automated Backup Service started."
echo "### Backup frequency: every ${INTERVAL} hours. Retaining backups for: ${KEEP_DAYS} days."

# Бесконечный цикл выполнения бэкапов
while true; do
    TIMESTAMP=$(date +"%Y%m%d_%H%M%S")
    FILENAME="db_backup_${TIMESTAMP}.sql.gz"
    DUMP_PATH="${BACKUP_DIR}/${FILENAME}.sql.tmp"
    COMPRESSED_PATH="${BACKUP_DIR}/${FILENAME}.tmp"

    MEDIA_PATH="${BACKUP_DIR}/db_backup_${TIMESTAMP}.media.tar.gz"
    MEDIA_TEMP="${MEDIA_PATH}.tmp"

    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Creating database backup..."

    # Создание сжатого дампа базы данных
    if pg_dump -h "${POSTGRES_HOST:-postgres}" -U "$POSTGRES_USER" "$POSTGRES_DB" > "$DUMP_PATH" \
        && gzip -c "$DUMP_PATH" > "$COMPRESSED_PATH" \
        && gzip -t "$COMPRESSED_PATH" \
        && mv "$COMPRESSED_PATH" "${BACKUP_DIR}/${FILENAME}"; then
        complete=true
        if [ "$INCLUDE_MEDIA" = true ]; then
            if tar -czf "$MEDIA_TEMP" -C "$MEDIA_DIR" . \
                && gzip -t "$MEDIA_TEMP" && mv "$MEDIA_TEMP" "$MEDIA_PATH"; then
                echo "### Media archive: ${MEDIA_PATH}"
            else
                complete=false
                echo "ERROR: Media backup failed. Database dump saved: ${FILENAME}" >&2
            fi
        fi
        if [ "$complete" = true ]; then
            echo "[$(date '+%Y-%m-%d %H:%M:%S')] Backup successfully created: ${FILENAME} (Size: $(du -h "${BACKUP_DIR}/${FILENAME}" | cut -f1))"
            find "$BACKUP_DIR" -type f -name "db_backup_*.sql.gz" -mtime "+${KEEP_DAYS}" -delete 2>/dev/null || true
            if [ "$INCLUDE_MEDIA" = true ]; then
                find "$BACKUP_DIR" -type f -name "db_backup_*.media.tar.gz" -mtime "+${KEEP_DAYS}" -delete 2>/dev/null || true
            fi
        fi
    else
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] ERROR: Backup failed!"
    fi
    cleanup

    # Ожидание следующего цикла
    sleep "${INTERVAL}h" &
    wait $!
done
