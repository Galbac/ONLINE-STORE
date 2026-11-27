#!/bin/sh
set -e

if [ -z "$DOMAIN_NAME" ] || [ -z "$CERTBOT_EMAIL" ]; then
    echo "ERROR: export DOMAIN_NAME and CERTBOT_EMAIL before running this script."
    exit 1
fi
case "$DOMAIN_NAME" in
    *[!a-zA-Z0-9.-]*|.*|*..*|*.) echo "ERROR: Invalid DOMAIN_NAME"; exit 1 ;;
esac
DOMAIN_NAME=$(printf '%s' "$DOMAIN_NAME" | tr '[:upper:]' '[:lower:]')
export DOMAIN_NAME
CERT_BOOTSTRAP_DIR=""
trap '[ -z "$CERT_BOOTSTRAP_DIR" ] || rm -rf "$CERT_BOOTSTRAP_DIR"' EXIT
trap 'exit 1' HUP INT TERM

install_bootstrap_certificate() {
    docker compose -f docker-compose.prod.yml run --rm --no-deps \
        --entrypoint /bin/sh -v "$CERT_BOOTSTRAP_DIR:/bootstrap:ro" certbot -c '
        mkdir -p "/etc/letsencrypt/live/$1"
        cp /bootstrap/fullchain.pem "/etc/letsencrypt/live/$1/fullchain.pem"
        cp /bootstrap/privkey.pem "/etc/letsencrypt/live/$1/privkey.pem"
        chmod 600 "/etc/letsencrypt/live/$1/privkey.pem"
        touch "/etc/letsencrypt/.bootstrap-$1"
        ' sh "$DOMAIN_NAME"
}

if docker compose -f docker-compose.prod.yml run --rm --no-deps --entrypoint /bin/sh certbot -c '
    test -s "/etc/letsencrypt/live/$1/fullchain.pem" && test -s "/etc/letsencrypt/live/$1/privkey.pem" && test ! -f "/etc/letsencrypt/.bootstrap-$1"
    ' sh "$DOMAIN_NAME"; then
    DUMMY=0
else
    DUMMY=1
    CERT_BOOTSTRAP_DIR=$(mktemp -d)
    openssl req -x509 -nodes -newkey rsa:2048 -days 1 \
        -keyout "$CERT_BOOTSTRAP_DIR/privkey.pem" \
        -out "$CERT_BOOTSTRAP_DIR/fullchain.pem" \
        -subj "/CN=$DOMAIN_NAME"
    install_bootstrap_certificate
fi

docker compose -f docker-compose.prod.yml up -d --build nginx

if [ "$DUMMY" = "1" ]; then
    docker compose -f docker-compose.prod.yml run --rm --no-deps --entrypoint /bin/sh certbot -c '
        rm -f "/etc/letsencrypt/live/$1/fullchain.pem" "/etc/letsencrypt/live/$1/privkey.pem" "/etc/letsencrypt/.bootstrap-$1"
        rmdir "/etc/letsencrypt/live/$1"
        ' sh "$DOMAIN_NAME"
    if ! docker compose -f docker-compose.prod.yml run --rm --no-deps --entrypoint certbot certbot \
        certonly --webroot -w /var/www/certbot --email "$CERTBOT_EMAIL" \
        -d "$DOMAIN_NAME" -d "www.$DOMAIN_NAME" --rsa-key-size 4096 \
        --agree-tos --non-interactive; then
        install_bootstrap_certificate
        echo "ERROR: Certificate issuance failed; temporary certificate restored."
        exit 1
    fi
    docker compose -f docker-compose.prod.yml exec -T nginx nginx -t
    docker compose -f docker-compose.prod.yml exec -T nginx nginx -s reload
fi

docker compose -f docker-compose.prod.yml up -d certbot
echo "### SSL setup finished successfully!"
