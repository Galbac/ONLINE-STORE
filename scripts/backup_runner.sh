#!/bin/sh
set -e
umask 077

BACKUP_DIR="${BACKUP_DIR:-/backups}"
mkdir -p "$BACKUP_DIR"

INTERVAL="${BACKUP_INTERVAL_HOURS:-6}"
KEEP_DAYS="${BACKUP_KEEP_DAYS:-14}"
DUMP_PATH=""
COMPRESSED_PATH=""
cleanup() {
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

    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Creating database backup..."
    
    # Создание сжатого дампа базы данных
    if pg_dump -h "${POSTGRES_HOST:-postgres}" -U "$POSTGRES_USER" "$POSTGRES_DB" > "$DUMP_PATH" \
        && gzip -c "$DUMP_PATH" > "$COMPRESSED_PATH" \
        && mv "$COMPRESSED_PATH" "${BACKUP_DIR}/${FILENAME}"; then
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] Backup successfully created: ${FILENAME} (Size: $(du -h "${BACKUP_DIR}/${FILENAME}" | cut -f1))"
    else
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] ERROR: Backup failed!"
    fi
    cleanup

    # Ротация: удаление бэкапов старше указанного количества дней
    find "$BACKUP_DIR" -type f -name "db_backup_*.sql.gz" -mtime "+${KEEP_DAYS}" -delete 2>/dev/null || true

    # Ожидание следующего цикла
    sleep "${INTERVAL}h" &
    wait $!
done
