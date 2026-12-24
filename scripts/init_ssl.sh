#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
case "${1:-prod}" in
    prod|test) stage=${1:-prod} ;;
    *) echo "Usage: $0 prod|test" >&2; exit 2 ;;
esac
./scripts/compose.sh "$stage" up -d --build nginx certbot
./scripts/compose.sh "$stage" exec -T nginx nginx -t
./scripts/compose.sh "$stage" logs --tail=10 certbot
