"""
jitter.py — «человеческая» неравномерность опроса.

Строгий ритм (запрос ровно раз в N секунд, сутками) — самый заметный признак бота. Здесь три слоя:
  1. сдвиг каждого слота аккаунта на случайную долю его цикла (JITTER_PCT, по умолчанию 0.25 = до ±25% цикла),
     но не так далеко, чтобы нарушить лимит запросов аккаунта;
  2. редкие «зависания» (HICCUP_PROB): иногда следующий опрос откладывается на 20–90 с;
  3. перерывы: раз в ~BREAK_EVERY_MIN минут (0.5–1.5× случайно) аккаунт отдыхает BREAK_MIN_SEC…BREAK_MAX_SEC.
Все числа — переменные окружения; JITTER_PCT=0, HICCUP_PROB=0, BREAK_EVERY_MIN=0 выключают соответствующий слой.
"""
import os
import random

JITTER_PCT       = float(os.getenv("JITTER_PCT", "0.25"))
HICCUP_PROB      = float(os.getenv("HICCUP_PROB", "0.04"))
HICCUP_MIN_SEC   = float(os.getenv("HICCUP_MIN_SEC", "20"))
HICCUP_MAX_SEC   = float(os.getenv("HICCUP_MAX_SEC", "90"))
BREAK_EVERY_MIN  = float(os.getenv("BREAK_EVERY_MIN", "60"))
BREAK_MIN_SEC    = float(os.getenv("BREAK_MIN_SEC", "120"))
BREAK_MAX_SEC    = float(os.getenv("BREAK_MAX_SEC", "480"))


def slot_jitter(rng: random.Random, cycle: float, delta: float, base_interval: float,
                pct: float = None, hiccup_prob: float = None) -> float:
    """Сдвиг (сек) для слота аккаунта. cycle — период аккаунта (N·Δ), base_interval — минимум между его запросами
    по лимиту X. Сдвиг не больше, чем позволяет лимит (после сдвига двух соседних слотов интервал ≥ base·1.05)."""
    pct = JITTER_PCT if pct is None else pct
    hiccup_prob = HICCUP_PROB if hiccup_prob is None else hiccup_prob
    legacy = 0.15 * delta                                   # прежний минимальный разброс
    room = max(0.0, (cycle - base_interval * 1.05) / 2.0)   # сколько можно сдвигать, не нарушив лимит
    j = max(legacy, min(pct * cycle, room)) if pct > 0 else legacy
    shift = rng.uniform(-j, j)
    if hiccup_prob > 0 and rng.random() < hiccup_prob:
        shift += rng.uniform(HICCUP_MIN_SEC, HICCUP_MAX_SEC)   # только вперёд: так лимит точно не нарушим
    return shift


def next_break_in(rng: random.Random, every_min: float = None) -> float:
    """Через сколько секунд работы нужен следующий перерыв (0 — перерывы выключены)."""
    every_min = BREAK_EVERY_MIN if every_min is None else every_min
    if every_min <= 0:
        return 0.0
    return every_min * 60.0 * rng.uniform(0.5, 1.5)


def break_length(rng: random.Random, lo: float = None, hi: float = None) -> float:
    lo = BREAK_MIN_SEC if lo is None else lo
    hi = BREAK_MAX_SEC if hi is None else hi
    return rng.uniform(min(lo, hi), max(lo, hi))
