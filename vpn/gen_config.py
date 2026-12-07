#!/usr/bin/env python3
"""
Генерирует конфиг mihomo из одной vless:// ссылки аккаунта.

Ссылка берётся из файла (VLESS_FILE) по ключу ACCOUNT (например account_1),
либо напрямую из переменной VLESS_URL.
"""
import os
import sys
import yaml
from urllib.parse import urlparse, parse_qs, unquote

VLESS_FILE = os.environ.get("VLESS_FILE", "/vpn_src/vless.conf")
ACCOUNT    = os.environ.get("ACCOUNT", "").strip()
VLESS_URL  = os.environ.get("VLESS_URL", "").strip()
H_PORT     = int(os.environ.get("HTTP_PORT",  "7890"))
S_PORT     = int(os.environ.get("SOCKS_PORT", "7891"))
A_PORT     = int(os.environ.get("API_PORT",   "9090"))


def fail(msg: str):
    print(f"❌ {msg}", flush=True)
    sys.exit(1)


def load_url() -> str:
    if VLESS_URL:
        return VLESS_URL
    if not ACCOUNT:
        fail("Не задан ни ACCOUNT, ни VLESS_URL")
    if not os.path.isfile(VLESS_FILE):
        fail(f"Файл {VLESS_FILE} не найден (смонтируй ./vless.conf)")

    found = {}
    with open(VLESS_FILE, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            # делим только по ПЕРВОМУ '=' — в самой ссылке их много
            key, val = line.split("=", 1)
            found[key.strip()] = val.strip()

    url = found.get(ACCOUNT, "")
    if not url.startswith("vless://"):
        fail(f"В {VLESS_FILE} нет рабочей строки '{ACCOUNT} = vless://...'")
    return url


def build_proxy(url: str) -> dict:
    u = urlparse(url)
    q = {k: v[0] for k, v in parse_qs(u.query, keep_blank_values=True).items()}

    if u.scheme != "vless" or not u.hostname or not u.username:
        fail("Некорректная vless:// ссылка")

    name     = unquote(u.fragment) or f"{ACCOUNT or 'vless'}"
    security = q.get("security", "none")
    net      = q.get("type", "tcp")
    sni      = q.get("sni") or q.get("host") or ""
    host     = q.get("host", "")
    path     = unquote(q.get("path", "/")) or "/"

    p = {
        "name":   name,
        "type":   "vless",
        "server": u.hostname,
        "port":   u.port or 443,
        "uuid":   u.username,
        "udp":    True,
    }

    if q.get("flow"):
        p["flow"] = q["flow"]

    # ── TLS / REALITY ──────────────────────────────────────────
    if security in ("tls", "reality"):
        p["tls"] = True
        if sni:
            p["servername"] = sni
        if q.get("fp"):
            p["client-fingerprint"] = q["fp"]
        if q.get("alpn"):
            p["alpn"] = q["alpn"].split(",")
        if q.get("allowInsecure") in ("1", "true"):
            p["skip-cert-verify"] = True
    if security == "reality":
        p["reality-opts"] = {
            "public-key": q.get("pbk", ""),
            "short-id":   q.get("sid", ""),
        }

    # ── Транспорт ──────────────────────────────────────────────
    if net == "ws":
        p["network"] = "ws"
        p["ws-opts"] = {"path": path}
        if host:
            p["ws-opts"]["headers"] = {"Host": host}
    elif net == "httpupgrade":
        # В mihomo httpupgrade = ws + флаг v2ray-http-upgrade
        p["network"] = "ws"
        p["ws-opts"] = {"path": path, "v2ray-http-upgrade": True}
        if host:
            p["ws-opts"]["headers"] = {"Host": host}
    elif net == "grpc":
        p["network"] = "grpc"
        p["grpc-opts"] = {"grpc-service-name": q.get("serviceName", "")}
    elif net == "tcp":
        p["network"] = "tcp"
    else:
        fail(f"Транспорт type={net} не поддерживается")

    return p


def main():
    print(f"🔑 Аккаунт: {ACCOUNT or '(VLESS_URL)'}", flush=True)
    proxy = build_proxy(load_url())
    print(f"🎯 {proxy['name']} → {proxy['server']}:{proxy['port']} "
          f"[{proxy.get('network')}{'+tls' if proxy.get('tls') else ''}]", flush=True)

    config = {
        "port":                H_PORT,
        "socks-port":          S_PORT,
        "allow-lan":           True,
        "mode":                "global",
        "log-level":           "info",
        "external-controller": f"0.0.0.0:{A_PORT}",
        "secret":              "",
        "ipv6":                False,
        "proxies":             [proxy],
        "proxy-groups": [{
            "name":    "GLOBAL",
            "type":    "select",
            "proxies": [proxy["name"]],
        }],
        "rules": ["MATCH,GLOBAL"],
    }

    with open("/vpn/config.yaml", "w", encoding="utf-8") as f:
        yaml.dump(config, f, allow_unicode=True, default_flow_style=False)
    print("💾 Конфиг сохранён", flush=True)


if __name__ == "__main__":
    main()
