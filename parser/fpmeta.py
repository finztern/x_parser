"""
fpmeta.py — отпечаток аккаунта для парсера.

login.sh (login/login.py) после ручного логина пишет рядом с куками файл meta_N.json:
реальный User-Agent / sec-ch-ua / языки браузера, в котором аккаунт залогинен.
Парсер читает его и отправляет запросы тем же «клиентом»:
  * те же User-Agent, sec-ch-ua*, Accept-Language, x-twitter-client-language;
  * TLS/HTTP2-отпечаток настоящего Chrome (curl_cffi impersonate), версия — максимально
    близкая к версии браузера, в котором делался логин.
Если meta_N.json нет (аккаунты, залогиненные не через login.sh) — возвращаем None,
и парсер работает по-старому (httpx + Chrome/120 Windows).
"""
import json
import logging
import os
import re

log = logging.getLogger(__name__)

try:  # curl_cffi нужен только для режима с отпечатком
    from curl_cffi.requests import BrowserType as _BrowserType
except Exception:  # pragma: no cover
    _BrowserType = None


def meta_path_for(cookies_file: str) -> str:
    env = os.getenv("META_FILE")
    if env:
        return env
    d, name = os.path.split(cookies_file)
    m = re.fullmatch(r"cookies_(\d+)\.json", name)
    if m:
        return os.path.join(d, f"meta_{m.group(1)}.json")
    return os.path.join(d, os.path.splitext(name)[0] + ".meta.json")


def chrome_sec_ch_ua(major: int) -> str:
    """sec-ch-ua так, как его формирует Chrome (алгоритм GREASE-бренда из исходников Chromium)."""
    chars = [" ", "(", ":", "-", ".", "/", ")", ";", "=", "?", "_"]
    versions = ["8", "99", "24"]
    orders = [(0, 1, 2), (0, 2, 1), (1, 0, 2), (1, 2, 0), (2, 0, 1), (2, 1, 0)]
    grease = (f"Not{chars[major % 11]}A{chars[(major + 1) % 11]}Brand", versions[major % 3])
    order = orders[major % 6]
    brands = [None, None, None]
    brands[order[0]] = grease
    brands[order[1]] = ("Chromium", str(major))
    brands[order[2]] = ("Google Chrome", str(major))
    return ", ".join(f'"{b}";v="{v}"' for b, v in brands)


def format_accept_language(langs) -> str:
    """['fr-FR','fr','en-US','en'] -> 'fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7' (как отправляет Chrome)."""
    out = []
    for i, l in enumerate(langs):
        out.append(l if i == 0 else f"{l};q={max(0.1, 1 - 0.1 * i):.1f}")
    return ",".join(out)


def pick_impersonate(major: int):
    """Ближайший к major профиль chromeNNN, который поддерживает установленный curl_cffi."""
    if _BrowserType is None:
        return None
    cands = sorted({int(m.group(1)) for b in _BrowserType
                    if (m := re.fullmatch(r"chrome(\d+)", b.value))})
    if not cands:
        return None
    best = min(cands, key=lambda c: (abs(c - major), c))   # ближайшая версия, при равенстве — меньшая
    return f"chrome{best}"


def load_fingerprint(cookies_file: str, cookies: dict):
    """Возвращает dict с отпечатком или None (тогда — старое поведение)."""
    if os.getenv("FP_MODE", "auto").lower() == "legacy":
        log.info("fingerprint: FP_MODE=legacy — старый режим (httpx, Chrome/120 Windows)")
        return None
    path = meta_path_for(cookies_file)
    try:
        with open(path, encoding="utf-8") as f:
            meta = json.load(f)
    except FileNotFoundError:
        log.warning(f"fingerprint: нет {os.path.basename(path)} — старый режим "
                    f"(перелогинься через ./login.sh, чтобы отпечаток совпал с куками)")
        return None
    except Exception as e:
        log.warning(f"fingerprint: не прочитал {path}: {e} — старый режим")
        return None

    ua = meta.get("user_agent") or ""
    m = re.search(r"Chrome/(\d+)", ua)
    if not m:
        log.warning("fingerprint: в meta нет Chrome UA — старый режим")
        return None
    major = int(m.group(1))
    imp = pick_impersonate(major)
    if not imp:
        log.warning("fingerprint: curl_cffi недоступен — старый режим")
        return None
    imp_major = int(imp[6:])
    if abs(major - imp_major) > 4:
        log.warning(f"fingerprint: браузер Chrome {major}, ближайший профиль curl_cffi — {imp}. "
                    f"Обнови curl_cffi: docker compose build --no-cache parser_N")

    langs = meta.get("languages") or ["en-US", "en"]
    return {
        "user_agent": ua,
        "major": major,
        "impersonate": imp,
        "sec_ch_ua": meta.get("sec_ch_ua") or chrome_sec_ch_ua(major),
        "sec_ch_ua_platform": meta.get("sec_ch_ua_platform") or '"Linux"',
        "sec_ch_ua_mobile": meta.get("sec_ch_ua_mobile") or "?0",
        "accept_language": meta.get("accept_language") or format_accept_language(langs),
        "tz": meta.get("timezone") or "",     # пояс выходной ноды (для тихих часов)
        # язык интерфейса X: берём из куки lang (она выставляется при логине), иначе из локали
        "client_language": (cookies.get("lang") or meta.get("client_language")
                            or langs[0].split("-")[0] or "en"),
        "exit_cc": (meta.get("exit") or {}).get("cc"),
        "meta_path": path,
    }
