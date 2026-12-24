#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
case "${1:-}" in
    prod|test) file=.env.$1 ;;
    *) echo "Usage: $0 prod|test" >&2; exit 2 ;;
esac
umask 077
set -C
while IFS= read -r line; do
    case "$line" in
        POSTGRES_PASSWORD=|JWT_SECRET_KEY=|PASSWORD_RESET_TOKEN_SECRET=|HEALTH_INTERNAL_TOKEN=|FASTAPI_CFG__WEB__JWT_SECRET=|PAYMENT_PROVIDER_WEBHOOK_SECRET=)
            secret=$(openssl rand -hex 32)
            line=$line$secret ;;
    esac
    printf '%s\n' "$line"
done < "$file.example" > "$file"
