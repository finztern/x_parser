"""
humanizer.py — имитация человеческого поведения.

Стратегии:
  - Случайные паузы между действиями (base ± jitter)
  - "Усталость": редкие долгие паузы (как отвлёкся от компьютера)
  - Ночной режим: замедление в "ночное" время (опционально)
  - Ротация User-Agent
"""
import asyncio
import random
import time
import logging

log = logging.getLogger(__name__)


def jitter(base: float, pct: float = 0.30) -> float:
    """base ± pct%"""
    delta = base * pct
    return max(0.1, base + random.uniform(-delta, delta))


async def human_delay(base: float = 1.0, pct: float = 0.30) -> None:
    await asyncio.sleep(jitter(base, pct))


# Редкие длинные паузы (имитация "отвлёкся")
_FATIGUE_PROB    = 0.03   # 3% вероятность длинной паузы
_FATIGUE_MIN_SEC = 45
_FATIGUE_MAX_SEC = 180


async def maybe_fatigue() -> None:
    """С малой вероятностью берёт длинную паузу."""
    if random.random() < _FATIGUE_PROB:
        wait = random.uniform(_FATIGUE_MIN_SEC, _FATIGUE_MAX_SEC)
        log.info(f"😴 Имитация паузы ({wait:.0f}с)...")
        await asyncio.sleep(wait)


# Пауза между сессиями разных воркеров
async def between_sessions(base: float = 8.0) -> None:
    await asyncio.sleep(jitter(base, 0.40))
    await maybe_fatigue()


USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:121.0) Gecko/20100101 Firefox/121.0",
]

# Используем один UA на всю сессию (более человекоподобно)
SESSION_USER_AGENT = random.choice(USER_AGENTS)
