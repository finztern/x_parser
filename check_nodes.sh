#!/usr/bin/env bash
# Проверка доступности VPN-нод (vless.conf + docker-compose.yml).
#
#   ./check_nodes.sh                  — полная проверка (порт → TLS → реальный трафик через mihomo → x.com)
#   ./check_nodes.sh --no-e2e         — только быстрая проверка порта и TLS с этого сервера (без docker)
#   ./check_nodes.sh --only france,poland   — только указанные (часть имени vpn_* или account_N)
#   ./check_nodes.sh --up             — после проверки поднять ТОЛЬКО рабочие ноды и их парсеры (пачками)
#   ./check_nodes.sh -j 6             — сколько нод проверять параллельно в полной проверке (по умолчанию 4)
set -euo pipefail
cd "$(dirname "$0")"
command -v python3 >/dev/null 2>&1 || { echo "❌ нужен python3:  sudo apt install -y python3" >&2; exit 1; }
exec python3 - "$@" <<'PYEOF'
import argparse
import concurrent.futures as cf
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
from urllib.parse import urlparse, parse_qs, unquote

COMPOSE = os.environ.get("COMPOSE_FILE_PATH", "docker-compose.yml")
VLESS = os.environ.get("VLESS_FILE_PATH", "vless.conf")
COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def col(n, s):
    return "\x1b[38;5;%dm%s\x1b[0m" % (n, s) if COLOR else str(s)


GREEN, RED, YELLOW, GREY, CYAN = 46, 196, 220, 244, 51


# ───────────────────────── разбор файлов ─────────────────────────
def parse_compose():
    """vpn_service -> account_key, parser_idx -> vpn_service (обычным разбором строк, без PyYAML)."""
    vpn, parsers = {}, {}
    cur = None
    with open(COMPOSE, encoding="utf-8", errors="replace") as f:
        for line in f:
            if line.lstrip().startswith("#"):
                continue
            m = re.match(r"^  ([A-Za-z0-9_.-]+):\s*$", line)
            if m:
                cur = m.group(1)
                continue
            if re.match(r"^\S", line):
                cur = None
            if cur and cur.startswith("vpn_"):
                m = re.search(r'ACCOUNT:\s*"?(account_\d+)"?', line)
                if m:
                    vpn[cur] = m.group(1)
            elif cur and cur.startswith("parser_"):
                m = re.search(r'network_mode:\s*"?service:(vpn_[A-Za-z0-9_.-]+)"?', line)
                if m:
                    parsers[int(cur.split("_", 1)[1])] = m.group(1)
    return vpn, parsers


def parse_vless_conf():
    found = {}
    with open(VLESS, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            found[k.strip()] = v.strip()
    return found


# ───────────────────────── этап 1: порт и TLS с этого сервера ─────────────────────────
def check_port_tls(url, timeout):
    r = {"ok": False, "tcp_ms": None, "tls_ms": None, "err": "", "host": "", "port": 0, "sec": "", "net": ""}
    try:
        u = urlparse(url)
        q = {k: v[0] for k, v in parse_qs(u.query, keep_blank_values=True).items()}
        r.update(host=u.hostname or "", port=u.port or 443, sec=q.get("security", "none"), net=q.get("type", "tcp"))
        if not r["host"]:
            r["err"] = "в ссылке нет адреса сервера"
            return r
        sni = q.get("sni") or q.get("host") or r["host"]
    except Exception as e:
        r["err"] = "ссылка не разбирается: %s" % e
        return r
    t0 = time.monotonic()
    try:
        sock = socket.create_connection((r["host"], r["port"]), timeout=timeout)
    except socket.gaierror:
        r["err"] = "DNS: адрес %s не резолвится" % r["host"]
        return r
    except socket.timeout:
        r["err"] = "таймаут %dс: порт недоступен с этого сервера (блок/файрвол/нода выключена)" % timeout
        return r
    except ConnectionRefusedError:
        r["err"] = "соединение отклонено: на порту ничего не слушает"
        return r
    except OSError as e:
        r["err"] = "сеть: %s" % (e.strerror or e)
        return r
    r["tcp_ms"] = int((time.monotonic() - t0) * 1000)
    if r["sec"] in ("tls", "reality", "xtls"):
        t1 = time.monotonic()
        try:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            sock.settimeout(timeout)
            with ctx.wrap_socket(sock, server_hostname=sni):
                r["tls_ms"] = int((time.monotonic() - t1) * 1000)
        except socket.timeout:
            r["err"] = "TCP есть, но TLS-рукопожатие зависло (SNI %s)" % sni
            return r
        except (ssl.SSLError, OSError) as e:
            r["err"] = "TCP есть, но TLS не проходит: %s" % (getattr(e, "reason", None) or e)
            return r
    else:
        sock.close()
    r["ok"] = True
    return r


# ───────────────────────── этап 2: реальный трафик через mihomo ─────────────────────────
INNER = r'''
GEN=${GEN:-/usr/local/bin/gen_config.py}
python3 "$GEN" >/tmp/gen.log 2>&1 || { echo "RESULT fail=config detail=$(tr '\n' ' ' </tmp/gen.log | cut -c1-140)"; exit 0; }
mihomo -d /vpn -f /vpn/config.yaml >/tmp/mihomo.log 2>&1 &
MP=$!
for i in $(seq 1 40); do (echo > /dev/tcp/127.0.0.1/7890) 2>/dev/null && break; sleep 0.25; done
if ! kill -0 $MP 2>/dev/null; then
  echo "RESULT fail=mihomo detail=$(tail -n 3 /tmp/mihomo.log | tr '\n' ' ' | cut -c1-160)"; exit 0
fi
P="--proxy http://127.0.0.1:7890 --max-time ${T:-12}"
G=$(curl -s -o /dev/null -w '%{http_code}' $P https://www.gstatic.com/generate_204 2>/dev/null); GRC=$?
S=$(date +%s.%N)
X=$(curl -s -o /dev/null -w '%{http_code}' $P https://x.com 2>/dev/null); XRC=$?
E=$(date +%s.%N)
DT=$(awk -v a="$S" -v b="$E" 'BEGIN{printf "%.1f", b-a}')
INFO=$(curl -s --proxy http://127.0.0.1:7890 --max-time 8 'http://ip-api.com/json/?fields=countryCode,query' 2>/dev/null \
  | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d.get("countryCode",""), d.get("query",""))' 2>/dev/null)
LOG=$(grep -iE 'error|fail|refused|timeout|reset' /tmp/mihomo.log | tail -n 2 | tr '\n' ' ' | cut -c1-170)
echo "RESULT g=$G grc=$GRC x=$X xrc=$XRC dt=$DT exit=[$INFO] log=[$LOG]"
kill $MP 2>/dev/null
'''


def e2e(svc, account, timeout):
    cmd = ["docker", "compose", "run", "--rm", "--no-deps", "-T", "-e", "ACCOUNT=%s" % account,
           "-e", "T=%d" % timeout, "--entrypoint", "bash", svc, "-c", INNER]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout * 3 + 60)
    except subprocess.TimeoutExpired:
        return {"verdict": "FAIL", "why": "проверка зависла (docker не ответил за разумное время)"}
    out = p.stdout + p.stderr
    m = re.search(r"^RESULT (.*)$", out, flags=re.M)
    if not m:
        tail = " ".join(out.strip().splitlines()[-2:])[:160]
        return {"verdict": "FAIL", "why": "контейнер не отработал: %s" % (tail or "нет вывода (образ vpn собран?)")}
    kv = dict(re.findall(r"(\w+)=(\[[^\]]*\]|\S+)", m.group(1)))
    if "fail" in kv:
        detail = re.search(r"detail=(.*)$", m.group(1))
        why = {"config": "ссылка в vless.conf не превращается в конфиг",
               "mihomo": "mihomo не запустился"}.get(kv["fail"], kv["fail"])
        return {"verdict": "FAIL", "why": "%s: %s" % (why, detail.group(1) if detail else "")}
    exit_info = kv.get("exit", "[]").strip("[]").strip()
    log = kv.get("log", "[]").strip("[]").strip()
    res = {"exit": exit_info, "dt": kv.get("dt", "?"), "x": kv.get("x"), "g": kv.get("g")}
    if kv.get("x") == "200":
        res.update(verdict="OK", why="")
    elif kv.get("g") == "204":
        res.update(verdict="XBLOCK", why="прокси работает, но x.com отвечает HTTP %s → healthcheck (curl -f) не пройдёт" % kv.get("x"))
    else:
        res.update(verdict="FAIL", why="нода не пропускает трафик (gstatic: HTTP %s, curl rc=%s)%s" % (
            kv.get("g"), kv.get("grc"), (" · mihomo: " + log) if log else ""))
    return res


# ───────────────────────── запуск пачками ─────────────────────────
def bring_up(ok_services, parsers, batch=4):
    for i in range(0, len(ok_services), batch):
        chunk = ok_services[i:i + batch]
        svcs = list(chunk) + ["parser_%d" % n for n, v in sorted(parsers.items()) if v in chunk]
        print("▶ docker compose up -d %s" % " ".join(chunk) + " (+ парсеры)")
        r = subprocess.run(["docker", "compose", "up", "-d"] + svcs)
        if r.returncode != 0:
            print(col(RED, "  ошибка запуска пачки, продолжаю со следующей"))


def main():
    ap = argparse.ArgumentParser(description="Проверка VPN-нод")
    ap.add_argument("--no-e2e", action="store_true", help="только порт и TLS (без docker)")
    ap.add_argument("--only", default="", help="через запятую: часть имени vpn_* или account_N")
    ap.add_argument("--up", action="store_true", help="поднять рабочие ноды и их парсеры")
    ap.add_argument("-j", type=int, default=4, help="параллельность полной проверки")
    ap.add_argument("--timeout", type=int, default=6, help="таймаут порта/TLS, сек")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    if not os.path.exists(COMPOSE) or not os.path.exists(VLESS):
        print("❌ запускай из папки проекта (нужны docker-compose.yml и vless.conf)", file=sys.stderr)
        return 2
    vpn, parsers = parse_compose()
    conf = parse_vless_conf()
    if not vpn:
        print("❌ в docker-compose.yml не нашёл сервисы vpn_* с ACCOUNT", file=sys.stderr)
        return 2
    only = [x.strip().lower() for x in a.only.split(",") if x.strip()]
    items = [(s, k) for s, k in vpn.items() if not only or any(o in s.lower() or o == k.lower() for o in only)]
    if not items:
        print("❌ по фильтру --only ничего не найдено", file=sys.stderr)
        return 2

    print(col(CYAN, "Проверка %d нод" % len(items)) + col(GREY, "  (этап 1: порт+TLS с этого сервера%s)" %
                                                           ("" if a.no_e2e else ", этап 2: реальный трафик через mihomo → x.com")))
    # этап 1
    stage1 = {}
    with cf.ThreadPoolExecutor(max_workers=16) as ex:
        futs = {}
        for svc, key in items:
            url = conf.get(key, "")
            if not url.startswith("vless://"):
                stage1[svc] = {"ok": False, "err": "в vless.conf нет рабочей строки '%s = vless://...'" % key,
                               "host": "", "port": 0, "tcp_ms": None, "tls_ms": None, "sec": "", "net": ""}
            else:
                futs[ex.submit(check_port_tls, url, a.timeout)] = svc
        for f in cf.as_completed(futs):
            stage1[futs[f]] = f.result()

    # этап 2 — только для тех, у кого этап 1 прошёл
    stage2 = {}
    if not a.no_e2e:
        todo = [(s, k) for s, k in items if stage1[s]["ok"]]
        if todo:
            print(col(GREY, "  этап 2: %d нод, параллельно %d (docker compose run)…" % (len(todo), a.j)))
            with cf.ThreadPoolExecutor(max_workers=max(1, a.j)) as ex:
                futs = {ex.submit(e2e, s, k, 12): s for s, k in todo}
                for f in cf.as_completed(futs):
                    stage2[futs[f]] = f.result()

    # таблица
    rows, ok_services, summary = [], [], {"OK": 0, "XBLOCK": 0, "FAIL": 0}
    for svc, key in items:
        s1, s2 = stage1[svc], stage2.get(svc)
        addr = ("%s:%s" % (s1["host"], s1["port"])) if s1["host"] else "—"
        tcp = ("%dмс" % s1["tcp_ms"]) if s1["tcp_ms"] is not None else "—"
        tls = ("%dмс" % s1["tls_ms"]) if s1["tls_ms"] is not None else ("—" if s1["sec"] in ("", "none") else "✗")
        if not s1["ok"]:
            verdict, why, ex_ = "FAIL", s1["err"], ""
        elif a.no_e2e:
            verdict, why, ex_ = "OK", ("порт и TLS доступны (реальный трафик не проверялся)" if s1["sec"] in ("tls", "reality", "xtls") else "порт доступен (реальный трафик не проверялся)"), ""
        else:
            verdict, why, ex_ = s2["verdict"], s2.get("why", ""), s2.get("exit", "")
        summary[verdict] += 1
        if verdict == "OK":
            ok_services.append(svc)
        rows.append({"service": svc, "account": key, "addr": addr, "tcp": tcp, "tls": tls,
                     "exit": ex_, "verdict": verdict, "why": why, "net": "%s/%s" % (s1["net"], s1["sec"]) if s1["sec"] else ""})

    if a.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        w = {"service": max(len(r["service"]) for r in rows), "addr": min(36, max(len(r["addr"]) for r in rows))}
        print()
        print(col(GREY, "%-*s  %-10s %-*s %6s %6s  %-22s  %s" % (w["service"], "Нода", "Аккаунт", w["addr"], "Адрес", "TCP", "TLS", "Выход (страна IP)", "Результат")))
        for r in rows:
            mark = {"OK": col(GREEN, "✓ OK"), "XBLOCK": col(YELLOW, "⚠ x.com"), "FAIL": col(RED, "✗ FAIL")}[r["verdict"]]
            line = "%-*s  %-10s %-*s %6s %6s  %-22s  %s" % (
                w["service"], r["service"], r["account"], w["addr"], r["addr"][:w["addr"]], r["tcp"], r["tls"], r["exit"][:22], mark)
            print(line + ((" " + col(GREY, r["why"])) if r["why"] else ""))
        print()
        print("Итого: %s  %s  %s" % (col(GREEN, "рабочих %d" % summary["OK"]),
                                    col(YELLOW, "x.com блокирует %d" % summary["XBLOCK"]),
                                    col(RED, "нерабочих %d" % summary["FAIL"])))
        hints = []
        if any(r["verdict"] == "FAIL" and ("таймаут" in r["why"] or "отклонено" in r["why"]) for r in rows):
            hints.append("«таймаут/отклонено»: нода недоступна именно с этого сервера. Проверь ту же ссылку с другого места;\n"
                         "   возможно, хостер ноды блокирует IP дата-центра VPS или ссылка протухла (подписка закончилась).")
        if any(r["verdict"] == "XBLOCK" for r in rows):
            hints.append("«x.com отвечает ошибкой»: нода живая, но X режет её выходной IP. Для таких нод нужна другая нода/IP.")
        if any("TLS" in r["why"] for r in rows if r["verdict"] == "FAIL"):
            hints.append("«TLS не проходит»: проверь sni/host/security в ссылке (скопирована полностью, без пробелов и переносов).")
        for h in hints:
            print(col(GREY, "• " + h))

    if a.up:
        if ok_services:
            print()
            bring_up(ok_services, parsers)
        else:
            print(col(RED, "Нет рабочих нод — запускать нечего."))
    return 0 if summary["FAIL"] == 0 and summary["XBLOCK"] == 0 else 1


sys.exit(main())
PYEOF
