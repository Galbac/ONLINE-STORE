#!/bin/sh
set -eu

for domain in "$DOMAIN_NAME" "$API_DOMAIN"; do
    case "$domain" in
        ''|*[!a-zA-Z0-9.-]*|.*|*..*|*.) echo "Invalid domain" >&2; exit 1 ;;
    esac
done

render() {
    envsubst '${DOMAIN_NAME} ${API_DOMAIN}' < "/etc/pobeda/$1.conf.template" > "/etc/nginx/conf.d/$1.tmp"
    mv "/etc/nginx/conf.d/$1.tmp" "/etc/nginx/conf.d/$1.conf"
}

live=/etc/letsencrypt/live/$DOMAIN_NAME
marker=/etc/letsencrypt/.reload-required
render default
if [ -s "$live/fullchain.pem" ] && [ -s "$live/privkey.pem" ]; then
    render https
else
    rm -f /etc/nginx/conf.d/https.conf
fi

(
    trap 'exit 0' HUP INT TERM
    while :; do
        sleep "${CERTIFICATE_RELOAD_INTERVAL_SECONDS:-60}" &
        wait $! || exit
        if [ -f "$marker" ]; then
            render https
            if nginx -t && nginx -s reload; then
                rm -f "$marker"
            fi
        fi
    done
) &
