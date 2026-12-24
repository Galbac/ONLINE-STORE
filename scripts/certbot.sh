#!/bin/sh
set -eu
trap 'exit 0' TERM INT

root=/var/www/certbot
conf=/etc/letsencrypt

# Only contact the CA when both names serve this container's challenge directory.
challenge_ready() {
    python - "$root" "$DOMAIN_NAME" "$API_DOMAIN" <<'PY'
from http.client import HTTPConnection, HTTPException
from pathlib import Path
import secrets
import sys

token = secrets.token_hex(16)
url = "/.well-known/acme-challenge/" + token
path = Path(sys.argv[1] + url)
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(token)
try:
    for host in sys.argv[2:]:
        conn = HTTPConnection(host, timeout=8)
        conn.request("GET", url)
        response = conn.getresponse()
        if response.status != 200 or response.read(64) != token.encode():
            sys.exit(f"Waiting for HTTP-01 on {host}")
        conn.close()
except (OSError, HTTPException) as error:
    sys.exit(f"Waiting for DNS / HTTP-01 on {host}: {error}")
finally:
    path.unlink(missing_ok=True)
PY
}

issue() {
    if [ -n "${CERTBOT_EMAIL:-}" ]; then
        set -- --email "$CERTBOT_EMAIL"
    else
        set -- --register-unsafely-without-email
    fi
    certbot certonly --non-interactive --agree-tos "$@" --webroot -w "$root" \
        --cert-name "$DOMAIN_NAME" -d "$DOMAIN_NAME" -d "$API_DOMAIN" &&
        touch "$conf/.reload-required"
}

while :; do
    delay=43200
    if [ -s "$conf/renewal/$DOMAIN_NAME.conf" ]; then
        certbot renew --quiet --webroot -w "$root" \
            --deploy-hook "touch $conf/.reload-required" || delay=3600
    elif ! challenge_ready; then
        delay=300
    elif ! issue; then
        delay=3600
    fi
    sleep "$delay" &
    wait $!
done
