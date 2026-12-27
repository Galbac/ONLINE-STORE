#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
stage=${1:-}
case "$stage" in
    prod|test) ;;
    *) echo "Usage: $0 prod|test <compose command>" >&2; exit 2 ;;
esac
shift
envfile=.env.$stage
if ! grep -qx "SERVER_STAGE=$stage" "$envfile"; then
    echo "Expected SERVER_STAGE=$stage in $envfile" >&2
    exit 2
fi
# Shell variables take precedence over Compose's --env-file.
unset APP_ENV POSTGRES_DB POSTGRES_USER POSTGRES_PASSWORD JWT_SECRET_KEY PASSWORD_RESET_TOKEN_SECRET HEALTH_INTERNAL_TOKEN
export SERVER_STAGE="$stage"
exec docker compose --env-file "$envfile" -p "grocerystore-$stage" \
    -f docker-compose.server.yml -f docker-compose.shared.yml "$@"
