"""
rate_limiter.py — адаптивный лимит запросов на каждый эндпоинт.

Twitter лимиты (browser GraphQL, ориентировочно):
  SearchTimeline      ~180 req / 15 min
  HomeLatestTimeline  ~500 req / 15 min

Логика:
  1. Базовый интервал — фиксированный минимум (как раньше).
  2. После каждого успешного ответа client передаёт заголовки
     x-rate-limit-remaining и x-rate-limit-reset через update_quota().
  3. Когда remaining опускается ниже LOW_WATERMARK — throttle()
     начинает растягивать оставшиеся запросы равномерно до сброса,
     вместо того чтобы ждать 429 и потом 5 минут простоя.
"""
import asyncio
import time
import logging

log = logging.getLogger(__name__)

# Базовый минимальный интервал (секунды) — используется когда лимит в норме
_BASE_INTERVAL = {
    "search": 6.5,   # 180/15min -> 5s теоретически, берём 6.5s
    "home":   2.5,   # 500/15min -> 1.8s теоретически, берём 2.5s
}

# Когда remaining падает ниже этого порога — начинаем замедляться
_LOW_WATERMARK = {
    "search": 25,
    "home":   60,
}

# Состояние квоты на каждый эндпоинт
_quota: dict = {}   # endpoint -> {"remaining": int, "reset_ts": float}
_last_call: dict = {}
_locks: dict = {}


def _lock(endpoint: str) -> asyncio.Lock:
    if endpoint not in _locks:
        _locks[endpoint] = asyncio.Lock()
    return _locks[endpoint]


def update_quota(endpoint: str, remaining: int, reset_ts: float) -> None:
    """
    Вызывается после каждого успешного 200-ответа с заголовками:
      x-rate-limit-remaining  → remaining
      x-rate-limit-reset      → reset_ts (unix timestamp)
    """
    prev = _quota.get(endpoint, {}).get("remaining", "?")
    _quota[endpoint] = {"remaining": remaining, "reset_ts": reset_ts}

    watermark = _LOW_WATERMARK.get(endpoint, 20)
    if remaining <= watermark:
        secs_left = max(reset_ts - time.time(), 1)
        per_req   = secs_left / max(remaining, 1)
        log.warning(
            f"[rate] ⚠️  {endpoint}: remaining={remaining} (было {prev}) | "
            f"сброс через {secs_left:.0f}с | замедляемся до {per_req:.1f}с/запрос"
        )
    elif prev != "?" and isinstance(prev, int) and prev <= watermark and remaining > watermark:
        log.info(f"[rate] ✅ {endpoint}: лимит сброшен, remaining={remaining} — ускоряемся")


def _adaptive_interval(endpoint: str) -> float:
    """
    Возвращает интервал ожидания для следующего запроса.
    Если remaining в норме — базовый интервал.
    Если remaining низкий — растягиваем оставшиеся запросы до сброса.
    """
    base = _BASE_INTERVAL.get(endpoint, 5.0)
    quota = _quota.get(endpoint)

    if not quota:
        return base

    remaining = quota["remaining"]
    reset_ts  = quota["reset_ts"]
    watermark = _LOW_WATERMARK.get(endpoint, 20)

    if remaining <= 0:
        # Лимит исчерпан — ждём до сброса + небольшой запас
        wait = max(reset_ts - time.time(), 0) + 2.0
        log.warning(f"[rate] {endpoint}: лимит исчерпан, ждём {wait:.0f}с до сброса")
        return wait

    if remaining <= watermark:
        secs_left = max(reset_ts - time.time(), 1)
        # Равномерно размазываем remaining запросов по оставшемуся времени
        adaptive = secs_left / remaining
        # Не опускаемся ниже базового и не уходим выше разумного максимума (90с)
        return max(base, min(adaptive, 90.0))

    return base


async def throttle(endpoint: str) -> None:
    """Ждёт нужное время перед следующим запросом к эндпоинту."""
    async with _lock(endpoint):
        interval = _adaptive_interval(endpoint)
        last     = _last_call.get(endpoint, 0.0)
        elapsed  = time.monotonic() - last
        wait     = interval - elapsed
        if wait > 0:
            log.debug(f"[rate] {endpoint}: ждём {wait:.1f}с (интервал={interval:.1f}с)")
            await asyncio.sleep(wait)
        _last_call[endpoint] = time.monotonic()


async def backoff(endpoint: str, seconds: float) -> None:
    """Принудительная пауза при rate limit ответе от сервера (429 или error code 88)."""
    log.warning(f"[rate] 429 на {endpoint} — backoff {seconds:.0f}с")
    await asyncio.sleep(seconds)
    _last_call[endpoint] = time.monotonic()
