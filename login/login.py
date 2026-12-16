#!/usr/bin/env python3
"""
login.py — ручной логин аккаунта X/Twitter через noVNC.

Что делает (всё внутри одного контейнера):
  1. находит vless-ссылку аккаунта (ту же, что использует parser_N в docker-compose.yml);
  2. поднимает mihomo (прокси 127.0.0.1:7890) и определяет страну/таймзону/координаты выходного IP;
  3. генерирует (или загружает сохранённый) отпечаток аккаунта;
  4. поднимает Xvfb + openbox + x11vnc + noVNC и печатает ссылку;
  5. запускает Chrome через Playwright (локаль, язык, tz, гео — под страну ноды);
  6. ждёт, пока ты залогинишься (появятся куки auth_token + ct0);
  7. скроллит ленту 1–3 минуты (рандом), сохраняет куки в cookies/cookies_N.json.
"""
import argparse
import json
import os
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fingerprint as fp  # noqa: E402

COMPOSE_FILE = os.environ.get("COMPOSE_FILE_PATH", "/src/docker-compose.yml")
VLESS_FILE = os.environ.get("VLESS_FILE", "/vpn_src/vless.conf")
COOKIES_DIR = Path(os.environ.get("COOKIES_DIR", "/app/cookies"))
PROFILES_DIR = Path(os.environ.get("PROFILES_DIR", "/app/profiles"))
DISPLAY = ":99"
PROXY_PORT = 7890
PROXY = f"http://127.0.0.1:{PROXY_PORT}"
HUB_API = os.environ.get("VPN_HUB_API", "").strip().rstrip("/")   # режим хаба: прокси — нода из vpnhub
LOG_DIR = Path("/tmp/logs")

PROCS: list[tuple[str, subprocess.Popen]] = []


def log(msg=""):
    print(msg, flush=True)


def die(msg, code=1):
    log(f"\n❌ {msg}")
    sys.exit(code)


# ───────────────────────── процессы ─────────────────────────
def spawn(name, cmd, env=None):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    f = open(LOG_DIR / f"{name}.log", "w")
    p = subprocess.Popen(cmd, stdout=f, stderr=subprocess.STDOUT, env=env or os.environ.copy())
    PROCS.append((name, p))
    return p


def tail_log(name, n=15):
    try:
        lines = (LOG_DIR / f"{name}.log").read_text(errors="replace").splitlines()
        return "\n".join(lines[-n:])
    except Exception:
        return ""


def stop_all():
    for name, p in reversed(PROCS):
        if p.poll() is None:
            p.terminate()
    deadline = time.time() + 5
    for name, p in PROCS:
        try:
            p.wait(timeout=max(0.1, deadline - time.time()))
        except Exception:
            p.kill()


def wait_for(cond, timeout, step=0.2):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(step)
    return False


def port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


# ───────────────────────── аккаунт → vless ─────────────────────────
def _env_dict(env):
    if isinstance(env, dict):
        return {k: str(v) for k, v in env.items()}
    out = {}
    for item in env or []:
        if "=" in item:
            k, v = item.split("=", 1)
            out[k] = v
    return out


def resolve_account(idx: int):
    """Берём ровно ту же ссылку/куки-файл, что и parser_N в docker-compose.yml."""
    key = os.environ.get("ACCOUNT_KEY", "").strip()
    cookies_name = f"cookies_{idx}.json"
    vpn_name = None
    try:
        with open(COMPOSE_FILE, encoding="utf-8") as f:
            services = (yaml.safe_load(f) or {}).get("services", {})
        parser = services.get(f"parser_{idx}")
        if parser:
            penv = _env_dict(parser.get("environment"))
            if penv.get("COOKIES_FILE"):
                cookies_name = os.path.basename(penv["COOKIES_FILE"])
            nm = str(parser.get("network_mode", ""))
            if nm.startswith("service:"):
                vpn_name = nm.split(":", 1)[1]
                vpn = services.get(vpn_name, {})
                if not key:
                    key = _env_dict(vpn.get("environment")).get("ACCOUNT", "")
        elif not key:
            log(f"⚠️  parser_{idx} не найден в docker-compose.yml — беру account_{idx}")
    except FileNotFoundError:
        log(f"⚠️  {COMPOSE_FILE} не найден — беру account_{idx}")
    except Exception as e:
        log(f"⚠️  Не смог разобрать docker-compose.yml: {e}")
    return (key or f"account_{idx}"), cookies_name, vpn_name


# ───────────────────────── прокси / гео ─────────────────────────
def http_get(url, proxy=True, timeout=8):
    handlers = [urllib.request.ProxyHandler({"http": PROXY, "https": PROXY} if proxy else {})]
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers={"User-Agent": "curl/8.5.0"})
    with opener.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _norm_ipapi(d):
    if d.get("status") != "success":
        raise ValueError(d.get("message", "ip-api fail"))
    return dict(ip=d["query"], cc=d["countryCode"], country=d["country"], city=d.get("city"),
                lat=d.get("lat"), lon=d.get("lon"), tz=d.get("timezone"))


def _norm_ipwho(d):
    if not d.get("success"):
        raise ValueError("ipwho fail")
    return dict(ip=d["ip"], cc=d["country_code"], country=d["country"], city=d.get("city"),
                lat=d.get("latitude"), lon=d.get("longitude"), tz=(d.get("timezone") or {}).get("id"))


def _norm_ipinfo(d):
    lat, lon = (d.get("loc") or ",").split(",")
    return dict(ip=d["ip"], cc=d["country"], country=d["country"], city=d.get("city"),
                lat=float(lat) if lat else None, lon=float(lon) if lon else None, tz=d.get("timezone"))


GEO_SOURCES = [
    ("http://ip-api.com/json/?fields=status,message,country,countryCode,city,lat,lon,timezone,query", _norm_ipapi),
    ("https://ipwho.is/", _norm_ipwho),
    ("https://ipinfo.io/json", _norm_ipinfo),
]


def probe_exit(timeout=60):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        for url, norm in GEO_SOURCES:
            try:
                return norm(http_get(url, proxy=True))
            except Exception as e:
                last = e
        time.sleep(2)
    raise RuntimeError(f"прокси не отвечает ({last})")


def direct_ip():
    try:
        return _norm_ipapi(http_get(GEO_SOURCES[0][0], proxy=False, timeout=5))["ip"]
    except Exception:
        return None


def hub_select_node(idx: int):
    """Режим хаба: какая нода у аккаунта (та же логика, что в parser/runner.py) → порт её прокси в vpnhub."""
    import urllib.error
    import urllib.parse
    from runner_helpers import read_kv, selector_for   # parser/runner.py, копируется в образ

    sel = os.environ.get("NODE", "").strip()
    src = "NODE"
    if not sel:
        sel, src = selector_for(idx, read_kv(os.environ.get("BINDINGS_FILE", "/app/bindings.conf")),
                                read_kv(VLESS_FILE))
    if not sel:
        die(f"Для аккаунта #{idx} не задана нода хаба. Варианты: строка «{idx} = селектор» в bindings.conf, "
            f"account_{idx} в vless.conf или NODE=... ./login.sh {idx}\n"
            f"Список нод: ./hubctl.sh nodes")
    url = f"{HUB_API}/resolve?" + urllib.parse.urlencode({"q": sel})
    try:
        n = json.load(urllib.request.urlopen(url, timeout=15))
    except urllib.error.HTTPError as e:
        body = json.load(e)
        more = "".join(f"\n   {m}" for m in body.get("matches", []))
        die(f"Хаб не нашёл ноду {sel!r} ({src}): {body.get('error', e)}{more}\n"
            f"Привяжи точно: ./hubctl.sh bind {idx} '#номер'  (номера: ./hubctl.sh nodes)")
    except Exception as e:
        die(f"Хаб {HUB_API} не отвечает: {e}")
    global PROXY
    PROXY = f"http://{urllib.parse.urlparse(HUB_API).hostname}:{n['port']}"
    log(f"🔒 Нода хаба ({src} = {sel}): #{n['idx']} {n['name']} ({n['type']}, {n['server']}) → {PROXY}")


def start_vpn(account_key):
    env = os.environ.copy()
    env.update(ACCOUNT=account_key, VLESS_FILE=VLESS_FILE, HTTP_PORT=str(PROXY_PORT),
               SOCKS_PORT="7891", API_PORT="9090")
    r = subprocess.run(["python3", "/usr/local/bin/gen_config.py"], env=env)
    if r.returncode != 0:
        die(f"Не удалось собрать конфиг для {account_key} — проверь vless.conf")
    spawn("mihomo", ["mihomo", "-d", "/vpn", "-f", "/vpn/config.yaml"], env)
    if not wait_for(lambda: port_open(PROXY_PORT), 20):
        die(f"mihomo не стартовал:\n{tail_log('mihomo')}")


# ───────────────────────── X / VNC ─────────────────────────
def start_display(w, h):
    env = os.environ.copy()
    env["DISPLAY"] = DISPLAY
    os.environ["DISPLAY"] = DISPLAY
    spawn("xvfb", ["Xvfb", DISPLAY, "-screen", "0", f"{w}x{h}x24", "-nolisten", "tcp"], env)
    if not wait_for(lambda: os.path.exists("/tmp/.X11-unix/X99"), 10):
        die(f"Xvfb не стартовал:\n{tail_log('xvfb')}")
    spawn("openbox", ["openbox", "--config-file", os.path.join(os.path.dirname(__file__), "openbox-rc.xml")], env)
    spawn("x11vnc", ["x11vnc", "-display", DISPLAY, "-rfbport", "5900", "-localhost", "-forever",
                     "-shared", "-nopw", "-noxdamage", "-quiet"], env)
    spawn("websockify", ["websockify", "--web", "/usr/share/novnc", "6080", "localhost:5900"], env)
    if not wait_for(lambda: port_open(5900) and port_open(6080), 15):
        die(f"VNC/noVNC не стартовал:\n{tail_log('x11vnc')}\n{tail_log('websockify')}")


def banner(idx, url, lines):
    w = max(len(url) + 4, 70)
    log("\n" + "═" * w)
    log(f"  АККАУНТ #{idx} — открой ссылку в браузере на рабочем ПК:\n")
    log(f"  {url}\n")
    for l in lines:
        log(f"  {l}")
    log("═" * w + "\n")


# ───────────────────────── куки ─────────────────────────
SS_OUT = {"None": "no_restriction", "Lax": "lax", "Strict": "strict"}


def is_x_domain(d: str) -> bool:
    d = d.lstrip(".").lower()
    return d in ("x.com", "twitter.com") or d.endswith(".x.com") or d.endswith(".twitter.com")


def to_cookie_editor(c: dict) -> dict:
    """Playwright-cookie -> формат Cookie-Editor, который читает parser/client.py."""
    exp = c.get("expires", -1)
    session = exp is None or exp <= 0
    out = {
        "name": c["name"], "value": c["value"], "domain": c["domain"],
        "hostOnly": not c["domain"].startswith("."),
        "path": c.get("path", "/"),
        "secure": bool(c.get("secure")), "httpOnly": bool(c.get("httpOnly")),
        "sameSite": SS_OUT.get(c.get("sameSite"), None),
        "session": session, "firstPartyDomain": "", "partitionKey": None, "storeId": None,
    }
    if not session:
        out["expirationDate"] = exp
    return out


def export_cookies(raw_cookies, path: Path):
    cks = [to_cookie_editor(c) for c in raw_cookies if is_x_domain(c["domain"])]
    names = {c["name"] for c in cks}
    if not {"auth_token", "ct0"} <= names:
        die("В браузере нет auth_token/ct0 — куки НЕ сохранены (старый файл не тронут).")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, str(path) + ".bak")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cks, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return cks


def chown_to_host(*paths):
    uid, gid = os.environ.get("HOST_UID"), os.environ.get("HOST_GID")
    if not uid or not gid:
        return
    uid, gid = int(uid), int(gid)
    for p in paths:
        p = Path(p)
        try:
            if p.is_dir():
                os.chown(p, uid, gid)
                for root, dirs, files in os.walk(p):
                    for n in dirs + files:
                        try:
                            os.chown(os.path.join(root, n), uid, gid, follow_symlinks=False)
                        except OSError:
                            pass
            elif p.exists():
                os.chown(p, uid, gid)
        except OSError:
            pass


# ───────────────────────── meta для парсера (отпечаток = куки) ─────────────────────────
INFO_JS = """() => {
  const u = navigator.userAgentData;
  return {
    ua: navigator.userAgent,
    langs: Array.from(navigator.languages || []),
    brands: u ? u.brands.map(b => ({brand: b.brand, version: b.version})) : null,
    platform: u ? u.platform : null,
    mobile: u ? u.mobile : null,
    tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
  };
}"""


def meta_path_for(cookies_path: Path) -> Path:
    m = re.fullmatch(r"cookies_(\d+)\.json", cookies_path.name)
    if m:
        return cookies_path.with_name(f"meta_{m.group(1)}.json")
    return cookies_path.with_name(cookies_path.stem + ".meta.json")


def chrome_sec_ch_ua(major: int) -> str:
    """Запасной вариант, если браузер не отдал brands (алгоритм GREASE из Chromium)."""
    chars = [" ", "(", ":", "-", ".", "/", ")", ";", "=", "?", "_"]
    versions = ["8", "99", "24"]
    orders = [(0, 1, 2), (0, 2, 1), (1, 0, 2), (1, 2, 0), (2, 0, 1), (2, 1, 0)]
    brands = [None, None, None]
    order = orders[major % 6]
    brands[order[0]] = (f"Not{chars[major % 11]}A{chars[(major + 1) % 11]}Brand", versions[major % 3])
    brands[order[1]] = ("Chromium", str(major))
    brands[order[2]] = ("Google Chrome", str(major))
    return ", ".join(f'"{b}";v="{v}"' for b, v in brands)


def format_accept_language(langs) -> str:
    return ",".join(l if i == 0 else f"{l};q={max(0.1, 1 - 0.1 * i):.1f}" for i, l in enumerate(langs))


def build_meta(info: dict, fpd: dict, exit_geo: dict, cks: list, engine: str) -> dict:
    ua = re.sub(r"Chrome/(\d+)\.[\d.]+", r"Chrome/\1.0.0.0", info["ua"]).replace("HeadlessChrome", "Chrome")
    major = int(re.search(r"Chrome/(\d+)", ua).group(1))
    brands = info.get("brands")
    sec = (", ".join(f'"{b["brand"]}";v="{b["version"]}"' for b in brands)
           if brands else chrome_sec_ch_ua(major))
    langs = info.get("langs") or ["en-US", "en"]
    lang_cookie = next((c["value"] for c in cks if c["name"] == "lang"), None)
    return {
        "version": 1,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "engine": engine,
        "user_agent": ua,
        "chrome_major": major,
        "sec_ch_ua": sec,
        "sec_ch_ua_platform": f'"{info.get("platform") or "Linux"}"',
        "sec_ch_ua_mobile": "?1" if info.get("mobile") else "?0",
        "languages": langs,
        "accept_language": format_accept_language(langs),
        "client_language": lang_cookie or langs[0].split("-")[0],
        "locale": fpd.get("locale"),
        "timezone": info.get("tz") or fpd.get("tz"),
        "screen": fpd.get("screen"),
        "exit": {k: exit_geo.get(k) for k in ("ip", "cc", "country", "city")},
    }


def write_meta(path: Path, meta: dict):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


# ───────────────────────── поведение «человека» ─────────────────────────
def countdown(seconds, label):
    end = time.monotonic() + seconds
    while True:
        left = end - time.monotonic()
        if left <= 0:
            break
        print(f"\r  {label}: осталось {int(left):3d} c ", end="", flush=True)
        time.sleep(min(1, left))
    print("\r" + " " * 60 + "\r", end="", flush=True)


def human_scroll(page, seconds):
    end = time.monotonic() + seconds
    w, h = page.evaluate("[window.innerWidth, window.innerHeight]")
    x = random.randint(int(w * 0.40), int(w * 0.60))
    y = random.randint(int(h * 0.35), int(h * 0.70))
    page.mouse.move(x, y, steps=random.randint(8, 20))
    last_print = 0
    while time.monotonic() < end:
        left = end - time.monotonic()
        if time.monotonic() - last_print > 5:
            print(f"\r  скролл ленты: осталось {int(left):3d} c ", end="", flush=True)
            last_print = time.monotonic()
        r = random.random()
        if r < 0.08:                                   # «читает» твит
            time.sleep(random.uniform(3, 9))
        elif r < 0.13:                                 # чуть вернулся вверх
            page.mouse.wheel(0, -random.uniform(150, 450))
        else:                                          # «флик» колесом
            for _ in range(random.randint(2, 6)):
                page.mouse.wheel(0, random.choice([100, 100, 120, 120, 160, 200, 240]))
                time.sleep(random.uniform(0.03, 0.13))
        time.sleep(random.uniform(0.6, 3.2))
        if random.random() < 0.3:                      # мышка немного «дрейфует»
            x = max(20, min(w - 20, x + random.randint(-45, 45)))
            y = max(20, min(h - 20, y + random.randint(-35, 35)))
            page.mouse.move(x, y, steps=random.randint(3, 8))
    print("\r" + " " * 60 + "\r", end="", flush=True)


# ───────────────────────── браузер ─────────────────────────
# Кэши и скачанные Chrome'ом модели/компоненты внутри профиля: создаются заново, на сессию не влияют.
# (Cookies, Local Storage, Preferences, Login Data сюда не входят.) Список совпадает с cleanup.sh.
CACHE_PATHS = [
    "Default/Cache", "Default/Code Cache", "Default/GPUCache", "Default/DawnGraphiteCache", "Default/DawnWebGPUCache",
    "Default/Media Cache", "Default/Service Worker/CacheStorage", "Default/Service Worker/ScriptCache",
    "GrShaderCache", "ShaderCache", "GraphiteDawnCache", "component_crx_cache", "extensions_crx_cache",
    "OptGuideOnDeviceModel", "optimization_guide_model_store", "BrowserMetrics", "Crashpad", "Safe Browsing",
    "segmentation_platform", "Subresource Filter", "WidevineCdm", "screen_ai", "ZxcvbnData", "OnDeviceHeadSuggestModel",
]


def _dir_size(p: Path) -> int:
    total = 0
    for dp, _dn, fn in os.walk(p):
        for f in fn:
            try:
                total += os.lstat(os.path.join(dp, f)).st_size
            except OSError:
                pass
    return total


def trim_profile(chrome_dir: Path):
    """После логина (Chrome уже закрыт) убираем кэши профиля, чтобы папка проекта не раздувалась.
    Отключить: KEEP_CACHE=1."""
    if os.environ.get("KEEP_CACHE") == "1" or not chrome_dir.is_dir():
        return
    freed = 0
    for rel in CACHE_PATHS:
        p = chrome_dir / rel
        if p.exists():
            freed += _dir_size(p) if p.is_dir() else p.stat().st_size
            shutil.rmtree(p, ignore_errors=True)
    if freed:
        log(f"🧹 Кэш профиля очищен: освобождено {freed / 1048576:.0f} МБ")


def clean_singletons(chrome_dir: Path):
    for n in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        p = chrome_dir / n
        if os.path.lexists(p):
            os.remove(p)


def launch(pw, chrome_dir: Path, fpd: dict):
    w, h = fpd["screen"]
    tz = fpd.get("tz")
    env = os.environ.copy()
    env["DISPLAY"] = DISPLAY
    env["LANGUAGE"] = fpd["locale"].replace("-", "_")
    if tz:
        env["TZ"] = tz
    args = [
        "--window-position=0,0", f"--window-size={w},{h}",
        f"--lang={fpd['locale']}", f"--accept-lang={fpd['accept_lang']}",
        "--disable-blink-features=AutomationControlled",
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--ignore-gpu-blocklist",
        "--disable-dev-shm-usage", "--no-default-browser-check",
    ]
    kw = dict(user_data_dir=str(chrome_dir), headless=False, no_viewport=True,
              proxy={"server": PROXY}, ignore_default_args=["--enable-automation"],
              args=args, env=env)
    if tz:
        kw["timezone_id"] = tz
    if fpd.get("geolocation"):
        kw["geolocation"] = fpd["geolocation"]
    try:
        ctx = pw.chromium.launch_persistent_context(channel="chrome", **kw)
        log("🌐 Браузер: Google Chrome")
    except Exception as e:
        log(f"⚠️  Chrome недоступен ({str(e).splitlines()[0]}), пробую Chromium")
        ctx = pw.chromium.launch_persistent_context(**kw)
        log("🌐 Браузер: Chromium")
    ctx.add_init_script(fp.init_script(fpd))
    return ctx


def has_auth(ctx):
    names = {c["name"] for c in ctx.cookies("https://x.com")}
    return "auth_token" in names and "ct0" in names


def self_check(page, fpd):
    try:
        r = page.evaluate("""() => {
          let gl = '';
          try { const c = document.createElement('canvas').getContext('webgl');
                const e = c.getExtension('WEBGL_debug_renderer_info');
                gl = e ? c.getParameter(e.UNMASKED_RENDERER_WEBGL) : 'no-debug-ext'; } catch (e) { gl = 'no-webgl'; }
          return {lang: navigator.language, langs: navigator.languages,
                  tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
                  cores: navigator.hardwareConcurrency, mem: navigator.deviceMemory,
                  screen: [screen.width, screen.height], webdriver: navigator.webdriver, gl,
                  ua: navigator.userAgent}; }""")
        log("🔎 Отпечаток в браузере:")
        log(f"   язык: {r['lang']} {r['langs']} | tz: {r['tz']} | экран: {r['screen']}")
        log(f"   ядра/память: {r['cores']}/{r['mem']} | webdriver: {r['webdriver']}")
        log(f"   WebGL: {r['gl'][:90]}")
        log(f"   UA: {r['ua']}")
    except Exception as e:
        log(f"⚠️  self-check не удался: {e}")


def whoami(page):
    try:
        t = page.locator('[data-testid="SideNav_AccountSwitcher_Button"]').first.inner_text(timeout=5000)
        return " ".join(t.split())
    except Exception:
        return None



# ───────────────────────── режим native: чистый Chrome без автоматизации ─────────────────────────
CDP_PORT = 9222


def find_chrome():
    import glob
    for p in ("/opt/google/chrome/chrome", "/usr/bin/google-chrome-stable", "/usr/bin/google-chrome"):
        if os.path.exists(p):
            return p
    found = sorted(glob.glob(os.path.expanduser("~/.cache/ms-playwright/chromium-*/chrome-linux*/chrome")))
    return found[-1] if found else None


def native_launch(chrome_dir: Path, fpd: dict):
    """Обычный Chrome-процесс. Никакого Playwright/CDP-клиента во время логина,
    никаких init-скриптов и подмены свойств. Порт отладки только слушает localhost
    и нужен лишь в конце, чтобы забрать куки."""
    chrome = find_chrome()
    if not chrome:
        die("Chrome не найден в образе")
    w, h = fpd["screen"]
    env = os.environ.copy()
    env["DISPLAY"] = DISPLAY
    env["LANGUAGE"] = fpd["locale"].replace("-", "_")
    if fpd.get("tz"):
        env["TZ"] = fpd["tz"]
    cmd = [
        chrome, f"--user-data-dir={chrome_dir}",
        f"--remote-debugging-port={CDP_PORT}", "--remote-debugging-address=127.0.0.1",
        "--remote-allow-origins=*",
        f"--proxy-server={PROXY}",
        f"--lang={fpd['locale']}", f"--accept-lang={fpd['accept_lang']}",
        "--window-position=0,0", f"--window-size={w},{h}",
        "--no-sandbox", "--test-type",            # --test-type прячет жёлтую плашку про --no-sandbox
        "--disable-dev-shm-usage", "--no-first-run", "--no-default-browser-check",
        "--password-store=basic",
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--ignore-gpu-blocklist",
        "https://x.com/i/flow/login",
    ]
    log("🌐 Браузер: Google Chrome (native, без автоматизации)")
    return spawn("chrome", cmd, env)


def native_wait_login(proc, timeout):
    end = time.time() + timeout
    while time.time() < end:
        if proc.poll() is not None:
            die(f"Окно браузера закрыто до логина.\n{tail_log('chrome', 8)}")
        try:
            pages = http_get(f"http://127.0.0.1:{CDP_PORT}/json/list", proxy=False, timeout=3)
            if any(p.get("type") == "page" and re.match(r"https://(x|twitter)\.com/home", p.get("url", ""))
                   for p in pages):
                return
        except Exception:
            pass
        time.sleep(2)
    die(f"Логин не выполнен за {timeout} c.")


def xdo(*args):
    try:
        return subprocess.run(["xdotool", *map(str, args)], env={**os.environ, "DISPLAY": DISPLAY},
                              capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return ""


def pointer_pos():
    out = xdo("getmouselocation", "--shell")
    m = dict(re.findall(r"(X|Y)=(\d+)", out))
    return (int(m.get("X", 0)), int(m.get("Y", 0)))


def glide(x1, y1, steps=None):
    x0, y0 = pointer_pos()
    steps = steps or random.randint(8, 18)
    for i in range(1, steps + 1):
        t = i / steps
        t = t * t * (3 - 2 * t)                      # ease-in-out
        xdo("mousemove", int(x0 + (x1 - x0) * t + random.uniform(-2, 2)),
            int(y0 + (y1 - y0) * t + random.uniform(-2, 2)))
        time.sleep(random.uniform(0.008, 0.025))


def human_scroll_x11(w, h, seconds):
    """Настоящие X11-события колеса мыши (xdotool) — для браузера неотличимы от физической мыши."""
    end = time.monotonic() + seconds
    x = random.randint(int(w * 0.42), int(w * 0.58))
    y = random.randint(int(h * 0.40), int(h * 0.70))
    glide(x, y)
    last_print = 0
    while time.monotonic() < end:
        if time.monotonic() - last_print > 5:
            print(f"\r  скролл ленты: осталось {int(end - time.monotonic()):3d} c ", end="", flush=True)
            last_print = time.monotonic()
        r = random.random()
        if r < 0.08:
            time.sleep(random.uniform(3, 9))
        elif r < 0.13:
            for _ in range(random.randint(2, 4)):
                xdo("click", "4")
                time.sleep(random.uniform(0.04, 0.12))
        else:
            for _ in range(random.randint(2, 6)):
                xdo("click", "5")
                time.sleep(random.uniform(0.04, 0.14))
        time.sleep(random.uniform(0.6, 3.2))
        if random.random() < 0.3:
            x = max(30, min(w - 30, x + random.randint(-45, 45)))
            y = max(30, min(h - 30, y + random.randint(-35, 35)))
            glide(x, y, random.randint(3, 8))
    print("\r" + " " * 60 + "\r", end="", flush=True)


def native_grab_cookies():
    """Подключаемся по CDP ТОЛЬКО в самом конце (логин и скролл уже позади), берём куки."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        br = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{CDP_PORT}")
        ctx = br.contexts[0]
        who, info, target = None, None, None
        for pg in ctx.pages:
            if "x.com" in pg.url:
                target = pg
                break
        target = target or (ctx.pages[0] if ctx.pages else None)
        if target:
            who = whoami(target)
            try:
                info = target.evaluate(INFO_JS)
            except Exception as e:
                log(f"⚠️  Не смог прочитать UA/языки браузера: {e}")
        return ctx.cookies(), who, info


# ───────────────────────── main ─────────────────────────
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("index", type=int, help="номер парсера/аккаунта N (cookies_N.json)")
    ap.add_argument("--scroll", choices=["auto", "manual", "none"], default="auto",
                    help="auto — скроллит скрипт, manual — скроллишь ты (скрипт ждёт), none — без скролла")
    ap.add_argument("--scroll-min", type=int, default=60)
    ap.add_argument("--scroll-max", type=int, default=180)
    ap.add_argument("--timeout", type=int, default=1800, help="сколько ждать логина, сек")
    ap.add_argument("--refresh-fp", action="store_true", help="сгенерировать отпечаток заново")
    ap.add_argument("--engine", choices=["native", "playwright", "patchright"],
                    default=os.environ.get("ENGINE", "native"),
                    help="native (по умолчанию) — чистый Chrome без автоматизации")
    ap.add_argument("--fresh", action="store_true", help="удалить профиль браузера (сессию) и начать с нуля")
    a = ap.parse_args()
    idx = a.index

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))

    if HUB_API:
        account_key, cookies_name, vpn_name = "хаб", f"cookies_{idx}.json", None
    else:
        account_key, cookies_name, vpn_name = resolve_account(idx)
    cookies_path = COOKIES_DIR / cookies_name
    base = PROFILES_DIR / str(idx)
    chrome_dir = base / "chrome"
    if a.fresh and chrome_dir.exists():
        shutil.rmtree(chrome_dir, ignore_errors=True)
        log("🧹 Профиль браузера удалён")
    chrome_dir.mkdir(parents=True, exist_ok=True)
    clean_singletons(chrome_dir)

    log(f"▶ Аккаунт #{idx}: " + ("нода из vpnhub" if HUB_API else f"vless-ключ = {account_key}")
        + f"{f' (как у {vpn_name})' if vpn_name else ''} → куки: {cookies_path.name}")

    ctx = None
    pw_cm = None
    try:
        # 1. VPN
        if HUB_API:
            hub_select_node(idx)
        else:
            log("🔒 Поднимаю прокси...")
            start_vpn(account_key)
        try:
            exit_geo = probe_exit()
        except Exception as e:
            die(f"Нода не работает: {e}\n{tail_log('mihomo')}")
        real = direct_ip()
        if real and real == exit_geo["ip"]:
            die("Выходной IP совпал с IP сервера — трафик идёт мимо ноды. Останавливаюсь.")
        log(f"✅ Выходной IP: {exit_geo['ip']} — {exit_geo.get('country')}, {exit_geo.get('city')} "
            f"({exit_geo.get('tz')})")

        # 2. отпечаток
        fp_path = base / "fingerprint.json"
        if fp_path.exists() and not a.refresh_fp:
            fpd = fp.load(fp_path)
            if fpd.get("exit", {}).get("cc") != exit_geo.get("cc"):
                log(f"⚠️  Страна ноды изменилась ({fpd['exit'].get('cc')} → {exit_geo.get('cc')}). "
                    f"Отпечаток оставлен старый; для пересоздания: --refresh-fp")
            log("🧬 Загружен сохранённый отпечаток аккаунта")
        else:
            fpd = fp.build(exit_geo)
            fp.save(fp_path, fpd)
            log("🧬 Создан новый отпечаток аккаунта")
        log(f"   locale={fpd['locale']} tz={fpd['tz']} экран={fpd['screen'][0]}x{fpd['screen'][1]} "
            f"ядра={fpd['cores']} память={fpd['memory']}")

        # 3. дисплей + noVNC
        start_display(*fpd["screen"])
        host = os.environ.get("PUBLIC_HOST") or "<IP-сервера>"
        port = os.environ.get("NOVNC_PORT", "6080")
        url = f"http://{host}:{port}/vnc.html?autoconnect=true&resize=scale&reconnect=true"
        banner(idx, url, [
            f"Нода: {exit_geo.get('country')} ({exit_geo['ip']})",
            "1) Дождись открытия браузера и залогинься в аккаунт.",
            "2) После логина скрипт сам поскроллит ленту и сохранит куки.",
            "   Ctrl+C здесь — отмена.",
        ])

        # 4. браузер
        info = None
        if a.engine == "native":
            proc = native_launch(chrome_dir, fpd)
            log("⏳ Жду логин (ничего не подключено к браузеру, пока ты не залогинишься)...")
            native_wait_login(proc, a.timeout)
            log("✅ Логин обнаружен")
            time.sleep(random.uniform(4, 7))
            dur = random.randint(a.scroll_min, a.scroll_max)
            if a.scroll == "auto" and shutil.which("xdotool"):
                log(f"🖱  Скроллю ленту ~{dur} c (реальные события мыши)...")
                human_scroll_x11(*fpd["screen"], dur)
            elif a.scroll != "none":
                if a.scroll == "auto":
                    log("⚠️  xdotool нет в образе — скроллишь сам")
                log(f"🖱  Поскролль ленту сам; жду {dur} c...")
                countdown(dur, "ждём")
            raw, who, info = native_grab_cookies()
        else:
            # 4. браузер
            if a.engine == "patchright":
                from patchright.sync_api import sync_playwright
            else:
                from playwright.sync_api import sync_playwright
            pw_cm = sync_playwright()
            pw = pw_cm.start()
            ctx = launch(pw, chrome_dir, fpd)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()

            # уже есть сессия в профиле?
            logged = False
            if has_auth(ctx):
                log("ℹ️  В профиле уже есть сессия — проверяю...")
                try:
                    page.goto("https://x.com/home", wait_until="domcontentloaded", timeout=60000)
                    time.sleep(5)
                    logged = "/login" not in page.url and "/i/flow" not in page.url
                except Exception:
                    pass
                if not logged:
                    log("   сессия протухла — нужен новый логин")
                    ctx.clear_cookies()
            if not logged:
                try:
                    page.goto("https://x.com/i/flow/login", wait_until="domcontentloaded", timeout=60000)
                except Exception as e:
                    log(f"⚠️  Страница логина не загрузилась сразу ({str(e).splitlines()[0]}) — открой x.com вручную")
                time.sleep(2)
                self_check(page, fpd)
                log("⏳ Жду логин...")
                end = time.time() + a.timeout
                while time.time() < end:
                    try:
                        if has_auth(ctx):
                            break
                    except Exception:
                        die("Окно браузера закрыто до логина.")
                    time.sleep(2)
                else:
                    die(f"Логин не выполнен за {a.timeout} c.")
                log("✅ Логин обнаружен")
                wait_for(lambda: "/home" in page.url, 10, 0.5)
                time.sleep(random.uniform(3, 6))
            else:
                self_check(page, fpd)

            # 5. скролл
            if "/home" not in page.url:
                try:
                    page.goto("https://x.com/home", wait_until="domcontentloaded", timeout=60000)
                    time.sleep(random.uniform(3, 5))
                except Exception:
                    pass
            dur = random.randint(a.scroll_min, a.scroll_max)
            if a.scroll == "auto":
                log(f"🖱  Скроллю ленту ~{dur} c...")
                human_scroll(page, dur)
            elif a.scroll == "manual":
                log(f"🖱  Поскролль ленту сам; жду {dur} c...")
                countdown(dur, "ждём")

            who = whoami(page)
            raw = ctx.cookies()
            try:
                info = page.evaluate(INFO_JS)
            except Exception as e:
                log(f"⚠️  Не смог прочитать UA/языки браузера: {e}")

        # 6. куки
        cks = export_cookies(raw, cookies_path)
        meta_file = meta_path_for(cookies_path)
        if info and info.get("ua"):
            meta = build_meta(info, fpd, exit_geo, cks, a.engine)
            write_meta(meta_file, meta)
            log(f"🧬 Отпечаток для парсера → {meta_file.name}: Chrome {meta['chrome_major']}, "
                f"{meta['languages'][0]}, ui={meta['client_language']}, {meta['exit']['cc']}")
        else:
            log(f"⚠️  meta не записана (нет данных браузера) — парсер этого аккаунта пойдёт в старом режиме")
        chown_to_host(cookies_path, str(cookies_path) + ".bak", meta_file, base)
        twid = next((c["value"] for c in cks if c["name"] == "twid"), "")
        log(f"\n✅ Готово: сохранено {len(cks)} кук → {cookies_path}")
        if who:
            log(f"   Аккаунт в браузере: {who}")
        if twid:
            log(f"   twid: {twid}")
        log(f"\n   Запуск парсера:  docker compose up -d parser_{idx}   (или restart, если уже запущен)")
    except KeyboardInterrupt:
        log("\n⛔ Отменено.")
        return 130
    finally:
        try:
            if ctx:
                ctx.close()
        except Exception:
            pass
        try:
            if pw_cm:
                pw_cm.stop()
        except Exception:
            pass
        stop_all()
        try:
            trim_profile(chrome_dir)
        except Exception as e:
            log(f"⚠️  не удалось очистить кэш профиля: {e}")
        chown_to_host(base)
    return 0


if __name__ == "__main__":
    sys.exit(main())
