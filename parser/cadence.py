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

import planner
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
# Целевая скорость пула, уникальных твитов/с (0 = выкл: шаг сетки минимальный, аккаунты на пределе лимита X).
# Нужен DEDUP=1: скорость захвата меряется по замкам в status/claims.
TARGET_RATE = max(0.0, float(os.getenv("TARGET_TWEETS_PER_SEC", "0")))
# Автоплан (ротация аккаунтов «смена/отдых» под целевую скорость): включается сам, когда задан TARGET_TWEETS_PER_SEC.
AUTO_PLAN = os.getenv("AUTO_PLAN", "1").lower() not in ("0", "false", "no", "off")
CAND_STATES = ALIVE_STATES + ("empty", "quiet")     # аккаунты, которые можно ставить в работу (в т.ч. отдыхающие)
CAND_SEC = 150                                      # «живой» для плана: статус обновлялся не позже этого
KNOWN_SEC = 900                                     # «известный аккаунт» (для подсчёта, сколько их всего)
FRESH_PER_PAGE = 0.9    # какая доля страницы в среднем оказывается новой и доходит до коллектора (для стартового шага)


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


def compute_target_delta(prev, r_cap, target, page, d_min, d_cap):
    """Шаг Δ для режима «целевая скорость». Замкнутый контур: меряем реально захваченные твиты/с (r_cap) и
    подтягиваем шаг к цели не быстрее, чем на 15–18% в минуту. → (Δ, цель_недостижима)."""
    d0 = FRESH_PER_PAGE * page / target                        # стартовая оценка: все запросы дают почти полную страницу
    if prev is None or prev < 0.5 * d0:
        d = d0
    elif r_cap is None or r_cap < 0.05:
        d = prev                                               # данных о захвате ещё нет — не трогаем
    else:
        d = prev * clamp(r_cap / target, 0.85, 1.18)           # захватываем меньше цели → шаг меньше (опрос чаще)
    d = clamp(d, d_min, max(d_min, d_cap))
    unmet = d <= d_min * 1.001 and r_cap is not None and r_cap < 0.9 * target
    return d, unmet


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
        self._warned_at = 0.0
        self.plan_on = TARGET_RATE > 0 and AUTO_PLAN and mode in ("grid", "auto")
        self.plan = None             # последний общий план (dict от planner.Plan)
        self.active: set = set()     # кто сейчас «в работе» по плану
        self.plan_state: dict = {}   # состояние ротации (см. planner.step)
        self._plan_logged = (None, 0.0)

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

    def _plan_candidates(self, now):
        """(годные аккаунты, всего известных, медиана размера страницы). Годные — живые или отдыхающие по плану."""
        cands, known, pages = [], 0, []
        for p in self.base.glob("parser_*.json"):
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            age = now - float(d.get("ts", 0))
            if age <= KNOWN_SEC:
                known += 1
            if d.get("state") in CAND_STATES and age <= CAND_SEC:
                cands.append(int(d["index"]))
                if d.get("page_avg"):
                    pages.append(float(d["page_avg"]))
        pages.sort()
        page = pages[len(pages) // 2] if pages else 20.0
        return sorted(set(cands)), max(known, len(set(cands))), clamp(page, 5.0, 20.0)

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
        plan_extra = {}
        if self.plan_on:
            cands, known, page = self._plan_candidates(now)
            if not cands:
                self.minute = minute
                return
            plan = planner.compute_plan(TARGET_RATE, known, len(cands), page)
            pstate, active, short = planner.step((shared or {}).get("plan_state") or self.plan_state, now, cands,
                                                 plan.active, plan.shift_sec, plan.rest_sec, planner.HANDOVER_SEC, self._rng)
            alive_active = sorted(set(members) & set(active))
            members = alive_active or members            # пока активные не проснулись, не оставляем очередь пустой
            plan_extra = {"plan": plan.to_dict(), "plan_state": pstate, "active": active}
            self._write_plan_status(now, plan, active, cands)
            self._log_plan(now, plan, short)
        if not members:
            self.minute = minute
            return
        base_interval = self.base_interval_fn()
        d_min = base_interval * RATE_SAFETY / len(members)
        if plan_extra:                                   # нагрузка работающего аккаунта ограничена планом
            d_min = max(d_min, base_interval / (max(0.05, plan_extra["plan"]["load"]) * len(members)))
        if TARGET_RATE > 0 and self.mode in ("grid", "auto"):
            r_cap = self._captured_rate(minute)
            prev = (shared or {}).get("delta") or self.delta
            d_cap = max(self.max_spacing, 2 * FRESH_PER_PAGE * page / TARGET_RATE)
            delta, unmet = compute_target_delta(prev, r_cap, TARGET_RATE, page, d_min, d_cap)
            if unmet and not self.plan_on and now - self._warned_at > 600:
                self._warned_at = now
                log.warning(f"цель {TARGET_RATE:g} твитов/с недостижима: захват {r_cap:.1f}/с при {len(members)} "
                            f"аккаунтах на пределе нагрузки (шаг {d_min:.2f}с). Нужно больше аккаунтов "
                            f"или ниже RATE_SAFETY")
        elif self.mode == "auto":
            r_cap = self._captured_rate(minute)
            prev = (shared or {}).get("delta") or self.delta or d_min
            delta = compute_delta(prev, r_cap, page, len(members), base_interval, self.max_spacing)
        else:
            r_cap, delta = None, d_min
        shared = {"minute": minute, "delta": delta, "members": members, "r_cap": r_cap,
                  "page": page, "ts": now, **plan_extra}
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
        if "plan" in shared:
            self.plan = shared["plan"]
            self.active = {int(x) for x in shared.get("active", [])}
            self.plan_state = shared.get("plan_state") or {}

    def _write_plan_status(self, now, plan, active, cands):
        """status/plan.json — для `python3 planner.py --live` и панели."""
        try:
            resting = sorted(set(cands) - set(active))
            tmp = self.base / ".plan.tmp"
            tmp.write_text(json.dumps({"ts": now, "plan": plan.to_dict(), "active": active, "resting": resting},
                                      ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.base / "plan.json")
        except OSError:
            pass

    def _log_plan(self, now, plan, short):
        """Пишем план в лог при смене режима/числа аккаунтов и раз в 15 минут; нехватку — предупреждением."""
        key = (plan.mode, plan.active, plan.healthy, plan.need_more)
        last_key, last_ts = self._plan_logged
        if key == last_key and now - last_ts < 900:
            return
        self._plan_logged = (key, now)
        text = f"[plan] {plan.message}"
        if plan.mode in ("short", "no_rest") or short:
            log.warning(text + (f" Сейчас не хватает в работе: {short}." if short else ""))
        else:
            log.info(text)

    def rest_info(self, now=None):
        """Если по плану этому аккаунту сейчас отдыхать — (до какого момента unix, причина), иначе None."""
        if not self.plan_on:
            return None
        now = now or time.time()
        try:
            self.refresh(now)
        except Exception as e:
            log.debug(f"cadence refresh: {e}")
        if self.plan is None or self.index in self.active:
            return None
        ph = (self.plan_state.get("ph") or {}).get(str(self.index))
        if ph and ph[0] == "rest":
            return max(now + 30, float(ph[1])), "отдых по плану"
        return now + 300, "резерв по плану"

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
