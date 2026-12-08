#!/usr/bin/env python3
"""
hub.py — один контейнер = один mihomo на сотни нод из подписки.

  1. качает подписку (SUBSCRIPTION_URL, base64-список vless:// и hysteria2://), кэширует в /state;
  2. каждой ноде даёт СВОЙ порт (mixed http+socks) LISTEN_BASE+N — трафик на этот порт всегда идёт
     через эту ноду. Порт закрепляется за нодой навсегда (/state/ports.json), даже если порядок в подписке
     поменялся или часть нод пропала;
  3. HTTP API на :9099 — /health, /nodes, /resolve?q=…, /check?q=…, /exit?q=… (парсер привязывается через /resolve);
  4. раз в SUB_REFRESH_SEC перечитывает подписку и горячо перезагружает mihomo, если набор нод изменился.
"""
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import yaml

from subparse import parse_subscription

SUB_URL     = os.getenv("SUBSCRIPTION_URL", "").strip()
SUB_FILE    = os.getenv("SUB_FILE", "").strip()                 # для проверок без сети
SUB_PROXY   = os.getenv("SUB_PROXY", "").strip()
# Многие панели отдают Clash-yaml, если видят «clash» в User-Agent; нам нужен обычный base64-список
SUB_UA      = os.getenv("SUB_UA", "v2rayN/6.45")
REFRESH_SEC = int(os.getenv("SUB_REFRESH_SEC", "21600"))
BASE_PORT   = int(os.getenv("LISTEN_BASE", "20000"))
MAX_NODES   = int(os.getenv("MAX_NODES", "0"))                   # 0 — без ограничения
STATE_DIR   = os.getenv("STATE_DIR", "/state")
API_PORT    = int(os.getenv("API_PORT", "9099"))
MIHOMO_API  = "127.0.0.1:9090"
HOME        = "/hub"
CONFIG      = f"{HOME}/config.yaml"
CHECK_URL   = os.getenv("CHECK_URL", "https://x.com")

lock   = threading.Lock()
nodes  = []            # [{idx, port, key, name, type, server, sport}]
mihomo = None


def log(msg: str):
    print(f"[hub] {msg}", flush=True)


# ── подписка ──────────────────────────────────────────────────────────────
def fetch_subscription() -> bytes:
    cache = os.path.join(STATE_DIR, "last_sub.txt")
    try:
        if SUB_FILE:
            return open(SUB_FILE, "rb").read()
        if not SUB_URL:
            raise RuntimeError("не задан SUBSCRIPTION_URL")
        handlers = [urllib.request.ProxyHandler({"http": SUB_PROXY, "https": SUB_PROXY})] if SUB_PROXY else []
        req = urllib.request.Request(SUB_URL, headers={"User-Agent": SUB_UA})
        data = urllib.request.build_opener(*handlers).open(req, timeout=40).read()
        if not data.strip():
            raise RuntimeError("подписка пустая")
        with open(cache, "wb") as f:
            f.write(data)
        return data
    except Exception as e:
        if os.path.isfile(cache):
            log(f"⚠️ подписку скачать не удалось ({e}) — беру сохранённую копию")
            return open(cache, "rb").read()
        raise


# ── порты нод ─────────────────────────────────────────────────────────────
def allocate_ports(keys: list) -> dict:
    path = os.path.join(STATE_DIR, "ports.json")
    try:
        ports = json.load(open(path))
    except Exception:
        ports = {}
    used = set(ports.values())
    nxt = BASE_PORT
    for k in keys:
        if k in ports:
            continue
        while nxt in used:
            nxt += 1
        ports[k] = nxt
        used.add(nxt)
    tmp = path + ".tmp"
    json.dump(ports, open(tmp, "w"), indent=0)
    os.replace(tmp, path)
    return ports


def load_bad() -> dict:
    try:
        return json.load(open(os.path.join(STATE_DIR, "bad_nodes.json")))
    except Exception:
        return {}


def save_bad(bad: dict):
    json.dump(bad, open(os.path.join(STATE_DIR, "bad_nodes.json"), "w"), ensure_ascii=False, indent=0)


def build(proxies: list) -> tuple:
    """→ (yaml-конфиг, список нод для API)."""
    ports = allocate_ports([p["_key"] for p in proxies])
    names, mproxies, listeners, info = set(), [], [], []
    for p in sorted(proxies, key=lambda x: ports[x["_key"]]):
        key, port = p["_key"], ports[p["_key"]]
        name = p["name"]
        if name in names:
            name = f"{name} #{key[:4]}"
        names.add(name)
        mp = {k: v for k, v in p.items() if not k.startswith("_")}
        mp["name"] = name
        mproxies.append(mp)
        listeners.append({"name": f"in-{port}", "type": "mixed", "port": port,
                          "listen": "0.0.0.0", "udp": True, "proxy": name})
        info.append({"idx": port - BASE_PORT + 1, "port": port, "key": key, "name": name,
                     "type": p["type"], "server": p["server"], "sport": p["port"]})
    cfg = {
        "mode": "rule", "log-level": "warning", "ipv6": False, "allow-lan": True,
        "external-controller": MIHOMO_API, "secret": "",
        "proxies": mproxies, "listeners": listeners, "rules": ["MATCH,DIRECT"],
    }
    return cfg, info


# ── mihomo ────────────────────────────────────────────────────────────────
def write_config(cfg: dict, path: str):
    with open(path, "w", encoding="utf-8") as f:
        yaml.dump(cfg, f, allow_unicode=True, default_flow_style=False, sort_keys=False)


def validate(path: str) -> str:
    r = subprocess.run(["mihomo", "-t", "-d", HOME, "-f", path], capture_output=True, text=True)
    return "" if r.returncode == 0 else (r.stdout + r.stderr)[-800:]


def prune_invalid(cfg: dict, info: list, path: str) -> tuple:
    """mihomo отвергает ВЕСЬ конфиг из-за одной кривой ноды («proxy 3: invalid REALITY public key»).
    Проверяем, выкидываем названную ноду вместе с её портом и повторяем. → (ошибка | "", [выброшенные])."""
    dropped = []
    for _ in range(200):
        write_config(cfg, path)
        err = validate(path)
        m = re.search(r"proxy (\d+):\s*(.+)", err)
        if not err or not m:
            return err, dropped
        i = int(m.group(1))
        if i >= len(cfg["proxies"]):
            return err, dropped
        bad = cfg["proxies"].pop(i)
        cfg["listeners"] = [l for l in cfg["listeners"] if l["proxy"] != bad["name"]]
        key = next((n["key"] for n in info if n["name"] == bad["name"]), "")
        info[:] = [n for n in info if n["name"] != bad["name"]]
        dropped.append((bad["name"], m.group(2).strip().strip(chr(34))[:100], key))
    return "слишком много битых нод", dropped


def start_mihomo():
    global mihomo
    mihomo = subprocess.Popen(["mihomo", "-d", HOME, "-f", CONFIG])
    for _ in range(60):
        try:
            urllib.request.urlopen(f"http://{MIHOMO_API}/version", timeout=1)
            return
        except Exception:
            time.sleep(0.5)
    raise RuntimeError("mihomo не поднялся за 30 с")


def reload_mihomo():
    body = json.dumps({"path": CONFIG}).encode()
    req = urllib.request.Request(f"http://{MIHOMO_API}/configs?force=true", data=body, method="PUT",
                                 headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=30)
    except Exception as e:
        log(f"⚠️ горячая перезагрузка не удалась ({e}) — перезапускаю mihomo")
        mihomo.terminate()
        mihomo.wait(10)
        start_mihomo()


def apply_subscription(first: bool) -> bool:
    """Скачать подписку → собрать конфиг → (пере)запустить mihomo. False — ничего не поменялось/ошибка."""
    global nodes
    raw = fetch_subscription()
    proxies, skipped = parse_subscription(raw)
    if not proxies and not skipped:
        head = raw[:160].decode("utf-8", errors="replace").replace("\n", " ⏎ ")
        log(f"❌ подписка получена ({len(raw)} байт), но нод в ней не нашлось. Начало ответа: {head!r}")
        log("   подсказка: если там HTML/«Just a moment» — сайт подписки режет IP сервера (задай SUB_PROXY); "
            "если JSON или yaml без vless/hysteria2 — проверь ссылку; можно сменить SUB_UA")
    bad_keys = load_bad()
    proxies = [p for p in proxies if p["_key"] not in bad_keys]      # известные битые не проверяем заново
    if MAX_NODES:
        proxies = proxies[:MAX_NODES]
    if not proxies:
        raise RuntimeError("в подписке нет ни одной подходящей ноды (vless/hysteria2)")
    reasons = {}
    for why, _ in skipped:
        reasons[why] = reasons.get(why, 0) + 1
    log(f"подписка: нод {len(proxies)}, пропущено {len(skipped)}"
        + (f" {reasons}" if reasons else ""))

    cfg, info = build(proxies)
    tmp = f"{HOME}/config.new.yaml"
    err, dropped = prune_invalid(cfg, info, tmp)
    for name, why, key in dropped:
        log(f"⚠️ нода «{name}» выброшена: {why}")
        bad_keys[key] = why
    if dropped:
        save_bad(bad_keys)
    if dropped:
        log(f"выброшено битых нод: {len(dropped)}; остаётся {len(info)}")
    if err or not info:
        if first:
            raise RuntimeError(f"mihomo не принял конфиг:\n{err}")
        log(f"❌ новый конфиг невалиден, оставляю прежний:\n{err}")
        return False
    digest_new = hashlib.sha1(json.dumps(cfg, sort_keys=True).encode()).hexdigest()
    if not first and digest_new == getattr(apply_subscription, "digest", None):
        with lock:
            nodes = info
        return False
    os.replace(tmp, CONFIG)
    apply_subscription.digest = digest_new
    with lock:
        nodes = info
    if first:
        start_mihomo()
    else:
        reload_mihomo()
        log("🔄 набор нод изменился — mihomo перезагружен")
    return True


def refresher():
    while True:
        time.sleep(REFRESH_SEC)
        try:
            apply_subscription(first=False)
        except Exception as e:
            log(f"⚠️ обновление подписки: {e}")


# ── поиск ноды ────────────────────────────────────────────────────────────
def resolve(q: str) -> list:
    """q: «20007» / port:20007 → порт; #12 / idx:12 → номер; ip:1.2.3.4 → server; иначе подстрока тега/сервера."""
    q = q.strip()
    with lock:
        snap = list(nodes)
    low = q.lower()
    if low.startswith("port:") or q.isdigit():
        v = int(q.split(":", 1)[-1])
        return [n for n in snap if n["port"] == v]
    if low.startswith("idx:") or q.startswith("#"):
        v = int(q.lstrip("#").split(":", 1)[-1] if low.startswith("idx:") else q[1:])
        return [n for n in snap if n["idx"] == v]
    if low.startswith("ip:") or low.startswith("host:"):
        v = low.split(":", 1)[1]
        return [n for n in snap if n["server"].lower() == v]
    if low.startswith("key:"):
        return [n for n in snap if n["key"] == low[4:]]
    exact = [n for n in snap if n["name"].lower() == low or n["server"].lower() == low]
    return exact or [n for n in snap if low in n["name"].lower()]


def delay(n: dict) -> dict:
    url = (f"http://{MIHOMO_API}/proxies/{urllib.parse.quote(n['name'], safe='')}/delay?"
           + urllib.parse.urlencode({"url": CHECK_URL, "timeout": 8000}))
    try:
        d = json.load(urllib.request.urlopen(url, timeout=12))
        return {"ok": True, "ms": d.get("delay")}
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}


def exit_ip(n: dict) -> dict:
    proxy = f"http://127.0.0.1:{n['port']}"
    op = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    try:
        d = json.load(op.open("http://ip-api.com/json/?fields=status,query,countryCode,isp", timeout=15))
        return {"ok": d.get("status") == "success", "ip": d.get("query"), "cc": d.get("countryCode"), "isp": d.get("isp")}
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}


# ── HTTP API ──────────────────────────────────────────────────────────────
class Api(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code: int, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query).get("q", [""])[0]
        if u.path == "/health":
            alive = mihomo is not None and mihomo.poll() is None
            return self.reply(200 if alive and nodes else 503, {"mihomo": alive, "nodes": len(nodes)})
        if u.path == "/nodes":
            with lock:
                snap = list(nodes)
            if q:
                snap = [n for n in snap if q.lower() in f"{n['name']} {n['server']} {n['type']}".lower()]
            return self.reply(200, snap)
        if u.path in ("/resolve", "/check", "/exit"):
            if not q:
                return self.reply(400, {"error": "нужен параметр q"})
            try:
                found = resolve(q)
            except ValueError:
                return self.reply(400, {"error": f"не понял запрос «{q}»"})
            if not found:
                return self.reply(404, {"error": f"нода «{q}» не найдена"})
            if len(found) > 1 and u.path == "/resolve":
                return self.reply(409, {"error": f"«{q}» подходит {len(found)} нодам — уточни (port:/#N/ip:)",
                                        "matches": [f"{n['port']} {n['name']}" for n in found[:10]]})
            n = found[0]
            if u.path == "/resolve":
                return self.reply(200, n)
            return self.reply(200, {**n, **(delay(n) if u.path == "/check" else exit_ip(n))})
        self.reply(404, {"error": "unknown path"})


def shutdown(*_):
    if mihomo and mihomo.poll() is None:
        mihomo.terminate()
    sys.exit(0)


def main():
    os.makedirs(STATE_DIR, exist_ok=True)
    os.makedirs(HOME, exist_ok=True)
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    apply_subscription(first=True)
    threading.Thread(target=refresher, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", API_PORT), Api)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log(f"✅ готово: {len(nodes)} нод, порты {BASE_PORT}…{BASE_PORT + len(nodes) - 1}+, API :{API_PORT}")
    while True:
        if mihomo.poll() is not None:
            log("❌ mihomo завершился — выходим, docker перезапустит контейнер")
            sys.exit(1)
        time.sleep(3)


if __name__ == "__main__":
    main()
