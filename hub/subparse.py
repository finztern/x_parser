"""
subparse.py — разбор подписки (base64-список vless:// и hysteria2://) в прокси mihomo.

Ничего не печатает и не завершает процесс: некорректные строки возвращаются как причина пропуска.
"""
import base64
import hashlib
import re
from urllib.parse import parse_qs, unquote, urlparse

SCHEMES = ("vless", "hysteria2", "hy2")


def decode_subscription(raw) -> list:
    """Тело подписки → список строк-ссылок. Понимает base64 (обычный и urlsafe) и открытый текст."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    text = raw.strip()
    if "://" not in text[:300]:                       # не открытый список → base64
        b64 = re.sub(r"\s+", "", text).replace("-", "+").replace("_", "/")
        b64 += "=" * (-len(b64) % 4)
        try:
            text = base64.b64decode(b64).decode("utf-8", errors="replace")
        except Exception:
            return []
    return [ln.strip() for ln in text.splitlines() if "://" in ln]


def node_key(proxy: dict) -> str:
    """Стабильный ключ ноды: не зависит от имени (тега), меняется только при смене сервера/порта/секрета."""
    secret = proxy.get("uuid") or proxy.get("password") or ""
    raw = f"{proxy['type']}|{proxy['server']}|{proxy['port']}|{secret}"
    return hashlib.sha1(raw.encode()).hexdigest()[:12]


def _vless(u, q) -> dict:
    if not u.hostname or not u.username:
        raise ValueError("vless: нет хоста или uuid")
    security = q.get("security", "none")
    net      = q.get("type", "tcp")
    sni      = q.get("sni") or q.get("host") or ""
    host     = q.get("host", "")
    path     = unquote(q.get("path", "/")) or "/"
    p = {"type": "vless", "server": u.hostname, "port": u.port or 443, "uuid": u.username, "udp": True}
    if q.get("flow"):
        p["flow"] = q["flow"]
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
    elif security not in ("none", ""):
        raise ValueError(f"vless: security={security} не поддерживается")
    if security == "reality":
        p["reality-opts"] = {"public-key": q.get("pbk", ""), "short-id": q.get("sid", "")}
    if net == "ws":
        p["network"] = "ws"
        p["ws-opts"] = {"path": path}
        if host:
            p["ws-opts"]["headers"] = {"Host": host}
    elif net == "httpupgrade":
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
        raise ValueError(f"vless: транспорт type={net} не поддерживается")
    return p


def _hysteria2(url: str, q: dict) -> dict:
    # hysteria2://auth@host:port[,диапазон]/?sni=..#тег  — auth может быть «user:pass», порт — со списком
    body = url.split("://", 1)[1].split("#", 1)[0].split("?", 1)[0].rstrip("/")
    if "@" not in body:
        raise ValueError("hysteria2: нет пароля")
    auth, hostport = body.rsplit("@", 1)
    auth = unquote(auth)
    if hostport.startswith("["):                       # IPv6
        host, _, rest = hostport[1:].partition("]")
        portspec = rest.lstrip(":")
    else:
        host, _, portspec = hostport.rpartition(":")
        if not host:
            host, portspec = hostport, ""
    first = re.match(r"\d+", portspec or "443")
    if not host or not first:
        raise ValueError("hysteria2: не разобрать host:port")
    p = {"type": "hysteria2", "server": host, "port": int(first.group()), "password": auth}
    if re.search(r"[,-]", portspec):
        p["ports"] = portspec
    elif q.get("mport"):
        p["ports"] = q["mport"]
    if q.get("sni"):
        p["sni"] = q["sni"]
    if q.get("insecure") in ("1", "true"):
        p["skip-cert-verify"] = True
    if q.get("obfs"):
        p["obfs"] = q["obfs"]
        p["obfs-password"] = q.get("obfs-password", "")
    if q.get("alpn"):
        p["alpn"] = q["alpn"].split(",")
    if q.get("pinSHA256"):
        p["fingerprint"] = q["pinSHA256"].replace(":", "").lower()
    return p


def parse_line(line: str) -> dict:
    """Одна ссылка → прокси mihomo (с полями name и _key). ValueError с причиной, если не подходит."""
    line = line.strip()
    scheme = line.split("://", 1)[0].lower()
    if scheme not in SCHEMES:
        raise ValueError(f"схема {scheme}:// не поддерживается")
    u = urlparse(line)
    q = {k: v[0] for k, v in parse_qs(u.query, keep_blank_values=True).items()}
    p = _vless(u, q) if scheme == "vless" else _hysteria2(line, q)
    p["name"] = unquote(u.fragment).strip() or f"{p['server']}:{p['port']}"
    p["_key"] = node_key(p)
    return p


def _from_clash_yaml(raw) -> list:
    """Подписка в формате Clash/mihomo (yaml с proxies:) → готовые прокси. Панели отдают её вместо base64 некоторым клиентам."""
    try:
        import yaml
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
        data = yaml.safe_load(text)
    except Exception:
        return []
    out = []
    for p in (data.get("proxies") if isinstance(data, dict) else None) or []:
        if isinstance(p, dict) and p.get("type") in ("vless", "hysteria2") and p.get("server") and p.get("port"):
            p = dict(p)
            p["name"] = str(p.get("name") or f"{p['server']}:{p['port']}")
            p["_key"] = node_key(p)
            out.append(p)
    return out


def parse_subscription(raw) -> tuple:
    """(proxies, skipped). skipped — список (причина, начало строки). Дубликаты по _key отбрасываются."""
    proxies, skipped, seen = [], [], set()
    lines = decode_subscription(raw)
    if not lines:                                    # не список ссылок — пробуем формат Clash
        for p in _from_clash_yaml(raw):
            if p["_key"] not in seen:
                seen.add(p["_key"])
                proxies.append(p)
        return proxies, skipped
    for line in lines:
        try:
            p = parse_line(line)
        except ValueError as e:
            skipped.append((str(e), line[:60]))
            continue
        if p["_key"] in seen:
            continue
        seen.add(p["_key"])
        proxies.append(p)
    return proxies, skipped
