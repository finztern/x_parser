"""
main.py — GQL parser (httpx) → pipeline

Rate limit (подтверждено HAR-анализом):
  - limit = 50 запросов / 900с окно
  - Каждый запрос (включая cursor-пагинацию) засчитывается
  - slots = CURSOR_PAGES + 1 (верно)
  - window = 900с фиксированно (заголовки дают точное значение только в конце окна)
  - RATE_RESET_SAFETY = 7с (запас на задержку VPN)

Формулы:
  round_interval = (900 - 7) × slots / 50
  stagger_step   = round_interval / TOTAL_PARSERS
"""

import asyncio
import json
import logging
import os
import random
import signal
import sys
import time
from datetime import datetime, timezone
from urllib.parse import quote_plus, urlparse

import aiohttp
import httpx

import jitter
import quiet
import hubresolve
hubresolve.apply()   # NODE=… → прокси ноды из vpnhub (до чтения HTTP_PROXY ниже и в client.py)

try:  # TLS/HTTP2-отпечаток настоящего Chrome (режим с meta_N.json)
    from curl_cffi import requests as cffi_requests
    from curl_cffi.requests import exceptions as cffi_exc
except Exception:  # pragma: no cover
    cffi_requests = None
    cffi_exc = None

from fpmeta import load_fingerprint
from telemetry import Telemetry
from dedup import Claims
import cadence
from cadence import Cadence

from extractors import auth_error_hint, extract_search_timeline
from endpoints import (
    search_timeline_params,
    search_timeline_post_body,
    url_search,
)
import transaction_id as txid
from transaction_id import generate as generate_transaction_id

# ── Конфиг ──────────────────────────────────────────────────────────────────
COOKIES_FILE   = os.getenv("COOKIES_FILE",            "/app/cookies/cookies_1.json")
PROXY_URL      = os.getenv("HTTP_PROXY",              "http://127.0.0.1:7890")
TARGET_URL     = os.getenv("TARGET_URL",              "http://192.168.0.101:9000/store_item")
MAIN_QUERY     = os.getenv("MAIN_QUERY",              "filter:replies lang:en")
MAX_AGE_SEC    = int(os.getenv("MAX_TWEET_AGE_SEC",   "10"))
MIN_TEXT_LEN   = int(os.getenv("MIN_TEXT_LEN",        "7"))
# Сколько твитов просить у X за один запрос (веб-клиент просит 20). Больше 20 — эксперимент:
# X может вернуть меньше/отклонить запрос; смотри «в среднем N на ответ» в панели.
SEARCH_COUNT   = max(5, min(100, int(os.getenv("SEARCH_COUNT", "20"))))
# collected_at в UTC отправляет сам парсер (иначе его ставит коллектор по своим часам). Выключить: SEND_COLLECTED_AT=0
SEND_COLLECTED_AT = os.getenv("SEND_COLLECTED_AT", "1").lower() not in ("0", "false", "no", "off")

# Cursor-страницы после первой. Каждая тратит 1 rate-limit слот.
# Итого slots = CURSOR_PAGES + 1 слотов на раунд.
CURSOR_PAGES = int(os.getenv("CURSOR_PAGES", "4"))

PARSER_INDEX  = int(os.getenv("PARSER_INDEX",  "1"))
TOTAL_PARSERS = int(os.getenv("TOTAL_PARSERS", "41"))

# Разные запросы для разных аккаунтов: QUERIES="запрос A||запрос B||запрос C".
# Парсер N берёт запрос номер (N-1) % число_запросов. Нужно, когда один поток исчерпан
# (аккаунты видят одни и те же твиты) — разные запросы смотрят в РАЗНЫЕ срезы поиска.
QUERIES = [q.strip() for q in os.getenv("QUERIES", "").split("||") if q.strip()]
QGROUP = 0
if QUERIES:
    QGROUP = (PARSER_INDEX - 1) % len(QUERIES)
    MAIN_QUERY = QUERIES[QGROUP]
# Аккаунт, получивший подряд столько 401/403 (suspended/locked/протух токен), уходит на паузу
QUARANTINE_AFTER = int(os.getenv("QUARANTINE_AFTER", "3"))
QUARANTINE_SEC   = int(os.getenv("QUARANTINE_SEC", "1800"))

# Размер окна Twitter SearchTimeline (секунды).
# Подтверждён из заголовков: 900с = 15 минут.
# Не меняй без HAR-анализа.
RATE_WINDOW = 900.0

# Запас до конца окна (секунды) — учитывает задержку VPN.
RATE_RESET_SAFETY = float(os.getenv("RATE_RESET_SAFETY", "7"))

# Реальный лимит Twitter SearchTimeline = 50.
# Заголовок иногда возвращает 187, но 429 приходит после ~50 запросов.
RATE_LIMIT_REAL = 50

BEARER_TOKEN = "AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"

logging.basicConfig(
    level=getattr(logging, os.getenv("LOG_LEVEL", "INFO")),
    format="%(asctime)s %(message)s",
    datefmt="%H:%M:%S",
    handlers=[logging.StreamHandler(sys.stderr)],
    force=True,
)
TIMEOUT_EXC = (httpx.TimeoutException,) + ((cffi_exc.Timeout,) if cffi_exc else ())

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("aiohttp").setLevel(logging.WARNING)
log = logging.getLogger(__name__)

SEND_TIMEOUT_SEC = float(os.getenv("SEND_TIMEOUT_SEC", "8"))

# Дедупликация между аккаунтами и автоподстройка интервала (см. dedup.py / adaptive.py)
DEDUP    = os.getenv("DEDUP", "1").lower() not in ("0", "false", "no", "off")
# Расписание опроса: аккаунты опрашивают X по очереди с равным шагом (см. cadence.py)
#   grid — равномерная очередь на максимальной допустимой скорости (по умолчанию: лучший охват и свежесть)
#   auto — то же, но шаг подстраивается под поток комментариев (экономит запросы при слабом потоке)
#   off  — старое поведение (каждый аккаунт по своему таймеру)
CADENCE = os.getenv("CADENCE", "grid").lower()
if CADENCE not in ("grid", "auto", "off"):
    CADENCE = "grid"
if CADENCE == "auto" and not DEDUP:
    CADENCE = "grid"        # auto считает скорость по замкам дедупликации
# Режим auto: макс. средний промежуток между запросами ВСЕХ аккаунтов вместе (держит свежесть)
MAX_GLOBAL_SPACING_SEC = float(os.getenv("MAX_GLOBAL_SPACING_SEC", "4"))

_stats = {
    "sent": 0,
    "rejected": 0,
    "errors": 0,
    "start": 0.0,
    "skipped_age": 0,
    "rounds": 0,
    "fresh": 0,      # свежие твиты, прошедшие фильтры
    "dup": 0,        # из них уже взятые другим аккаунтом
}

_tm = Telemetry(int(os.getenv("PARSER_INDEX", "1")))   # статус для панели (dashboard.sh)
_claims = Claims(enabled=DEDUP)                         # общий «замок» на твит между аккаунтами
_cadence = Cadence(int(os.getenv("PARSER_INDEX", "1")), mode=CADENCE,
                   base_interval_fn=lambda: _limiter.round_interval(),
                   max_spacing=MAX_GLOBAL_SPACING_SEC)

_comment_no: int = 0
_comment_lock = asyncio.Lock()


def _is_debug() -> bool:
    return log.isEnabledFor(logging.DEBUG)


def _norm_headers(headers) -> dict:
    if headers is None:
        return {}
    return {str(k).lower(): v for k, v in headers.items()}


# ── Rate Limiter ──────────────────────────────────────────────────────────────
class HeaderRateLimiter:
    """
    Равномерно распределяет раунды по окну.

    Формула (фиксированная, без шума):
      slots          = CURSOR_PAGES + 1
      round_interval = (RATE_WINDOW - RATE_RESET_SAFETY) × slots / RATE_LIMIT_REAL
      stagger_step   = round_interval / TOTAL_PARSERS

    С CURSOR_PAGES=4, RATE_LIMIT_REAL=50, RATE_WINDOW=900:
      slots=5, interval=(900-7)×5/50=89.3с
      10 раундов × 100 твитов = 1000 твитов/окно/парсер

    После 429: восстанавливаем стаггер — parser N ждёт reset + N×stagger_step.
    """

    MIN_INTERVAL = float(os.getenv("RATE_MIN_INTERVAL_SEC", "1"))

    def __init__(self):
        self.limit        = RATE_LIMIT_REAL
        self.remaining    = RATE_LIMIT_REAL
        self.reset_at     = 0.0
        self._from_server = False

    def update(self, headers):
        h = _norm_headers(headers)
        try:
            # Читаем заголовки для логирования и определения reset_at
            if "x-rate-limit-limit" in h:
                self.limit = max(1, int(h["x-rate-limit-limit"]))
                self._from_server = True
            if "x-rate-limit-remaining" in h:
                self.remaining = max(0, int(h["x-rate-limit-remaining"]))
                self._from_server = True
            if "x-rate-limit-reset" in h:
                self.reset_at = float(h["x-rate-limit-reset"])
                self._from_server = True
        except (TypeError, ValueError):
            pass

    def slots(self) -> int:
        return CURSOR_PAGES + 1

    def round_interval(self) -> float:
        """(window - safety) × slots / real_limit"""
        s = self.slots()
        return max(
            self.MIN_INTERVAL * s,
            (RATE_WINDOW - RATE_RESET_SAFETY) * s / RATE_LIMIT_REAL,
        )

    def stagger_step(self) -> float:
        return self.round_interval() / max(1, TOTAL_PARSERS)

    def reset_in(self) -> float:
        return max(0.0, self.reset_at - time.time())

    async def wait_for_round(self):
        now = time.time()

        if self.remaining <= 0 and self.reset_at > now:
            base  = max(1.0, self.reset_at - now + RATE_RESET_SAFETY)
            extra = (PARSER_INDEX - 1) * self.stagger_step()
            total = base + extra
            log.warning(f"ERR rate rem=0 sleep {total:.0f}s (base={base:.0f}s stagger={extra:.0f}s)")
            await asyncio.sleep(total)
            return

        if not self._from_server:
            await asyncio.sleep(self.MIN_INTERVAL * random.uniform(0.9, 1.1))
            return

        t_next = _cadence.next_poll_time(now)          # общая очередь аккаунтов (cadence.py)
        if t_next is not None:
            await asyncio.sleep(min(max(0.0, t_next - time.time()), 300.0))
            return

        interval = self.round_interval()
        wait     = interval * random.uniform(1.0, 1.0 + 0.6 * jitter.JITTER_PCT)
        log.debug(
            f"rate wait {wait:.1f}s "
            f"(window={RATE_WINDOW}s limit={self.limit}/real={RATE_LIMIT_REAL} "
            f"rem={self.remaining} slots={self.slots()} interval={interval:.1f}s)"
        )
        await asyncio.sleep(wait)

    async def sleep_for_429(self, resp=None):
        base = 120.0
        if resp is not None:
            h = _norm_headers(resp.headers)
            ra = h.get("retry-after")
            if ra:
                try:
                    base = float(ra)
                except ValueError:
                    pass
            elif "x-rate-limit-reset" in h:
                try:
                    base = max(1.0, float(h["x-rate-limit-reset"]) - time.time() + RATE_RESET_SAFETY)
                except ValueError:
                    pass

        extra = (PARSER_INDEX - 1) * self.stagger_step()
        total = base + extra
        log.warning(f"ERR 429 sleep {total:.0f}s (base={base:.0f}s stagger={extra:.0f}s)")
        await asyncio.sleep(total)


_limiter = HeaderRateLimiter()


def _startup_stagger_delay_sec() -> float:
    if TOTAL_PARSERS <= 0 or PARSER_INDEX < 1:
        return 0.0
    idx    = max(1, min(PARSER_INDEX, TOTAL_PARSERS))
    step   = _limiter.round_interval() / TOTAL_PARSERS
    base   = (idx - 1) * step
    jitter = random.uniform(0, step * 0.05)
    return base + jitter


# ── XSearcher ─────────────────────────────────────────────────────────────────
class XSearcher:
    def __init__(self, cookies, proxy, fp=None):
        self._cookies = cookies
        self._proxy   = proxy
        self._csrf    = cookies.get("ct0", "")
        self._session = None
        self._auth_hint = ""
        self._fp      = fp   # отпечаток из meta_N.json или None (старый режим)

    def _nav_headers(self):
        """Навигация (прогрев: открытие x.com/home как страницы). Порядок — как у Chrome."""
        fp = self._fp
        return {
            "sec-ch-ua":                 fp["sec_ch_ua"],
            "sec-ch-ua-mobile":          fp["sec_ch_ua_mobile"],
            "sec-ch-ua-platform":        fp["sec_ch_ua_platform"],
            "upgrade-insecure-requests": "1",
            "user-agent":                fp["user_agent"],
            "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
            "sec-fetch-site":            "none",
            "sec-fetch-mode":            "navigate",
            "sec-fetch-user":            "?1",
            "sec-fetch-dest":            "document",
            "accept-encoding":           "gzip, deflate, br, zstd",
            "accept-language":           fp["accept_language"],
            "priority":                  "u=0, i",
        }

    def _headers(self):
        if self._fp:
            # XHR веб-клиента X. Сессия создана с default_headers=False, поэтому уходит ровно
            # этот набор и в этом порядке (как в DevTools у настоящего Chrome).
            fp = self._fp
            return {
                "accept":                    "*/*",
                "accept-encoding":           "gzip, deflate, br, zstd",
                "accept-language":           fp["accept_language"],
                "authorization":             f"Bearer {BEARER_TOKEN}",
                "content-type":              "application/json",
                "origin":                    "https://x.com",
                "referer":                   "https://x.com/",
                "sec-ch-ua":                 fp["sec_ch_ua"],
                "sec-ch-ua-mobile":          fp["sec_ch_ua_mobile"],
                "sec-ch-ua-platform":        fp["sec_ch_ua_platform"],
                "sec-fetch-dest":            "empty",
                "sec-fetch-mode":            "cors",
                "sec-fetch-site":            "same-site",      # x.com → api.x.com
                "user-agent":                fp["user_agent"],
                "x-client-transaction-id":   "",          # значение подставляет search_once
                "x-csrf-token":              self._csrf,
                "x-twitter-active-user":     "yes",
                "x-twitter-auth-type":       "OAuth2Session",
                "x-twitter-client-language": fp["client_language"],
                "priority":                  "u=1, i",
            }
        return {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            "Accept":                     "*/*",
            "Accept-Language":            "en-US,en;q=0.9",
            "Accept-Encoding":            "gzip, deflate",
            "Referer":                    "https://x.com/",
            "Origin":                     "https://x.com",
            "content-type":               "application/json",
            "x-twitter-auth-type":        "OAuth2Session",
            "x-csrf-token":               self._csrf,
            "x-twitter-client-language":  "en",
            "x-twitter-active-user":      "yes",
            "authorization":              f"Bearer {BEARER_TOKEN}",
            "Connection":                 "keep-alive",
            "Sec-Fetch-Dest":             "empty",
            "Sec-Fetch-Mode":             "cors",
            "Sec-Fetch-Site":             "same-site",
            "TE":                         "trailers",
        }

    async def _wait_vpn(self):
        for _ in range(25):
            try:
                async with httpx.AsyncClient(proxy=self._proxy, timeout=4) as s:
                    r = await s.get("http://www.gstatic.com/generate_204")
                    if r.status_code in (200, 204):
                        return True
            except Exception:
                pass
            await asyncio.sleep(1.5)
        log.warning("ERR VPN timeout")
        return False

    async def _warmup(self):
        try:
            r = await self._session.get(
                "https://x.com/home",
                headers=(self._nav_headers() if self._fp
                         else {"accept": "text/html,application/xhtml+xml,*/*;q=0.8"}),
            )
            await txid.init_real(self._session, r.text, getattr(r, "status_code", None))      # настоящий x-client-transaction-id по этой странице
        except Exception as e:
            log.warning(f"ERR warmup {e}")

    async def verify_cookies(self):
        ct0  = self._cookies.get("ct0", "")
        auth = self._cookies.get("auth_token", "")
        if ct0 and len(ct0) > 20 and auth and len(auth) > 10:
            return True
        log.error("ERR cookies")
        return False

    def _resp_snippet(self, resp, limit=200):
        t = (resp.text or "").strip()
        if t:
            return t[:limit]
        raw = resp.content or b""
        if not raw:
            h = resp.headers or {}
            return f"<empty> cf-ray={h.get('cf-ray')!r}"
        try:
            return raw[:limit].decode("utf-8", errors="replace")
        except Exception:
            return repr(raw[:100])

    async def _parse_resp(self, resp) -> tuple[list, str | None]:
        try:
            data = resp.json()
            self._auth_hint = ""
            if isinstance(data, dict) and data.get("errors"):
                log.warning(f"ERR graphql {data.get('errors')[:1]}")
                self._auth_hint = auth_error_hint(data)
            return extract_search_timeline(data)
        except Exception as e:
            log.error(f"ERR json {e}")
            return [], None

    @staticmethod
    def _set_referer(h: dict, query: str):
        """Настоящий клиент шлёт поисковые XHR с referer страницы поиска, а не главной."""
        ref = f"https://x.com/search?q={quote_plus(query)}&src=typed_query&f=live"
        for k in ("referer", "Referer"):
            if k in h:
                h[k] = ref

    async def search_once(self, query: str, cursor: str | None = None) -> tuple[list, str | None, bool]:
        url  = url_search()
        path = urlparse(url).path
        if txid.real_is_stale():          # раз в несколько часов «перезагружаем страницу» — как живой клиент
            await self._warmup()
        h    = dict(self._headers())
        h["x-client-transaction-id"] = generate_transaction_id("GET", path)
        self._set_referer(h, query)

        try:
            resp = await self._session.get(
                url,
                params=search_timeline_params(query, count=SEARCH_COUNT, cursor=cursor),
                headers=h,
            )
        except TIMEOUT_EXC:
            log.warning("ERR timeout GET")
            _tm.search_error("timeout")
            return [], None, False
        except Exception as e:
            log.warning(f"ERR GET {e}")
            _tm.search_error("network")
            return [], None, False

        # Обновляем remaining из заголовков при каждом запросе
        _limiter.update(resp.headers)

        if resp.status_code == 200:
            tweets, cur = await self._parse_resp(resp)
            if self._auth_hint and not tweets:     # HTTP 200, но аккаунт заблокирован/протух → карантин, а не долбёжка
                _tm.search_error(403, self._auth_hint)
                return [], None, False
            _tm.search_ok(len(tweets))
            return tweets, cur, False

        text_low = (resp.text or "").lower()
        if resp.status_code == 429 or "rate limit exceeded" in text_low:
            _tm.search_429()
            return [], None, True

        if resp.status_code == 404 or not (resp.text or "").strip():
            h2 = dict(self._headers())
            h2["x-client-transaction-id"] = generate_transaction_id("POST", path)
            self._set_referer(h2, query)
            try:
                resp2 = await self._session.post(
                    url,
                    json=search_timeline_post_body(query, count=SEARCH_COUNT, cursor=cursor),
                    headers=h2,
                )
            except Exception as e:
                log.warning(f"ERR POST {e}")
                _tm.search_error("network")
                return [], None, False
            _limiter.update(resp2.headers)
            if resp2.status_code == 200:
                tweets, cur = await self._parse_resp(resp2)
                if self._auth_hint and not tweets:
                    _tm.search_error(403, self._auth_hint)
                    return [], None, False
                _tm.search_ok(len(tweets))
                return tweets, cur, False
            if resp2.status_code == 429 or "rate limit exceeded" in (resp2.text or "").lower():
                _tm.search_429()
                return [], None, True
            resp = resp2

        body = (resp.text or "")[:800]
        hint = None
        if '"code":64' in body or "suspended" in body.lower():
            hint = "suspended"
        elif '"code":326' in body or "locked" in body.lower():
            hint = "locked"
        _tm.search_error(resp.status_code, hint)
        log.error(f"ERR HTTP {resp.status_code} {self._resp_snippet(resp)}")
        await asyncio.sleep(10)
        return [], None, False

    async def __aenter__(self):
        await self._wait_vpn()
        if self._fp and cffi_requests is not None:
            self._session = cffi_requests.AsyncSession(
                impersonate=self._fp["impersonate"],
                proxies={"http": self._proxy, "https": self._proxy},
                cookies=self._cookies,
                timeout=35,
                allow_redirects=True,
                default_headers=False,   # никаких «навигационных» заголовков в XHR
            )
        else:
            self._session = httpx.AsyncClient(
                proxy=self._proxy,
                cookies=self._cookies,
                timeout=35,
                follow_redirects=True,
            )
        await self._warmup()
        return self

    async def __aexit__(self, *_):
        if self._session:
            closer = getattr(self._session, "aclose", None) or self._session.close
            await closer()


# ── Sender ────────────────────────────────────────────────────────────────────
class Sender:
    def __init__(self, url):
        self.url      = url
        self._session = None

    async def __aenter__(self):
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        return self

    async def __aexit__(self, *_):
        if self._session:
            await self._session.close()

    async def send(self, item) -> bool:
        try:
            payload = {k: v for k, v in item.items() if not k.startswith("_")}   # служебные ключи не отправляем
            async with self._session.post(self.url, json=payload) as resp:
                if 200 <= resp.status < 300:
                    _stats["sent"] += 1
                    _tm.sent(item.get("external_id"))
                    return True
                else:
                    _stats["rejected"] += 1
                    _tm.rejected()
                    if _stats["rejected"] <= 3 or _stats["rejected"] % 50 == 0:
                        log.warning(f"ERR collector HTTP {resp.status}")
        except Exception as e:
            _stats["errors"] += 1
            _tm.collector_error()
            if _stats["errors"] <= 3 or _stats["errors"] % 50 == 0:
                log.warning(f"ERR collector {e}")
        return False


# ── Processing ────────────────────────────────────────────────────────────────
async def _process_tweets(tweets: list, sender: Sender, now: datetime | None = None):
    ok = 0
    skipped_age = 0
    if now is None:
        now = datetime.now(timezone.utc)
    _tm.fetched(len(tweets))
    for tweet in tweets:
        age_sec = None
        try:
            created = datetime.fromisoformat(tweet["created_at"].replace("Z", "+00:00"))
            age_sec = (now - created).total_seconds()
            if age_sec > MAX_AGE_SEC:
                skipped_age += 1
                _tm.old()
                continue
        except Exception:
            age_sec = None

        content = (tweet.get("_plain") or tweet.get("content") or "").strip()   # длина — по тексту без дописанных ссылок
        if len(content) < MIN_TEXT_LEN:
            _tm.short()
            continue

        if _is_debug():
            async with _comment_lock:
                global _comment_no
                _comment_no += 1
                n = _comment_no
            age_str = f"{age_sec:.0f}s" if age_sec is not None else "?"
            log.debug(f"[{n}] {age_str} @{tweet.get('username')} — {content[:80]}")

        _stats["fresh"] += 1
        tid = tweet.get("external_id")
        if DEDUP and tid and not _claims.claim(tid):
            _stats["dup"] += 1          # этот твит уже взял другой аккаунт
            _tm.dup()
            continue
        if age_sec is not None:
            _tm.captured(age_sec)

        if SEND_COLLECTED_AT:
            # время сбора — всегда UTC (не локальное время сервера), в том же виде, что и created_at
            tweet["collected_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        try:
            delivered = await asyncio.wait_for(sender.send(tweet), timeout=SEND_TIMEOUT_SEC)
            ok += 1
            if delivered is False and DEDUP and tid:
                _claims.release(tid)    # коллектор не принял — пусть отправит другой аккаунт
        except asyncio.TimeoutError:
            log.warning(f"ERR collector timeout {SEND_TIMEOUT_SEC}s")
            if DEDUP and tid:
                _claims.release(tid)
        except Exception as e:
            log.warning(f"ERR send {e}")
            if DEDUP and tid:
                _claims.release(tid)
    return ok, skipped_age


QUIET_HOURS      = os.getenv("QUIET_HOURS", "").strip()
QUIET_TZ         = os.getenv("QUIET_TZ", "").strip()
QUIET_JITTER_MIN = int(os.getenv("QUIET_JITTER_MIN", "40"))


def _fp_tz(searcher) -> str:
    fp = getattr(searcher, "_fp", None) or {}
    return fp.get("tz") or ""


# ── Search loop ───────────────────────────────────────────────────────────────
async def _rest(until: float, why: str):
    """Аккаунт отдыхает до момента until (unix): не опрашивает X, в панели состояние quiet, из очереди выпадает."""
    log.info(f"[p{PARSER_INDEX}] {why} до {datetime.fromtimestamp(until).strftime('%H:%M')} — не опрашиваю")
    _tm.quiet_until = until
    while time.time() < until:
        _tm.flush()
        await asyncio.sleep(min(60.0, max(1.0, until - time.time())))
    _tm.quiet_until = 0.0


async def _rest_plan():
    """Аккаунт отдыхает или в резерве по общему плану (planner.py); выходит на смену, когда план поставит его в работу."""
    info = _cadence.rest_info()
    if info is None:
        return
    log.info(f"[p{PARSER_INDEX}] {info[1]} до {datetime.fromtimestamp(info[0]).strftime('%H:%M')} — не опрашиваю")
    while info is not None:
        _tm.quiet_until = info[0]
        await asyncio.sleep(15.0)
        info = _cadence.rest_info()
    _tm.quiet_until = 0.0
    log.info(f"[p{PARSER_INDEX}] выхожу на смену по плану")


_brk_rng = random.Random(f"brk{PARSER_INDEX}")


async def search_loop(searcher: XSearcher, sender: Sender):
    round_n = 0
    next_break_at = time.time() + jitter.next_break_in(_brk_rng)
    prev_round_started = 0.0           # для лога: фактический промежуток между опросами
    log.info(f"[p{PARSER_INDEX}] dedup={'on' if DEDUP else 'off'} cadence={CADENCE} "
             f"count={SEARCH_COUNT} макс.возраст={MAX_AGE_SEC}с запрос#{QGROUP + 1}/{max(1, len(QUERIES))}: {MAIN_QUERY[:60]}")

    while True:
        try:
            if QUARANTINE_SEC > 0 and _tm.consec_auth >= QUARANTINE_AFTER:
                what = _tm.auth_hint or f"HTTP {_tm.last_auth_status}"
                log.error(f"[p{PARSER_INDEX}] аккаунт не авторизован ({what} ×{_tm.consec_auth}) — "
                          f"пауза {QUARANTINE_SEC // 60} мин, затем одна проверка")
                _tm.flush()
                await asyncio.sleep(QUARANTINE_SEC)
                _tm.consec_auth = max(0, QUARANTINE_AFTER - 1)   # после паузы — одна проба
                continue

            if QUIET_HOURS:
                qe = quiet.quiet_end(datetime.now(timezone.utc), QUIET_HOURS, QUIET_TZ or _fp_tz(searcher),
                                     key=f"p{PARSER_INDEX}", jitter_min=QUIET_JITTER_MIN)
                if qe is not None:
                    await _rest(qe.timestamp(), "тихие часы")
                    next_break_at = time.time() + jitter.next_break_in(_brk_rng)
                    continue

            if next_break_at and time.time() >= next_break_at:      # «человеческий» перерыв
                await _rest(time.time() + jitter.break_length(_brk_rng), "перерыв")
                next_break_at = time.time() + jitter.next_break_in(_brk_rng)
                continue

            if _cadence.plan_on:                                     # автоплан: смена / отдых / резерв
                if _cadence.rest_info() is not None:
                    await _rest_plan()
                    next_break_at = time.time() + jitter.next_break_in(_brk_rng)
                    continue

            await _limiter.wait_for_round()

            round_n += 1
            _stats["rounds"] += 1
            round_started = time.monotonic()
            sent_before   = _stats["sent"]
            fresh_before  = _stats["fresh"]
            dup_before    = _stats["dup"]
            now_fetched   = datetime.now(timezone.utc)

            tweets, cursor, got_429 = await searcher.search_once(MAIN_QUERY, cursor=None)
            if got_429:
                await _limiter.sleep_for_429()
                continue

            processed, skipped = await _process_tweets(tweets, sender, now=now_fetched)
            _stats["skipped_age"] += skipped
            pages_done = 1
            total_raw  = len(tweets)

            if CURSOR_PAGES > 0:
                for _ in range(CURSOR_PAGES):
                    if cursor is None:
                        break
                    if _limiter.remaining <= 0:
                        break

                    next_tweets, cursor, got_429 = await searcher.search_once(MAIN_QUERY, cursor=cursor)

                    if got_429:
                        await _limiter.sleep_for_429()
                        cursor = None
                        break

                    if not next_tweets:
                        break

                    p, s = await _process_tweets(next_tweets, sender, now=now_fetched)
                    processed            += p
                    _stats["skipped_age"] += s
                    total_raw            += len(next_tweets)
                    pages_done           += 1

                    if p == 0 and len(next_tweets) < 5:
                        break

            queue_n = len(_cadence.members) if _cadence.ready() else 0
            own_interval = (_cadence.delta * queue_n) if queue_n else _limiter.round_interval()
            round_fresh, round_dup = _stats["fresh"] - fresh_before, _stats["dup"] - dup_before
            _tm.set_info(interval=round(own_interval, 1), cadence=(CADENCE if queue_n else "off"),
                         queue=queue_n, delta=round(_cadence.delta or 0, 2),
                         overlap=round(round_dup / round_fresh, 3) if round_fresh else None)

            round_elapsed = max(0.001, time.monotonic() - round_started)
            sent_delta    = _stats["sent"] - sent_before
            inst_per_sec  = sent_delta / round_elapsed
            elapsed       = max(0.1, time.monotonic() - _stats["start"])
            per_sec       = _stats["sent"] / elapsed

            gap = (round_started - prev_round_started) if prev_round_started else 0.0
            prev_round_started = round_started
            log.info(
                f"[p{PARSER_INDEX}] раунд={round_n} "
                f"страниц={pages_done} твитов={total_raw} обработано={processed} "
                f"⏳возраст={_stats['skipped_age']} "
                f"📤отправлено={_stats['sent']} ♻️отклонено={_stats['rejected']} "
                f"❌ошибки={_stats['errors']} "
                f"лимит={_limiter.remaining}/{_limiter.limit} "
                f"цикл={own_interval:.1f}с пауза_факт={gap:.1f}с очередь={queue_n}×{(_cadence.delta or 0):.2f}с "
                f"дублей_отсечено={_stats['dup']} "
                f"скорость={per_sec:.2f}/с мгновенная={inst_per_sec:.2f}/с"
                + (f" пул={_cadence.r_cap:.1f}/с(цель {cadence.TARGET_RATE:g})"
                   if cadence.TARGET_RATE > 0 and _cadence.r_cap is not None else "")
            )

        except asyncio.CancelledError:
            break
        except Exception as e:
            log.error(f"ERR loop {e}", exc_info=True)
            await asyncio.sleep(30)


# ── Проверка: страна выходного IP совпадает с той, где делался логин ──────────────
async def _check_exit_country(expected_cc: str):
    try:
        async with httpx.AsyncClient(proxy=PROXY_URL, timeout=8) as s:
            d = (await s.get("http://ip-api.com/json/?fields=status,countryCode,query")).json()
        cc = d.get("countryCode")
        if cc and cc != expected_cc:
            log.warning(f"[p{PARSER_INDEX}] ⚠️ страна выходного IP {cc} ({d.get('query')}), "
                        f"а логин был из {expected_cc} — нода изменилась? Перелогинься или проверь ноду")
        elif cc:
            log.info(f"[p{PARSER_INDEX}] exit IP {d.get('query')} ({cc}) — совпадает с логином")
    except Exception as e:
        log.debug(f"exit-country check skipped: {e}")


# ── Main ──────────────────────────────────────────────────────────────────────
async def _main():
    try:
        with open(COOKIES_FILE) as f:
            raw = json.load(f)
        cookies_dict = {c["name"]: c["value"] for c in raw if "name" in c and "value" in c}
    except Exception as e:
        log.error(f"ERR cookies file {e}", exc_info=True)
        _tm.fatal("файл кук не читается")
        sys.exit(1)

    fp = load_fingerprint(COOKIES_FILE, cookies_dict)
    if fp:
        log.info(f"[p{PARSER_INDEX}] fingerprint: Chrome {fp['major']} (TLS={fp['impersonate']}) "
                 f"lang={fp['accept_language'].split(',')[0]} ui={fp['client_language']} "
                 f"UA={fp['user_agent'][:60]}…")
    else:
        log.info(f"[p{PARSER_INDEX}] fingerprint: старый режим (httpx, Chrome/120 Windows)")

    _tm.set_info(max_age=MAX_AGE_SEC, count=SEARCH_COUNT, qgroup=QGROUP, query=MAIN_QUERY[:90],
                 mode="fingerprint" if fp else "legacy",
                 chrome=(fp or {}).get("major"), cc=(fp or {}).get("exit_cc"),
                 cookies_file=os.path.basename(COOKIES_FILE))

    async with XSearcher(cookies_dict, PROXY_URL, fp) as searcher:
        if not await searcher.verify_cookies():
            _tm.fatal("плохие куки (нет auth_token/ct0)")
            sys.exit(1)
        if fp and fp.get("exit_cc"):
            await _check_exit_country(fp["exit_cc"])

        _stats["start"] = time.monotonic()
        slots           = _limiter.slots()
        interval        = _limiter.round_interval()
        stagger         = _limiter.stagger_step()

        log.info(
            f"[p{PARSER_INDEX}] config: query='{MAIN_QUERY}' "
            f"CURSOR_PAGES={CURSOR_PAGES} slots={slots} "
            f"interval={interval:.1f}с stagger_step={stagger:.1f}с "
            f"парсер={PARSER_INDEX}/{TOTAL_PARSERS}"
        )

        async with Sender(TARGET_URL) as sender:
            delay = _startup_stagger_delay_sec()
            if delay > 0.5:
                log.info(f"[p{PARSER_INDEX}] стаггер: ожидание {delay:.1f}с")
                await asyncio.sleep(delay)

            task = asyncio.create_task(search_loop(searcher, sender))

            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(sig, task.cancel)

            try:
                await task
            except asyncio.CancelledError:
                pass
            finally:
                elapsed = max(0.1, time.monotonic() - _stats["start"])
                per_sec = _stats["sent"] / elapsed
                log.info(
                    f"[p{PARSER_INDEX}] стоп раундов={_stats['rounds']} "
                    f"📤отправлено={_stats['sent']} ♻️отклонено={_stats['rejected']} "
                    f"❌ошибки={_stats['errors']} ⏳возраст={_stats['skipped_age']} "
                    f"средняя_скорость={per_sec:.2f}/с"
                )


async def main():
    """Обёртка: пишет статус для панели, пока работает _main()."""
    tm_task = asyncio.create_task(_tm.run())
    _tm.flush()
    try:
        await _main()
    finally:
        tm_task.cancel()
        try:
            await tm_task
        except BaseException:
            pass
        _tm.flush(final=True)


if __name__ == "__main__":
    asyncio.run(main())
