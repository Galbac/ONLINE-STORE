#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
target=${1:?Usage: prepare_shared_nginx.sh /path/to/911}
target=$(cd "$target" && pwd)
mkdir -p "$target/docker/nginx/pobeda"
cp nginx/shared-host.conf "$target/docker/nginx/pobeda.conf"
cp nginx/snippets/security-headers.conf "$target/docker/nginx/pobeda/security-headers.conf"
sed -e 's@/etc/nginx/snippets/@/etc/nginx/pobeda/@g' \
    -e 's/http:\/\/backend/http:\/\/pobeda_backend/g' \
    -e 's/admin_export_authorization/pobeda_export_authorization/g' \
    -e 's/zone=api_limit/zone=pobeda_api_limit/g' \
    -e 's/zone=auth_limit/zone=pobeda_auth_limit/g' \
    -e 's/shared:SSL:/shared:POBEDA_SSL:/g' \
    nginx/snippets/api.conf > "$target/docker/nginx/pobeda/api.conf"
