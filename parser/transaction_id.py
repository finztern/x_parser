"""
transaction_id.py — генератор x-client-transaction-id.

Основной путь — НАСТОЯЩИЙ алгоритм веб-клиента X (библиотека xclienttransaction): ключ из <meta twitter-site-verification>
и анимация loading-x-anim со страницы x.com/home + индексы из файла ondemand.s. Страницу отдаёт прогрев парсера (main.py),
отдельных лишних запросов почти нет. Если страница/файл не разобрались, работает старый синтетический генератор
(случайные key_bytes) — X его принимал, но от настоящего он отличается, поэтому в лог идёт предупреждение.
"""
import base64
import hashlib
import logging
import math
import json
import os
import random
import re
import time

log = logging.getLogger(__name__)

PROXY_URL = os.getenv("HTTP_PROXY", "http://127.0.0.1:7890")

_key: list = []
_key_fetched_at: float = 0.0
_KEY_TTL = 6 * 3600


async def fetch_key(session) -> bool:
    global _key, _key_fetched_at
    try:
        log.info("🔑 Получаем animation key из Twitter JS...")

        # Шаг 1: Страница поиска — найти URL бандла
        r = await session.get(
            "https://x.com/search?q=hello&src=typed_query&f=live",
            headers={
                "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "accept-language": "en-US,en;q=0.9",
                "sec-fetch-dest": "document",
                "sec-fetch-mode": "navigate",
                "sec-fetch-site": "none",
            },
            proxy=PROXY_URL,
            timeout=15,
        )
        html = r.text

        # Ищем URL main JS бандла
        js_urls = re.findall(
            r'https://abs\.twimg\.com/responsive-web/client-web/main\.[a-zA-Z0-9]+\.js',
            html,
        )
        if not js_urls:
            log.warning("   JS бандл не найден в HTML")
            return False

        js_url = js_urls[0]
        log.info(f"   JS бандл: ...{js_url[-50:]}")

        # Шаг 2: Скачать JS
        r2 = await session.get(
            js_url,
            headers={
                "accept": "*/*",
                "sec-fetch-dest": "script",
                "sec-fetch-mode": "no-cors",
                "sec-fetch-site": "cross-site",
                "referer": "https://x.com/",
            },
            proxy=PROXY_URL,
            timeout=30,
        )
        js = r2.text
        log.info(f"   JS скачан: {len(js)} байт")

        # Шаг 3: Поиск ключа
        # Twitter хранит ключ как массив вида [2,1,0,3,...] из чисел 0-3
        # Рядом обычно есть строка "s=" или "ondemand" или имя функции

        # Паттерн 1: Прямое имя переменной
        for pat in [
            r'(?:keyBytes|animKey|transactionKey|_key)\s*=\s*\[([0-3](?:,[0-3]){31,63})\]',
            r'"(?:keyBytes|animKey|key)"\s*:\s*\[([0-3](?:,[0-3]){31,63})\]',
        ]:
            m = re.search(pat, js)
            if m:
                nums = [int(x) for x in m.group(1).split(",")]
                if 32 <= len(nums) <= 64:
                    _key = nums
                    _key_fetched_at = time.monotonic()
                    log.info(f"✅ Key найден (паттерн 1): {len(_key)} эл: {_key[:8]}")
                    return True

        # Паттерн 2: Массив из чисел 0-3, длина 48 (самый частый размер Twitter ключа)
        # Ищем все массивы подходящего размера и проверяем контекст
        for m in re.finditer(r'\[([0-3](?:,[0-3]){47})\]', js):
            nums = [int(x) for x in m.group(1).split(",")]
            # Проверяем что рядом есть что-то похожее на "transaction" или "key"
            start = max(0, m.start() - 100)
            ctx = js[start:m.start()].lower()
            if any(w in ctx for w in ["transaction", "key", "sign", "hash", "encode", "byte"]):
                _key = nums
                _key_fetched_at = time.monotonic()
                log.info(f"✅ Key найден (паттерн 2, контекст): {len(_key)} эл: {_key[:8]}")
                return True

        # Паттерн 3: Любой массив из чисел 0-3, длина 48, без проверки контекста
        m = re.search(r'\[([0-3](?:,[0-3]){47})\]', js)
        if m:
            nums = [int(x) for x in m.group(1).split(",")]
            _key = nums
            _key_fetched_at = time.monotonic()
            log.info(f"✅ Key найден (паттерн 3): {len(_key)} эл: {_key[:8]}")
            return True

        # Паттерн 4: Массив длиной 32-64, только 0-3
        for length in [32, 40, 56, 64]:
            pat = r'\[([0-3](?:,[0-3]){' + str(length-1) + r'})\]'
            m = re.search(pat, js)
            if m:
                nums = [int(x) for x in m.group(1).split(",")]
                _key = nums
                _key_fetched_at = time.monotonic()
                log.info(f"✅ Key найден (паттерн 4, len={length}): {_key[:8]}")
                return True

        log.warning("   Ключ не найден — попробуем логировать примеры массивов из JS")
        # Логируем первые 5 числовых массивов для диагностики
        examples = re.findall(r'\[(\d(?:,\d){10,})\]', js)[:5]
        for i, ex in enumerate(examples):
            nums = [int(x) for x in ex.split(",")]
            log.info(f"   Пример массива #{i+1} (len={len(nums)}): {nums[:10]}...")
        return False

    except Exception as e:
        log.warning(f"   Ошибка получения key: {e}")
        return False


def ensure_fallback():
    global _key, _key_fetched_at
    if not _key:
        # Известный ключ из Twitter JS (обновлять при 404)
        _key = [
            0, 3, 2, 1, 0, 2, 3, 1, 2, 0, 1, 3, 0, 1, 2, 3,
            1, 0, 3, 2, 3, 1, 0, 2, 2, 3, 1, 0, 1, 2, 0, 3,
            3, 0, 1, 2, 0, 3, 2, 1, 1, 3, 0, 2, 2, 0, 3, 1,
        ]
        _key_fetched_at = time.monotonic()
        log.warning(f"⚠️  Используем встроенный ключ ({len(_key)} элементов)")


def is_stale() -> bool:
    return not _key or (time.monotonic() - _key_fetched_at) > _KEY_TTL


# ── настоящий алгоритм (xclienttransaction) ─────────────────────────────────
_real = None                 # ClientTransaction с уже посчитанным animation_key
_real_at: float = 0.0        # когда успешно собран
_real_try_at: float = float("-inf")   # когда пробовали в последний раз (успех или нет)
REAL_TTL = float(os.getenv("TXID_REAL_TTL_SEC", str(4 * 3600)))
REAL_RETRY = float(os.getenv("TXID_RETRY_SEC", "1800"))
FIRST_RETRIES = (120.0, 300.0)       # пока настоящий ключ ни разу не собрался: повтор через 2 мин, затем через 5, дальше REAL_RETRY
_real_fail_n = 0
_real_logged_fallback = False


def real_ready() -> bool:
    return _real is not None


def real_is_stale() -> bool:
    """Пора пересобрать: ещё не собран/устарел, и с прошлой попытки прошло достаточно времени."""
    now = time.monotonic()
    wait = REAL_RETRY
    if _real is None and _real_fail_n and _real_fail_n <= len(FIRST_RETRIES):
        wait = FIRST_RETRIES[_real_fail_n - 1]
    if now - _real_try_at < wait:
        return False
    return _real is None or now - _real_at > REAL_TTL


_scan_last: float = float("-inf")
SCAN_EVERY = 2 * 3600.0          # перебор скриптов страницы — не чаще раза в 2 часа (это до 6 лишних запросов)
_diag_written = False


async def _find_ondemand_url(session, html: str) -> str:
    """URL файла ondemand.s. 1) запись в странице (как у библиотеки), 2) готовая ссылка в странице,
    3) манифест в скриптах страницы — для вариантов раскладки X, где в самом HTML записи нет."""
    import re as _re
    from x_client_transaction.constants import ON_DEMAND_FILE_REGEX, ON_DEMAND_FILE_URL, ON_DEMAND_HASH_PATTERN

    def from_text(text: str):
        m = ON_DEMAND_FILE_REGEX.search(text or "")
        if not m:
            return None
        h = _re.compile(ON_DEMAND_HASH_PATTERN.format(m.group(1))).search(text)
        return ON_DEMAND_FILE_URL.format(filename=h.group(1)) if h else None

    url = from_text(html)
    if url:
        return url
    m = _re.search(r"https://abs\.twimg\.com/[^\"'\s\\]*ondemand\.s\.[0-9A-Za-z]+\.js", html or "")
    if m:
        return m.group(0)

    global _scan_last
    if time.monotonic() - _scan_last < SCAN_EVERY:
        raise RuntimeError("ondemand.s нет в странице (перебор скриптов недавно уже был)")
    _scan_last = time.monotonic()
    srcs = _re.findall(r'<script[^>]+src="(https://abs\.twimg\.com/[^"]+\.js)"', html or "")
    srcs.sort(key=lambda u: (0 if "main" in u else 1, len(u)))
    for src in srcs[:6]:
        try:
            r = await session.get(src, headers={"accept": "*/*", "referer": "https://x.com/",
                                                "sec-fetch-dest": "script", "sec-fetch-mode": "cors",
                                                "sec-fetch-site": "cross-site"})
            url = from_text(getattr(r, "text", "") or "")
        except Exception as e:
            log.debug(f"tx-id: скрипт {src}: {e}")
            continue
        if url:
            log.info(f"tx-id: ondemand.s найден в скрипте {src.rsplit('/', 1)[-1]}")
            return url
    raise RuntimeError("ondemand.s не найден ни в странице, ни в её скриптах")


def _write_diag(html: str, status=None):
    """Один раз за запуск сохраняем «слепок» страницы без личных данных (только адреса скриптов и места, где
    встречается ondemand) в status/txid_diag_pN.json — по нему видно, чем эта страница отличается от рабочей."""
    global _diag_written
    if _diag_written:
        return
    _diag_written = True
    import re as _re
    try:
        digest = {
            "status": status, "bytes": len(html or ""), "ts": time.time(),
            "scripts": _re.findall(r'<script[^>]+src="([^"]+)"', html or "")[:40],
            "links": _re.findall(r'<link[^>]+href="(https://abs\.twimg\.com/[^"]+\.js)"', html or "")[:40],
            "ondemand_contexts": [html[max(0, m.start() - 80):m.end() + 80]
                                  for m in _re.finditer(r"ondemand", html or "", _re.I)][:6],
            "has": {k: (k in (html or "")) for k in ("twitter-site-verification", "loading-x-anim", "ondemand.s",
                                                      "x-web/x-web", "responsive-web/client-web")},
        }
        d = os.getenv("STATUS_DIR", "/app/status")
        path = os.path.join(d, f"txid_diag_p{os.getenv('PARSER_INDEX', '0')}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(digest, f, ensure_ascii=False, indent=1)
        log.warning(f"tx-id: слепок страницы сохранён в {path}")
    except Exception as e:
        log.debug(f"tx-id diag: {e}")


def _page_brief(html: str, status=None) -> str:
    """Что за страницу мы получили вместо /home (для лога при неудаче): размер, заголовок, нужные маркеры."""
    import re as _re
    m = _re.search(r"<title[^>]*>(.*?)</title>", html or "", _re.S | _re.I)
    title = (m.group(1).strip()[:60] if m else "—")
    return (f"HTTP {status}, {len(html or '')} байт, title={title!r}, "
            f"site-verification={'есть' if 'twitter-site-verification' in (html or '') else 'нет'}, "
            f"ondemand.s={'есть' if 'ondemand.s' in (html or '') else 'нет'}, "
            f"loading-x-anim={'есть' if 'loading-x-anim' in (html or '') else 'нет'}")


async def init_real(session, home_html: str, status=None) -> bool:
    """Собрать настоящий генератор по HTML страницы x.com/home и файлу ondemand.s (скачивается этой же сессией)."""
    global _real, _real_at, _real_try_at, _real_logged_fallback, _real_fail_n
    _real_try_at = time.monotonic()
    try:
        from bs4 import BeautifulSoup
        from x_client_transaction import ClientTransaction
        from x_client_transaction.utils import get_ondemand_file_url

        soup = BeautifulSoup(home_html, "html.parser")
        url = await _find_ondemand_url(session, home_html)
        r = await session.get(url, headers={
            "accept": "*/*", "referer": "https://x.com/",
            "sec-fetch-dest": "script", "sec-fetch-mode": "cors", "sec-fetch-site": "cross-site",
        })
        if getattr(r, "status_code", 200) != 200:
            raise RuntimeError(f"ondemand.s: HTTP {r.status_code}")
        ct = ClientTransaction(soup, r.text)
        ct.home_page_response = None          # страница и JS больше не нужны — не держим мегабайты в памяти
        ct.ondemand_file_response = None
        _real, _real_at = ct, time.monotonic()
        _real_logged_fallback = False
        _real_fail_n = 0
        log.info("🔑 x-client-transaction-id: настоящий алгоритм (ключ со страницы x.com)")
        return True
    except Exception as e:
        _real_fail_n += 1
        brief = _page_brief(home_html, status)
        _write_diag(home_html, status)
        if _real is None and not _real_logged_fallback:
            log.warning(f"⚠️  tx-id: настоящий алгоритм не собрался ({type(e).__name__}: {str(e)[:120]}); "
                        f"страница: {brief}. Работает синтетический генератор, повторю позже")
            _real_logged_fallback = True
        else:
            log.warning(f"tx-id: обновление не удалось ({type(e).__name__}: {str(e)[:80]}); страница: {brief}")
        return False


def generate(method: str, path: str) -> str:
    """x-client-transaction-id: настоящий алгоритм, если собран, иначе синтетический запасной."""
    if _real is not None:
        try:
            return _real.generate_transaction_id(method=method.upper(), path=path)
        except Exception as e:
            log.debug(f"tx_id real error: {e}")
    return _generate_synthetic(method, path)


def _generate_synthetic(method: str, path: str) -> str:
    """
    Запасной генератор: структура как у Twitter, но key_bytes случайные.
    70 байт: [random_byte] + XOR(key_bytes + time_bytes + sha256[:16] + filler, random_byte)
    Результат: base64 без padding (~94 символа).
    """
    try:
        time_now   = math.floor((time.time() * 1000 - 1_682_924_400_000) / 1000)
        time_bytes = [(time_now >> (i * 8)) & 0xFF for i in range(4)]
        hash_val   = hashlib.sha256(
            f"{method.upper()}!{path}!{time_now}obfiowerehiring".encode()
        ).digest()
        random_num = random.randint(0, 255)
        key_bytes  = [random.randint(0, 255) for _ in range(16)]
        filler     = [random.randint(0, 255) for _ in range(33)]
        payload    = key_bytes + time_bytes + list(hash_val[:16]) + filler
        raw = bytes([random_num] + [b ^ random_num for b in payload])
        return base64.b64encode(raw).decode().rstrip("=")
    except Exception as e:
        log.debug(f"tx_id error: {e}")
        return base64.b64encode(os.urandom(66)).decode().rstrip("=")
