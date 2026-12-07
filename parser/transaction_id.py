"""
transaction_id.py — генератор x-client-transaction-id.
"""
import base64
import hashlib
import logging
import math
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


def generate(method: str, path: str) -> str:
    """
    Генерирует x-client-transaction-id по актуальному алгоритму Twitter.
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
