#!/usr/bin/env bash
# Диагностика: почему контейнер vpn_* не может подключиться к серверу ноды.
# Проверяет ОДИН И ТОТ ЖЕ адрес из четырёх мест и сразу говорит, где обрыв.
#   ./diag_net.sh                       — адрес берёт из vless.conf (account_1)
#   ./diag_net.sh account_5             — другой аккаунт
#   ./diag_net.sh 203.0.113.10 443 my.sni.example   — вручную: хост порт sni
set -uo pipefail
cd "$(dirname "$0")"
command -v python3 >/dev/null 2>&1 || { echo "❌ нужен python3: sudo apt install -y python3" >&2; exit 1; }
exec python3 - "$@" <<'PYEOF'
import glob
import json
import os
import re
import subprocess
import sys
import time
from urllib.parse import urlparse, parse_qs

COLOR = sys.stdout.isatty()
def c(n, s): return "\x1b[38;5;%dm%s\x1b[0m" % (n, s) if COLOR else s
G, R, Y, D, B = 46, 196, 220, 244, 51

PROBE = r'''
import socket, ssl, sys, time
h, p, sni = sys.argv[1], int(sys.argv[2]), sys.argv[3]
t = time.time()
try:
    s = socket.create_connection((h, p), timeout=6)
except Exception as e:
    print("TCP_FAIL %s %s" % (type(e).__name__, e)); sys.exit(0)
tcp = int((time.time() - t) * 1000)
try:
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    s.settimeout(8); t2 = time.time()
    with ctx.wrap_socket(s, server_hostname=sni) as w:
        print("OK tcp=%dms tls=%dms %s" % (tcp, int((time.time() - t2) * 1000), w.version()))
except Exception as e:
    print("TLS_FAIL tcp=%dms %s %s" % (tcp, type(e).__name__, e))
'''


def target():
    a = sys.argv[1:]
    if len(a) >= 3 and a[1].isdigit():
        return a[0], int(a[1]), a[2], "вручную"
    key = a[0] if a else "account_1"
    url = ""
    try:
        for line in open("vless.conf", encoding="utf-8", errors="replace"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                if k.strip() == key:
                    url = v.strip()
    except OSError:
        pass
    if not url.startswith("vless://"):
        print("❌ в vless.conf нет строки '%s = vless://...'" % key); sys.exit(2)
    u = urlparse(url); q = {k: v[0] for k, v in parse_qs(u.query, keep_blank_values=True).items()}
    return u.hostname, u.port or 443, (q.get("sni") or q.get("host") or u.hostname), "%s (%s/%s)" % (key, q.get("type", "tcp"), q.get("security", "none"))


def run(cmd, timeout=40):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return (p.stdout + p.stderr).strip().splitlines()[-1] if (p.stdout + p.stderr).strip() else "(пусто, код %d)" % p.returncode
    except subprocess.TimeoutExpired:
        return "TIMEOUT (команда не ответила за %dс)" % timeout
    except FileNotFoundError:
        return "SKIP (нет команды %s)" % cmd[0]


def show(name, res):
    col = G if res.startswith("OK") else (D if res.startswith("SKIP") else R)
    print("  %-34s %s" % (name, c(col, res)))


host, port, sni, label = target()
print(c(B, "Диагностика сети до ноды: %s:%d  sni=%s  [%s]" % (host, port, sni, label)))
print()
print(c(D, "1) Достижимость сервера ноды из разных мест (TCP + TLS-рукопожатие):"))
res = {}
res["host"] = run([sys.executable, "-c", PROBE, host, str(port), sni]); show("с самого VPS (хост)", res["host"])
img = "python:3.11-slim"
have_img = subprocess.run(["docker", "image", "inspect", img], capture_output=True).returncode == 0 if subprocess.run(["which", "docker"], capture_output=True).returncode == 0 else False
if have_img:
    res["bridge"] = run(["docker", "run", "--rm", "--pull", "never", img, "python3", "-c", PROBE, host, str(port), sni]); show("контейнер, обычная сеть docker", res["bridge"])
    res["hostnet"] = run(["docker", "run", "--rm", "--pull", "never", "--network", "host", img, "python3", "-c", PROBE, host, str(port), sni]); show("контейнер, network=host", res["hostnet"])
else:
    print("  " + c(D, "(образ %s не найден локально — тесты из контейнеров пропущены)" % img))
def _running(name):
    try:
        return subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", name],
                              capture_output=True, text=True).stdout.strip() == "true"
    except FileNotFoundError:
        return False


if _running("vpn_france"):
    res["vpn"] = run(["docker", "exec", "vpn_france", "python3", "-c", PROBE, host, str(port), sni]); show("внутри vpn_france (его сеть)", res["vpn"])

print()
print(c(D, "2) Сеть и файрвол:"))
mtus = []
for p in sorted(glob.glob("/sys/class/net/*/mtu")):
    n = p.split("/")[4]
    if n == "lo" or n.startswith("veth"):
        continue
    try:
        mtus.append("%s=%s" % (n, open(p).read().strip()))
    except OSError:
        pass
print("  MTU интерфейсов:", " ".join(mtus[:8]))
try:
    print("  ip_forward:", open("/proc/sys/net/ipv4/ip_forward").read().strip(), "(должно быть 1)")
except OSError:
    pass
try:
    for l in open("/etc/default/ufw"):
        if l.startswith("DEFAULT_FORWARD_POLICY"):
            print("  ufw", l.strip())
except OSError:
    print("  ufw не установлен")
ufw = run(["sudo", "-n", "ufw", "status"], 8)
print("  ufw status:", ufw if not ufw.startswith("SKIP") else "нужен sudo")
net = run(["docker", "inspect", "-f", "{{.HostConfig.NetworkMode}}", "reddit_scraper_mihomo"], 8)
print("  у reddit_scraper_mihomo сеть:", net)
png = run(["ping", "-M", "do", "-s", "1372", "-c", "2", "-W", "2", host], 10)
print("  ping с DF (1400 байт):", png)

print()
print(c(Y, "Вывод:"))
ok = lambda k: res.get(k, "").startswith("OK")
if not ok("host"):
    print(c(R, "  ✗ Сервер ноды недоступен даже с самого VPS (%s)." % res["host"]))
    print("    Дело не в Docker: либо нода блокирует/не пускает IP этого VPS, либо порт закрыт файрволом VPS/хостера,")
    print("    либо ссылка протухла. Проверь эту же ссылку с другого места и у владельца ноды.")
elif have_img and ok("hostnet") and not ok("bridge"):
    print(c(R, "  ✗ С хоста и из network=host работает, из обычной docker-сети — нет."))
    print("    Это сеть/файрвол Docker (чаще всего ufw: DEFAULT_FORWARD_POLICY=DROP). Проверь:")
    print("      sudo ufw disable   # временно, и повтори ./diag_net.sh и docker compose up -d")
    print("    Если помогло — верни ufw и разреши форвард: DEFAULT_FORWARD_POLICY=\"ACCEPT\" в /etc/default/ufw, sudo ufw reload.")
elif have_img and ok("bridge") and "vpn" in res and not ok("vpn"):
    print(c(R, "  ✗ Обычный контейнер доходит, а vpn_france (своя сеть compose) — нет."))
    print("    Смотри сеть проекта compose: docker network inspect twitter_default | grep -i -E 'subnet|mtu'")
    print("    и конфликт подсетей с сетью VPS; можно задать другую подсеть в docker-compose.yml.")
elif "TLS_FAIL" in res.get("bridge", "") or "TLS_FAIL" in res.get("vpn", ""):
    print(c(R, "  ✗ TCP есть, а TLS из контейнера зависает — типичная проблема MTU (большие пакеты теряются)."))
    print("    Попробуй уменьшить MTU docker: /etc/docker/daemon.json  {\"mtu\": 1400}  и sudo systemctl restart docker")
elif ok("host") and not have_img:
    print(c(Y, "  С хоста нода доступна, но тесты из контейнеров не выполнялись (нет образа %s)." % img))
    print("    Выполни: docker pull %s   и запусти скрипт ещё раз." % img)
elif ok("host") and (ok("bridge") and ok("hostnet")) and ("vpn" not in res or ok("vpn")):
    print(c(G, "  ✓ Сервер ноды доступен отовсюду, включая контейнер vpn. Тогда сеть не причина —"))
    print("    смотри docker logs vpn_france (ошибки протокола/ссылки) и пришли вывод этого скрипта целиком.")
else:
    print(c(Y, "  Картина смешанная — пришли весь вывод этого скрипта, разберу по строкам."))
PYEOF
