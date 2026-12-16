#!/usr/bin/env bash
# Управление хабом:  ./hubctl.sh nodes [фильтр] | resolve <q> | check <q|all> | exit <q>
#                    ./hubctl.sh bind <N> <нода>   — привязать аккаунт N к ноде (запись в bindings.conf)
#   <нода>: #12 | port:20011 | key:… | уникальный кусок тега  (ip: часто неоднозначен — на одном IP бывают десятки нод)
if [[ "${1:-}" == "bind" ]]; then
  [[ $# -ge 3 ]] || { echo "использование: ./hubctl.sh bind <N> <нода>   например: ./hubctl.sh bind 2 '#5'"; exit 1; }
  N="$2"; shift 2
  LINE="$(docker exec vpnhub python3 /app/hubctl.py bindline "$N" "$*")" || exit 1
  # пишем в файл только настоящую строку привязки (старый образ vpnhub не знает команду bindline и печатает справку)
  if ! [[ "$LINE" =~ ^[0-9]+\ =\ key:[0-9a-f]+ ]]; then
    echo "❌ хаб ответил не строкой привязки — похоже, образ vpnhub старый. Обнови его:"
    echo "   docker compose -f docker-compose.hub.yml up -d --build vpnhub"
    exit 1
  fi
  touch bindings.conf
  printf '%s\n' "$LINE" >> bindings.conf      # при повторной привязке побеждает последняя строка
  echo "✅ bindings.conf: $LINE"
  exit 0
fi
exec docker exec vpnhub python3 /app/hubctl.py "$@"
