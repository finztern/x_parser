#!/usr/bin/env bash
# Живая панель парсеров: работающие аккаунты и уникальные комментарии в коллектор (10/30/60 мин).
#   ./dashboard.sh            — живая панель  (q — выход, f — таблица аккаунтов, r — обновить)
#   ./dashboard.sh --once     — один кадр и выход
#   ./dashboard.sh --json     — метрики в JSON (для скриптов / алертов)
#   ./dashboard.sh --interval 5 --table --plain
set -euo pipefail
cd "$(dirname "$0")"

if [[ ! -d status ]]; then
  echo "❌ Папки ./status ещё нет. Сначала запусти парсеры: docker compose up -d --build" >&2
  exit 1
fi

export PYTHONIOENCODING=utf-8
if command -v python3 >/dev/null 2>&1; then
  exec python3 dashboard/dashboard.py --status status --compose docker-compose.yml "$@"
fi

# python3 на хосте нет — запускаем в контейнере (образ python:3.11-slim уже скачан для парсеров)
TTY=(); [[ -t 0 && -t 1 ]] && TTY=(-it)
exec docker run --rm "${TTY[@]}" -e TERM="${TERM:-xterm-256color}" -e PYTHONIOENCODING=utf-8 \
  -v "$PWD/status:/status:ro" -v "$PWD/docker-compose.yml:/compose.yml:ro" -v "$PWD/dashboard:/d:ro" \
  python:3.11-slim python /d/dashboard.py --status /status --compose /compose.yml "$@"
