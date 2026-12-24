#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
stage=${1:-}
case "$stage" in
    local) envfile=.env; project=grocerystore ;;
    prod|test)
        envfile=.env.$stage
        project=grocerystore-$stage
        if [ -f "$envfile" ] && ! grep -qx "SERVER_STAGE=$stage" "$envfile"; then
            echo "Expected SERVER_STAGE=$stage in $envfile" >&2
            exit 2
        fi
        export SERVER_STAGE="$stage"
        ;;
    *) echo "Usage: $0 local|test|prod <compose command>" >&2; exit 2 ;;
esac
shift
exec docker compose --env-file "$envfile" -p "$project" -f "docker-compose.$stage.yml" "$@"
