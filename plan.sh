#!/usr/bin/env bash
# Автоплан пула.
#   ./plan.sh 10            — что нужно на 10 твитов/с при текущем числе аккаунтов (cookies/cookies_N.json)
#   ./plan.sh 10 60         — «а если у меня будет 60 аккаунтов?»
#   ./plan.sh 10 60 55      — 60 аккаунтов, из них 55 годных
#   ./plan.sh live          — как сейчас устроена работа живого пула (кто в работе, кто отдыхает)
cd "$(dirname "$0")" || exit 1
if [[ "${1:-}" == "live" ]]; then
  STATUS_DIR=status exec python3 parser/planner.py --live
fi
[[ -n "${1:-}" ]] || { sed -n 2,6p "$0"; exit 1; }
N="${2:-$(ls cookies/cookies_*.json 2>/dev/null | wc -l)}"
ARGS=(--target "$1" --accounts "$N")
[[ -n "${3:-}" ]] && ARGS+=(--healthy "$3")
exec python3 parser/planner.py "${ARGS[@]}"
