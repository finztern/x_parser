#!/bin/bash
set -e

ACCOUNT="${ACCOUNT:-}"
HTTP_PORT="${HTTP_PORT:-7890}"

if [ -z "$ACCOUNT" ] && [ -z "${VLESS_URL:-}" ]; then
    echo "❌ Не задан ACCOUNT (например account_1) или VLESS_URL!"
    exit 1
fi

echo "🔒 VPN контейнер | Аккаунт: ${ACCOUNT:-VLESS_URL} | HTTP: $HTTP_PORT"

python3 /usr/local/bin/gen_config.py

echo "🚀 Запускаем mihomo..."
exec mihomo -d /vpn -f /vpn/config.yaml
