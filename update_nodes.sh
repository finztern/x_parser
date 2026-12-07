#!/usr/bin/env bash
# Автообновление ссылок нод из подписки: каждый аккаунт остаётся на СВОЕЙ ноде (ключ — тег после «#», например #de2.trust.zone).
# Меняется всё, что перед тегом (UUID, адрес, SNI, host, параметры); тег и аккаунт остаются прежними.
#
#   ./update_nodes.sh                  — обновить vless.conf и перезапустить затронутые ноды и их парсеры
#   ./update_nodes.sh --dry-run        — только показать, что изменится (ничего не пишет и не перезапускает)
#   ./update_nodes.sh --no-restart     — обновить vless.conf, но контейнеры не трогать
#   ./update_nodes.sh --quiet          — для cron: печатает только если что-то изменилось или была ошибка
#   ./update_nodes.sh --derive         — для тегов, которых НЕТ в подписке, собрать ссылку по шаблону подписки
#   ./update_nodes.sh --batch 6        — сколько нод перезапускать одновременно (по умолчанию 4)
#   ./update_nodes.sh --url 'https://…' (иначе берётся SUBSCRIPTION_URL из .env или окружения)
#   ./update_nodes.sh --proxy http://127.0.0.1:10000   — скачать подписку через прокси (если сайт блокирует IP сервера)
#   ./update_nodes.sh --no-validate    — не проверять доступность новых серверов перед применением
set -euo pipefail
cd "$(dirname "$0")"
command -v python3 >/dev/null 2>&1 || { echo "❌ нужен python3: sudo apt install -y python3" >&2; exit 1; }
exec python3 - "$@" <<'PYEOF'
import argparse
import base64
import fcntl
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.request
from urllib.parse import urlsplit, parse_qs, unquote, quote

VLESS, COMPOSE, ENVF = "vless.conf", "docker-compose.yml", ".env"
ACC_RE = re.compile(r"^(\s*(account_\d+)\s*=\s*)(vless://\S+)(.*)$")
COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
ARGS = None
BUF = []
IMPORTANT = False


def col(n, s):
    return "\x1b[38;5;%dm%s\x1b[0m" % (n, s) if COLOR else str(s)


def say(msg="", important=False):
    """Печать; в --quiet копим и печатаем в конце, только если было что-то важное."""
    global IMPORTANT
    IMPORTANT = IMPORTANT or important
    stamp = "[%s] " % time.strftime("%Y-%m-%d %H:%M:%S") if ARGS.quiet else ""
    if ARGS.quiet:
        BUF.append(stamp + msg)
    else:
        print(msg, flush=True)


def finish(code):
    if ARGS.quiet and (IMPORTANT or code):
        print("\n".join(BUF), flush=True)
    sys.exit(code)


# ───────────────────────── .env / подписка ─────────────────────────
def load_env():
    env = {}
    try:
        for line in open(ENVF, encoding="utf-8", errors="replace"):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.replace("export ", "").strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            else:
                v = re.split(r"\s+#", v, maxsplit=1)[0].strip()    # комментарий — только « #»
            env[k] = v
    except OSError:
        pass
    return env


def fetch(url, proxy):
    handlers = [urllib.request.ProxyHandler({"http": proxy, "https": proxy})] if proxy else []
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) nodes-updater/1.0", "Accept": "*/*"})
    last = None
    for attempt in range(3):
        try:
            with opener.open(req, timeout=25) as r:
                return r.read(3_000_000).decode("utf-8", "replace")
        except Exception as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError("не удалось скачать подписку: %s" % last)


def sub_links(text):
    t = text.strip()
    if "vless://" not in t:                                   # подписка может быть в base64
        try:
            t = base64.b64decode(t + "=" * (-len(t) % 4), altchars=b"-_").decode("utf-8", "replace")
        except Exception:
            t = ""
    return re.findall(r"vless://\S+", t)


def parse(link):
    try:
        u = urlsplit(link)
        q = {k: v[0] for k, v in parse_qs(u.query, keep_blank_values=True).items()}
        return {"raw": link, "uuid": u.username or "", "host": u.hostname or "", "port": u.port or 443,
                "sni": q.get("sni") or q.get("host") or u.hostname or "", "path": unquote(q.get("path", "")),
                "q": q, "tag": unquote(u.fragment).strip()}
    except ValueError:
        return None


def link_ok(p):
    return bool(p and re.fullmatch(r"[0-9a-fA-F-]{36}", p["uuid"]) and p["host"] and 0 < p["port"] < 65536
                and p["tag"] and p["q"].get("security") is not None and p["q"].get("type") is not None)


def describe_change(old, new):
    parts = []
    for k, name in (("uuid", "uuid"), ("host", "адрес"), ("port", "порт"), ("sni", "sni"), ("path", "path")):
        if old[k] != new[k]:
            fmt = (lambda v: str(v)[:8] + "…") if k == "uuid" else (lambda v: str(v))
            parts.append("%s %s→%s" % (name, fmt(old[k]), fmt(new[k])))
    other = [k for k in set(old["q"]) | set(new["q"]) if old["q"].get(k) != new["q"].get(k)
             and k not in ("sni", "host", "path")]
    if other:
        parts.append("параметры: " + ",".join(sorted(other)))
    return "; ".join(parts) or "текст ссылки"


# ───────────────────────── шаблон (--derive) ─────────────────────────
def build_template(subs):
    """Единый шаблон ссылки из подписки: всё одинаково, кроме path и тега. None — если закономерности нет."""
    masks, suffixes = set(), set()
    for p in subs:
        masks.add(re.sub(r"([?&]path=)[^&]*", r"\1{PATH}", p["raw"].partition("#")[0]))
        m = re.match(r"^(.+?)(\.[^.]+\.[^.]+)$", p["tag"])
        if not m or p["path"] != "/" + m.group(1) + "/":
            return None
        suffixes.add(m.group(2))
    if len(masks) != 1 or len(suffixes) != 1:
        return None
    return masks.pop(), suffixes.pop()


# ───────────────────────── проверка доступности ─────────────────────────
def reachable(host, port, sni, timeout=6):
    try:
        s = socket.create_connection((host, port), timeout=timeout)
    except OSError as e:
        return False, "TCP: %s" % (getattr(e, "strerror", None) or e)
    try:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        s.settimeout(timeout)
        with ctx.wrap_socket(s, server_hostname=sni):
            return True, ""
    except (ssl.SSLError, OSError) as e:
        return False, "TLS: %s" % (getattr(e, "reason", None) or e)


# ───────────────────────── compose / docker ─────────────────────────
def parse_compose():
    vpn, parsers, cur = {}, {}, None          # vpn_service -> account ; parser_idx -> vpn_service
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


def dc(*args, timeout=400):
    return subprocess.run(["docker", "compose", *args], capture_output=True, text=True, timeout=timeout)


def health(svc):
    p = subprocess.run(["docker", "inspect", "-f", "{{.State.Health.Status}}", svc], capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 else "missing"


def wait_healthy(svcs, timeout=150):
    end, state = time.time() + timeout, {s: "starting" for s in svcs}
    while time.time() < end and any(v not in ("healthy", "unhealthy", "missing") for v in state.values()):
        for s in svcs:
            if state[s] not in ("healthy", "unhealthy", "missing"):
                state[s] = health(s)
        time.sleep(3)
    return {s: state[s] == "healthy" for s in svcs}


def restart_nodes(changed_accounts, batch):
    vpn, parsers = parse_compose()
    affected = [s for s, a in vpn.items() if a in changed_accounts]
    no_service = sorted(a for a in changed_accounts if a not in vpn.values())
    if no_service:
        head = ", ".join(no_service[:5]) + (" … (+%d)" % (len(no_service) - 5) if len(no_service) > 5 else "")
        say("ℹ️  %d обновлённых аккаунтов не привязаны к сервису в docker-compose.yml (перезапускать нечего): %s"
            % (len(no_service), head))
    if not affected:
        return True
    say("Перезапуск: %d нод и их парсеров (пачками по %d)…" % (len(affected), batch), True)
    all_ok = True
    for i in range(0, len(affected), batch):
        chunk = affected[i:i + batch]
        r = dc("up", "-d", "--force-recreate", "--no-deps", *chunk)
        if r.returncode != 0:
            say(col(196, "  ✗ docker compose up (ноды %s): %s" % (",".join(chunk), (r.stderr or r.stdout).strip()[-300:])), True)
            all_ok = False
            continue
        st = wait_healthy(chunk)
        good = [s for s in chunk if st[s]]
        bad = [s for s in chunk if not st[s]]
        pars = ["parser_%d" % n for n, v in sorted(parsers.items()) if v in good]
        if pars:
            r = dc("up", "-d", "--force-recreate", "--no-deps", *pars)
            if r.returncode != 0:
                say(col(196, "  ✗ парсеры: %s" % (r.stderr or r.stdout).strip()[-300:]), True)
                all_ok = False
        for s in good:
            say("  ✓ %s здоров, парсер перезапущен" % s, True)
        for s in bad:
            all_ok = False
            say(col(196, "  ✗ %s НЕ стал здоровым за 150 с — парсер этой ноды не перезапущен. "
                         "Диагностика: ./diag_net.sh %s" % (s, vpn[s])), True)
    return all_ok


# ───────────────────────── основной сценарий ─────────────────────────
def main():
    global ARGS
    ap = argparse.ArgumentParser(description="Автообновление нод из подписки")
    ap.add_argument("--url", default="")
    ap.add_argument("--proxy", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-restart", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--derive", action="store_true")
    ap.add_argument("--no-validate", action="store_true")
    ap.add_argument("--batch", type=int, default=4)
    ap.add_argument("-v", "--verbose", action="store_true")
    ARGS = ap.parse_args()

    if not os.path.exists(VLESS):
        say("❌ нет файла vless.conf (запускай из папки проекта)", True); finish(1)
    lock = open(".update_nodes.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        say("уже выполняется другой запуск — пропускаю"); finish(0)

    env = load_env()
    url = ARGS.url or os.environ.get("SUBSCRIPTION_URL") or env.get("SUBSCRIPTION_URL", "")
    proxy = ARGS.proxy or os.environ.get("SUB_PROXY") or env.get("SUB_PROXY", "")
    if not url:
        say("❌ не задан адрес подписки: добавь в .env строку SUBSCRIPTION_URL='https://…' или передай --url", True); finish(1)

    # 1. подписка
    try:
        text = fetch(url, proxy)
    except RuntimeError as e:
        say(col(196, "❌ %s" % e), True); finish(1)
    links = sub_links(text)
    subs, seen = [], {}
    for l in links:
        p = parse(l)
        if not link_ok(p):
            say("⚠️  пропускаю некорректную ссылку из подписки: %s…" % l[:60], True)
            continue
        key = p["tag"].lower()
        if key in seen:
            continue
        seen[key] = p
        subs.append(p)
    if not subs:
        say(col(196, "❌ подписка не вернула ни одной рабочей vless-ссылки (ответ: %r) — ничего не меняю" % text[:80]), True)
        finish(1)

    # 2. аккаунты из vless.conf
    with open(VLESS, encoding="utf-8", newline="") as f:
        lines = f.read().splitlines(keepends=True)
    accounts = []
    for i, line in enumerate(lines):
        m = ACC_RE.match(line.rstrip("\r\n"))
        if m:
            old = parse(m.group(3))
            accounts.append({"i": i, "key": m.group(2), "prefix": m.group(1), "old_raw": m.group(3), "tail": m.group(4),
                             "old": old, "tag": (old or {}).get("tag", "").lower(), "status": "", "new": None})
    if not accounts:
        say("❌ в vless.conf не нашёл строк вида 'account_N = vless://…'", True); finish(1)

    template = build_template(subs) if ARGS.derive else None
    if ARGS.derive and not template:
        say("⚠️  --derive: в подписке нет единого шаблона (path ≠ тег или разные параметры) — недостающие не выводим", True)

    # 3. план
    for a in accounts:
        if not a["old"] or not a["tag"]:
            a["status"] = "bad-old"
            continue
        sub = seen.get(a["tag"])
        if sub:
            a["new"] = sub
            a["status"] = "unchanged" if sub["raw"] == a["old_raw"] else "exact"
        elif template:
            base, suffix = template
            m = re.match(r"^(.+?)(\.[^.]+\.[^.]+)$", a["tag"])
            if m and m.group(2) == suffix.lower():
                frag = a["old_raw"].partition("#")[2]
                raw = base.replace("{PATH}", quote("/" + m.group(1) + "/", safe="")) + "#" + frag
                p = parse(raw)
                if link_ok(p):
                    a["new"], a["status"] = p, ("unchanged" if raw == a["old_raw"] else "derived")
                else:
                    a["status"] = "missing"
            else:
                a["status"] = "missing"
        else:
            a["status"] = "missing"

    # 4. проверка доступности новых серверов
    todo = [a for a in accounts if a["status"] in ("exact", "derived")]
    if todo and not ARGS.no_validate:
        cache = {}
        for a in todo:
            ep = (a["new"]["host"], a["new"]["port"], a["new"]["sni"])
            if ep not in cache:
                cache[ep] = reachable(*ep)
        if not any(ok for ok, _ in cache.values()):
            why = "; ".join(sorted({"%s:%s — %s" % (h, p, r) for (h, p, _), (_, r) in cache.items()}))[:300]
            say(col(196, "❌ новые серверы недоступны с этого сервера (%s) — ничего не применяю. "
                         "Для принудительного применения: --no-validate" % why), True)
            finish(1)
        for a in todo:
            ok, why = cache[(a["new"]["host"], a["new"]["port"], a["new"]["sni"])]
            if not ok:
                a["status"], a["why"] = "unreachable", why
        todo = [a for a in todo if a["status"] in ("exact", "derived")]

    # 5. отчёт
    cnt = {}
    for a in accounts:
        cnt[a["status"]] = cnt.get(a["status"], 0) + 1
    unused = sorted(t for t in seen if t not in {a["tag"] for a in accounts})
    say("Подписка: %d нод · в vless.conf: %d аккаунтов" % (len(subs), len(accounts)), bool(todo))
    say("  без изменений: %d · обновить: %d%s · нет в подписке: %d · недоступны: %d" % (
        cnt.get("unchanged", 0), len(todo), (" (из них по шаблону %d)" % cnt.get("derived", 0)) if cnt.get("derived") else "",
        cnt.get("missing", 0), cnt.get("unreachable", 0)), bool(todo))
    shown = 0
    for a in todo:
        if shown < 40 or ARGS.verbose:
            say("  %s  %-18s %s%s" % (a["key"], a["tag"], describe_change(a["old"], a["new"]),
                                     col(244, "  [по шаблону]") if a["status"] == "derived" else ""), True)
            shown += 1
    if len(todo) > shown:
        say("  … и ещё %d (-v — показать все)" % (len(todo) - shown), True)
    for a in accounts:
        if a["status"] == "missing":
            say(col(220, "  ⚠ %s [%s] — тега нет в подписке, ссылка не тронута" % (a["key"], a["tag"] or "без тега")), True)
        elif a["status"] == "unreachable":
            say(col(220, "  ⚠ %s [%s] — новый сервер недоступен (%s), ссылка не тронута" % (a["key"], a["tag"], a.get("why"))), True)
        elif a["status"] == "bad-old":
            say(col(220, "  ⚠ %s — текущая ссылка не разбирается, не тронута" % a["key"]), True)
    if ARGS.verbose and unused:
        say(col(244, "  в подписке есть теги без аккаунтов: " + ", ".join(unused)))

    if not todo:
        say(col(46, "✓ Все ссылки актуальны." if not cnt.get("missing") and not cnt.get("unreachable") else "Обновлять нечего."))
        finish(0)
    if ARGS.dry_run:
        say(col(244, "(dry-run: ничего не записано и не перезапущено)"), True)
        finish(0)

    # 6. запись vless.conf (с бэкапом, атомарно)
    for a in todo:
        lines[a["i"]] = a["prefix"] + a["new"]["raw"] + a["tail"] + ("\r\n" if lines[a["i"]].endswith("\r\n") else "\n" if lines[a["i"]].endswith("\n") else "")
    bak = "%s.bak-%s" % (VLESS, time.strftime("%Y%m%d-%H%M%S"))
    shutil.copy2(VLESS, bak)
    tmp = VLESS + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write("".join(lines))
        f.flush()
        os.fsync(f.fileno())
    shutil.copymode(VLESS, tmp)
    os.replace(tmp, VLESS)
    baks = sorted(p for p in os.listdir(".") if p.startswith(VLESS + ".bak-"))
    for old_b in baks[:-10]:
        os.remove(old_b)
    say(col(46, "✓ vless.conf обновлён (%d ссылок), бэкап: %s" % (len(todo), bak)), True)

    # 7. перезапуск
    if ARGS.no_restart:
        say("Перезапуск пропущен (--no-restart). Применить вручную: docker compose up -d --force-recreate <vpn_… parser_…>", True)
        finish(0)
    ok = restart_nodes({a["key"] for a in todo}, max(1, ARGS.batch))
    finish(0 if ok else 2)


main()
PYEOF
