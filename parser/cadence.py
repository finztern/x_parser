"""
cadence.py — общая «сетка» опроса: аккаунты опрашивают X по очереди, с равным шагом между запросами.

Зачем. Каждый ответ X — это ~20 самых свежих комментариев. Если 41 аккаунт опрашивает вразнобой,
они постоянно получают одни и те же твиты (дубли), а запросы тратятся впустую. Если опрашивать
по очереди с шагом Δ между запросами ВСЕХ аккаунтов, то каждый запрос видит в основном новые твиты.

Как работает (без отдельного сервиса, всё через общую папку STATUS_DIR):
  * время общее (часы хоста), слот s = floor(t / Δ); аккаунт с номером pos из N опрашивает в слотах,
    где s % N == pos — получается равномерная очередь;
  * раз в минуту (на границе минуты) считается новый Δ и список живых аккаунтов (members),
    результат пишется в cadence.json; кто пришёл первым — посчитал, остальные принимают;
  * Δ выбирается по реальной скорости захвата (число замков в claims/): целимся, чтобы между двумя
    запросами появлялось ~70% страницы новых твитов. Если страница «забита» (скорость упёрлась
    в потолок page/Δ) — Δ уменьшается; Δ не меньше (интервал_лимита / N) и не больше MAX_GLOBAL_SPACING_SEC
    (это держит свежесть: возраст твита при захвате ≈ Δ/2 + задержка индексации поиска).
Если что-то недоступно (нет папки, нет статуса) — модуль отключается и парсер идёт по обычному расписанию.
"""
import json
import logging
import math
import os
import random
import time

from jitter import slot_jitter
from pathlib import Path

log = logging.getLogger(__name__)

ALIVE_STATES = ("ok", "throttled", "starting")
ALIVE_SEC = 30
TARGET_NEW = 0.25       # доля страницы, которая должна быть «новой» между опросами (режим auto)
# Запас к лимиту запросов аккаунта: интервал между запросами одного аккаунта ≥ RATE_SAFETY × минимум по лимиту X.
# 1.03 = аккаунт может работать на 97% лимита сутками (когда поток твитов плотный, шаг сетки сжимается до этого предела).
# 1.6 ≈ не больше 62% лимита, 2.0 ≈ 50%: меньше нагрузка на аккаунт и риск блокировки, но и меньше охват при плотном потоке.
RATE_SAFETY = max(1.0, float(os.getenv("RATE_SAFETY", "1.03")))
SATURATED = 0.9         # захват ≥ 90% потолка страницы → считаем, что мы упёрлись


def clamp(x, lo, hi):
    return max(lo, min(hi, x))


def compute_delta(prev, r_cap, page, n_members, base_interval, max_spacing):
    """Новый общий шаг Δ (сек между запросами любых двух аккаунтов)."""
    d_min = base_interval * RATE_SAFETY / max(1, n_members)   # не превышаем лимит запросов каждого аккаунта
    d_max = max(d_min, max_spacing)
    prev = clamp(prev, d_min, d_max)
    cap = page / prev                              # сколько твитов/с максимум можем увидеть при шаге prev
    if r_cap >= SATURATED * cap:
        d = prev * 0.75                            # упёрлись в страницу — опрашиваем чаще
    else:
        d = TARGET_NEW * page / max(r_cap, 0.05)   # идеальный шаг под текущий поток
    d = clamp(d, prev * 0.6, prev * 1.6)           # плавно
    return clamp(d, d_min, d_max)


def next_slot(now, delta, n, pos, last_t):
    """Время ближайшего слота этого аккаунта. last_t — время предыдущего слота (по ВРЕМЕНИ, а не по номеру:
    номера слотов несравнимы между разными Δ). Слот не берём, если он ближе полцикла к предыдущему."""
    s = math.floor(now / delta)
    s2 = s + 1 + ((pos - (s + 1)) % n)
    t = s2 * delta
    cycle = n * delta
    while last_t is not None and t < last_t + 0.5 * cycle:
        t += cycle
    return t


class Cadence:
    def __init__(self, index, base_dir=None, mode="grid", base_interval_fn=None,
                 max_spacing=4.0, start_delta=None):
        """mode: 'grid' — равномерная очередь на максимальной скорости (по умолчанию);
                 'auto' — то же, но шаг подстраивается под поток (экономит запросы при слабом потоке);
                 'off'  — выключено."""
        self.index = index
        self.mode = mode
        self.base = Path(base_dir or os.getenv("STATUS_DIR", "/app/status"))
        self.file = self.base / "cadence.json"
        self.enabled = mode in ("grid", "auto")
        self.base_interval_fn = base_interval_fn or (lambda: 17.9)
        self.max_spacing = max_spacing
        self.delta = start_delta
        self.members: list[int] = []
        self.minute = 0
        self.last_t = None
        self.r_cap = None
        self.page = 20.0
        self._rng = random.Random(index)

    # ── общие данные ──
    def _alive_members(self, now):
        members, pages = [], []
        for p in self.base.glob("parser_*.json"):
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            if d.get("state") in ALIVE_STATES and now - float(d.get("ts", 0)) <= ALIVE_SEC:
                members.append(int(d["index"]))
                if d.get("page_avg"):
                    pages.append(float(d["page_avg"]))
        pages.sort()
        page = pages[len(pages) // 2] if pages else 20.0
        return sorted(set(members)), clamp(page, 5.0, 20.0)

    def _captured_rate(self, minute):
        """Уникальных твитов/с, захваченных в двух полностью закрытых минутах (m-3, m-2)."""
        total = 0
        for m in (minute - 3, minute - 2):
            d = self.base / "claims" / str(m)
            try:
                total += sum(1 for _ in os.scandir(d))
            except OSError:
                pass
        return total / 120.0

    def refresh(self, now=None):
        """Раз в минуту: принять общий результат или посчитать его самим."""
        now = now or time.time()
        minute = int(now // 60)
        if minute == self.minute:
            return
        try:
            shared = json.loads(self.file.read_text(encoding="utf-8"))
        except Exception:
            shared = None
        if shared and shared.get("minute") == minute:           # уже посчитал другой парсер
            self._adopt(shared)
            return
        members, page = self._alive_members(now)
        if not members:
            self.minute = minute
            return
        base_interval = self.base_interval_fn()
        d_min = base_interval * RATE_SAFETY / len(members)
        if self.mode == "auto":
            r_cap = self._captured_rate(minute)
            prev = (shared or {}).get("delta") or self.delta or d_min
            delta = compute_delta(prev, r_cap, page, len(members), base_interval, self.max_spacing)
        else:
            r_cap, delta = None, d_min
        shared = {"minute": minute, "delta": delta, "members": members, "r_cap": r_cap,
                  "page": page, "ts": now}
        try:
            tmp = self.base / f".cadence_{self.index}.tmp"
            tmp.write_text(json.dumps(shared), encoding="utf-8")
            os.replace(tmp, self.file)
        except OSError as e:
            log.debug(f"cadence write: {e}")
        self._adopt(shared)

    def _adopt(self, shared):
        self.minute = shared["minute"]
        self.delta = float(shared["delta"])
        self.members = [int(x) for x in shared["members"]]
        self.r_cap = shared.get("r_cap")
        self.page = shared.get("page", 20.0)

    # ── расписание ──
    def ready(self):
        return self.enabled and self.delta and self.index in self.members

    def next_poll_time(self, now=None):
        """Время следующего запроса этого аккаунта (None — сетка недоступна, идём по-старому)."""
        now = now or time.time()
        try:
            self.refresh(now)
        except Exception as e:
            log.debug(f"cadence refresh: {e}")
        if not self.ready():
            return None
        n = len(self.members)
        pos = self.members.index(self.index)
        t = next_slot(now, self.delta, n, pos, self.last_t)
        self.last_t = t                                   # сетка запоминает слот БЕЗ сдвига
        base = float(self.base_interval_fn())
        return t + slot_jitter(self._rng, n * self.delta, self.delta, base)
