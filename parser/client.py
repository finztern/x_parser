"""
client.py — HTTP клиент. После прогрева берёт ct0 из живой сессии.
"""
import asyncio
import json
import logging
import os
import time
from typing import Optional
from urllib.parse import urlparse

from curl_cffi.requests import AsyncSession

import rate_limiter
import transaction_id as txid

log = logging.getLogger(__name__)

BEARER_TOKEN = (
    "AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs"
    "%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
)

PROXY_URL    = os.getenv("HTTP_PROXY", "http://127.0.0.1:7890")
COOKIES_FILE = os.getenv("COOKIES_FILE", "/app/cookies/cookies_1.json")
DEBUG_REQ    = os.getenv("DEBUG_REQUESTS", "false").lower() == "true"

REMOVE_FIELDS = ["hostOnly", "session", "storeId", "id", "partitionKey"]
SAMESITE_MAP  = {"no_restriction": "None", "lax": "Lax", "strict": "Strict", "unspecified": "None"}


def load_cookies(path: str) -> list:
    try:
        with open(path) as f:
            raw = json.load(f)
        result = []
        for c in raw:
            c = dict(c)
            for field in REMOVE_FIELDS:
                c.pop(field, None)
            if "expirationDate" in c:
                c["expires"] = c.pop("expirationDate")
            if "domain" not in c:
                c["domain"] = ".x.com"
            ss = c.pop("sameSite", None) or "None"
            c["sameSite"] = SAMESITE_MAP.get(str(ss).lower(), "None")
            result.append(c)
        log.info(f"🍪 Загружено куки: {len(result)} шт. из {path}")
        return result
    except FileNotFoundError:
        log.error(f"❌ Файл куки не найден: {path}")
        return []
    except Exception as e:
        log.error(f"❌ Ошибка загрузки куки: {e}")
        return []


def _find_cookie(cookies: list, name: str) -> str:
    for c in cookies:
        if c.get("name") == name:
            return c.get("value", "")
    return ""


def _cookies_as_dict(cookies: list) -> dict:
    return {c["name"]: c["value"] for c in cookies if "name" in c and "value" in c}


def _get_session_cookie(session: AsyncSession, name: str) -> str:
    """Читает значение куки из живой сессии (по всем доменам)."""
    try:
        for cookie in session.cookies.jar:
            if cookie.name == name:
                return cookie.value
    except Exception:
        pass
    return ""


def _parse_quota_headers(headers, endpoint: str) -> None:
    """
    Читает x-rate-limit-remaining и x-rate-limit-reset из заголовков ответа
    и передаёт в rate_limiter для адаптивного throttle.
    """
    remaining_hdr = headers.get("x-rate-limit-remaining", "")
    reset_hdr     = headers.get("x-rate-limit-reset", "")
    if remaining_hdr.isdigit() and reset_hdr.isdigit():
        rate_limiter.update_quota(
            endpoint,
            remaining=int(remaining_hdr),
            reset_ts=float(reset_hdr),
        )


class TwitterClient:
    def __init__(self, cookies: list):
        self._cookies_list = cookies
        self._cookies_dict = _cookies_as_dict(cookies)
        self._csrf         = _find_cookie(cookies, "ct0")   # начальное значение из файла
        self._session: Optional[AsyncSession] = None
        log.info(f"   CSRF (из файла): {self._csrf[:16]}...")

    def _api_headers(self, url: str) -> dict:
        path  = urlparse(url).path
        tx_id = txid.generate("GET", path)
        return {
            "authorization":              f"Bearer {BEARER_TOKEN}",
            "x-csrf-token":               self._csrf,
            "x-client-transaction-id":    tx_id,
            "x-twitter-active-user":      "yes",
            "x-twitter-auth-type":        "OAuth2Session",
            "x-twitter-client-language":  "en",
            "content-type":               "application/json",
            "accept":                     "*/*",
            "accept-language":            "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
            "accept-encoding":            "gzip, deflate, br, zstd",
            "referer":                    "https://x.com/search?q=trump&src=typed_query&f=live",
            "origin":                     "https://x.com",
            "connection":                 "keep-alive",
            "sec-fetch-dest":             "empty",
            "sec-fetch-mode":             "cors",
            "sec-fetch-site":             "same-origin",
            "te":                         "trailers",
        }

    def _sync_csrf_from_session(self):
        """Синхронизирует x-csrf-token с актуальным ct0 из сессии."""
        live_ct0 = _get_session_cookie(self._session, "ct0")
        if live_ct0 and live_ct0 != self._csrf:
            log.info(f"   ct0 обновлён сессией: {live_ct0[:16]}...")
            self._csrf = live_ct0
        else:
            log.info(f"   ct0 не изменился: {self._csrf[:16]}...")

    async def _wait_for_proxy(self, max_wait: int = 30):
        log.info(f"⏳ Ожидаем VPN прокси {PROXY_URL}...")
        start = time.monotonic()
        while (time.monotonic() - start) < max_wait:
            try:
                async with AsyncSession(impersonate="chrome120") as s:
                    r = await s.get(
                        "http://www.gstatic.com/generate_204",
                        proxy=PROXY_URL,
                        timeout=3,
                    )
                    if r.status_code in (200, 204):
                        log.info("✅ VPN прокси готов")
                        return
            except Exception:
                pass
            await asyncio.sleep(2)
        log.warning("⚠️  VPN прокси не ответил за 30с — продолжаем")

    async def _warmup(self):
        """Прогрев: CF cookies + синхронизация ct0 + animation key."""
        log.info("🔥 Прогрев сессии (GET x.com/home)...")
        try:
            r = await self._session.get(
                "https://x.com/home",
                headers={
                    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "accept-language": "en-US,en;q=0.9",
                    "accept-encoding": "gzip, deflate, br, zstd",
                    "sec-fetch-dest": "document",
                    "sec-fetch-mode": "navigate",
                    "sec-fetch-site": "none",
                    "upgrade-insecure-requests": "1",
                    "connection": "keep-alive",
                },
                proxy=PROXY_URL,
                timeout=20,
            )
            all_cookies = {c.name: c.value for c in self._session.cookies.jar}
            cf_names = [k for k in all_cookies if "cf" in k.lower()]
            log.info(f"   Статус: {r.status_code} | CF cookies: {cf_names}")

            if "__cf_bm" in all_cookies:
                log.info("✅ __cf_bm получен — Cloudflare прошли")

            self._sync_csrf_from_session()
            await asyncio.sleep(1.5)

        except Exception as e:
            log.warning(f"⚠️  Прогрев CF не удался: {e}")

        got_key = await txid.fetch_key(self._session)
        if not got_key:
            txid.ensure_fallback()

    async def __aenter__(self):
        await self._wait_for_proxy()
        self._session = AsyncSession(
            impersonate="chrome120",
            cookies=self._cookies_dict,
        )
        await self._warmup()
        return self

    async def __aexit__(self, *args):
        if self._session:
            await self._session.close()

    async def get(
        self,
        url: str,
        params: dict,
        endpoint_key: str = "search",
        retries: int = 3,
    ) -> Optional[dict]:
        if txid.is_stale():
            await txid.fetch_key(self._session)
            if txid.is_stale():
                txid.ensure_fallback()

        for attempt in range(retries):
            await rate_limiter.throttle(endpoint_key)
            headers = self._api_headers(url)

            if DEBUG_REQ:
                log.info(f"[DEBUG] GET {url}")
                log.info(f"[DEBUG] csrf: {self._csrf[:20]}...")
                log.info(f"[DEBUG] tx-id: {headers['x-client-transaction-id'][:40]}...")

            try:
                resp = await self._session.get(
                    url,
                    params=params,
                    headers=headers,
                    proxy=PROXY_URL,
                    timeout=30,
                )

                if DEBUG_REQ:
                    log.info(f"[DEBUG] HTTP {resp.status_code} | body({len(resp.text)}): {resp.text[:400]}")

                if resp.status_code == 200:
                    # Читаем квоту из каждого успешного ответа — основа адаптивного throttle
                    _parse_quota_headers(resp.headers, endpoint_key)

                    try:
                        data = resp.json()
                    except Exception:
                        log.error(f"❌ JSON parse error: {resp.text[:200]}")
                        return None
                    errors = data.get("errors", [])
                    if errors:
                        codes = [e.get("code") for e in errors]
                        if 88 in codes:
                            # GraphQL rate limit — берём reset из заголовков если есть
                            reset_hdr = resp.headers.get("x-rate-limit-reset", "")
                            wait = max(int(reset_hdr) - int(time.time()), 60) if reset_hdr.isdigit() else 120
                            await rate_limiter.backoff(endpoint_key, wait)
                            continue
                        log.debug(f"GraphQL errors: {errors[:2]}")
                    return data

                elif resp.status_code == 429:
                    reset_hdr = resp.headers.get("x-rate-limit-reset", "")
                    wait = max(int(reset_hdr) - int(time.time()), 60) if reset_hdr.isdigit() else 120
                    await rate_limiter.backoff(endpoint_key, wait)
                    continue

                elif resp.status_code == 403:
                    log.error(f"❌ 403 | {resp.text[:300]}")
                    self._sync_csrf_from_session()
                    await self._warmup()
                    await asyncio.sleep(15)

                elif resp.status_code == 404:
                    log.error(f"❌ 404 | {url}")
                    log.error(f"   body: '{resp.text[:300]}'")
                    log.error(f"   headers: {dict(list(resp.headers.items())[:8])}")
                    return None

                else:
                    log.warning(f"⚠️  HTTP {resp.status_code}: {resp.text[:200]}")
                    await asyncio.sleep(10 * (attempt + 1))

            except Exception as e:
                log.error(f"❌ (попытка {attempt+1}/{retries}): {type(e).__name__}: {e}")
                await asyncio.sleep(15)

        return None
