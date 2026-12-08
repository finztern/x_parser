#!/usr/bin/env bash
# Ручной логин аккаунта в X через браузер в noVNC.
#   ./login.sh <N> [--start] [--scroll auto|manual|none] [--refresh-fp] [--engine patchright]
set -euo pipefail
cd "$(dirname "$0")"

IMAGE="twitter-login"

if [[ $# -lt 1 || ! "$1" =~ ^[0-9]+$ ]]; then
  cat <<USAGE
Использование: ./login.sh <N> [опции]
  N               номер парсера/аккаунта (cookies_N.json, parser_N)
  --start         после успешного логина сразу запустить/перезапустить parser_N
  --scroll MODE   auto (по умолчанию: скроллит скрипт) | manual (скроллишь ты) | none
  --scroll-min S / --scroll-max S   диапазон длительности скролла, сек (60..180)
  --refresh-fp    сгенерировать отпечаток заново
  --engine E      native (по умолчанию, чистый Chrome без автоматизации) | playwright | patchright
  --fresh         удалить профиль браузера (сессию) аккаунта и начать с нуля
  --timeout S     сколько ждать логина (по умолчанию 1800)
Переменные: BIND_ADDR=0.0.0.0 (noVNC в локальную сеть; по умолчанию только localhost), PUBLIC_HOST, NOVNC_PORT
Режим хаба (включается сам, если запущен контейнер vpnhub; HUB=0 — выключить, HUB=1 — потребовать):
  нода аккаунта берётся из хаба: bindings.conf → vless.conf (account_N) → NODE=… (например NODE=ip:1.2.3.4 ./login.sh 5)
  --start после логина перезапускает ТОЛЬКО процесс этого аккаунта внутри контейнера parsers
USAGE
  exit 1
fi

N="$1"; shift
START=0
PASS=()
for a in "$@"; do
  if [[ "$a" == "--start" ]]; then START=1; else PASS+=("$a"); fi
done

command -v docker >/dev/null || { echo "❌ docker не найден"; exit 1; }

# Режим хаба: один контейнер vpnhub вместо vpn_N. По умолчанию включается сам, если vpnhub запущен.
HUB="${HUB:-auto}"
HUB_NET=""
if [[ "$HUB" != "0" ]]; then
  if [[ -n "$(docker ps -q -f name='^vpnhub$' 2>/dev/null)" ]]; then
    HUB_NET="$(docker inspect vpnhub --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}' | awk '{print $1}')"
  elif [[ "$HUB" == "1" ]]; then
    echo "❌ HUB=1, но контейнер vpnhub не запущен (docker compose -f docker-compose.hub.yml up -d vpnhub)"; exit 1
  fi
fi
if [[ -z "$HUB_NET" ]]; then
  [[ -f vless.conf ]] || { echo "❌ нет vless.conf"; exit 1; }
  [[ -f docker-compose.yml ]] || { echo "❌ нет docker-compose.yml"; exit 1; }
else
  echo "🌐 Режим хаба: нода аккаунта берётся из vpnhub (сеть $HUB_NET)"
fi
mkdir -p cookies profiles

# noVNC без пароля. На VPS он должен слушать ТОЛЬКО localhost (доступ — через SSH-туннель).
# Для локальной сети: BIND_ADDR=0.0.0.0 ./login.sh N
BIND_ADDR="${BIND_ADDR:-127.0.0.1}"
PORT="${NOVNC_PORT:-$((6080 + N))}"
if [[ -z "${PUBLIC_HOST:-}" ]]; then
  if [[ "$BIND_ADDR" == "127.0.0.1" ]]; then
    PUBLIC_HOST="localhost"
  else
    PUBLIC_HOST="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}')"
    PUBLIC_HOST="${PUBLIC_HOST:-$(hostname -I | awk '{print $1}')}"
  fi
fi
if [[ "$BIND_ADDR" == "127.0.0.1" ]]; then
  echo "🔐 noVNC доступен только на сервере. На СВОЁМ ПК открой туннель (в отдельном терминале):"
  echo "   ssh -N -L $PORT:127.0.0.1:$PORT ${USER:-user}@<IP-ВПС>"
  echo "   затем открой ссылку ниже в браузере на своём ПК."
fi

if docker image inspect "$IMAGE" >/dev/null 2>&1; then
  docker build -q -f login/Dockerfile -t "$IMAGE" . >/dev/null
else
  echo "🔨 Первая сборка образа (несколько минут)..."
  docker build -f login/Dockerfile -t "$IMAGE" .
fi

TTY=(); [[ -t 0 && -t 1 ]] && TTY=(-it)
ENVS=(-e PUBLIC_HOST="$PUBLIC_HOST" -e NOVNC_PORT="$PORT" -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)")
[[ -n "${ACCOUNT_KEY:-}" ]] && ENVS+=(-e ACCOUNT_KEY="$ACCOUNT_KEY")
[[ -n "${ENGINE:-}" ]] && ENVS+=(-e ENGINE="$ENGINE")

MOUNTS=()
if [[ -n "$HUB_NET" ]]; then
  # Хаб: контейнер логина встаёт в сеть vpnhub; vless.conf и bindings.conf нужны только чтобы узнать ноду аккаунта
  ENVS+=(-e VPN_HUB_API="http://vpnhub:9099")
  [[ -n "${NODE:-}" ]] && ENVS+=(-e NODE="$NODE")
  [[ -f vless.conf ]]    && MOUNTS+=(-v "$PWD/vless.conf:/vpn_src/vless.conf:ro")
  [[ -f bindings.conf ]] && MOUNTS+=(-v "$PWD/bindings.conf:/app/bindings.conf:ro")
  NETARGS=(--network "$HUB_NET")
else
  MOUNTS+=(-v "$PWD/vless.conf:/vpn_src/vless.conf:ro" -v "$PWD/docker-compose.yml:/src/docker-compose.yml:ro")
  NETARGS=()
fi

set +e
docker run --rm --init "${TTY[@]}" \
  --name "twitter-login-$N" --hostname "login-$N" --shm-size=1g \
  "${NETARGS[@]}" \
  -p "$BIND_ADDR:$PORT:6080" \
  "${MOUNTS[@]}" \
  -v "$PWD/cookies:/app/cookies" \
  -v "$PWD/profiles:/app/profiles" \
  "${ENVS[@]}" "$IMAGE" "$N" "${PASS[@]}"
RC=$?
set -e

if [[ $RC -eq 0 && $START -eq 1 ]]; then
  if [[ -n "$HUB_NET" ]]; then
    # runner.py внутри контейнера parsers подхватит файл за несколько секунд и перезапустит только аккаунт N
    mkdir -p status/runner_cmd
    : > "status/runner_cmd/restart_$N"
    if [[ -z "$(docker ps -q -f name='^parsers$' 2>/dev/null)" ]]; then
      echo "ℹ️  Контейнер parsers не запущен — куки сохранены. Запусти: docker compose -f docker-compose.hub.yml up -d parsers"
    else
      echo "🚀 Перезапуск p$N в контейнере parsers (через несколько секунд): docker logs -f parsers 2>&1 | grep '\\[p$N\\]'"
    fi
  else
    echo "🚀 Запускаю parser_$N..."
    if [[ -n "$(docker compose ps -q "parser_$N" 2>/dev/null)" ]]; then
      docker compose restart "parser_$N"
    else
      docker compose up -d --build "parser_$N"
    fi
  fi
fi
exit $RC
