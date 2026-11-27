#!/bin/sh

(
    trap 'exit 0' HUP INT TERM
    while :; do
        if [ -f /etc/letsencrypt/.reload-required ]; then
            if nginx -t && nginx -s reload; then
                rm -f /etc/letsencrypt/.reload-required
            fi
        fi
        sleep "${CERTIFICATE_RELOAD_INTERVAL_SECONDS:-60}" &
        wait $! || exit
    done
) &
