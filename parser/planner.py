#!/usr/bin/env python3
"""
planner.py — автоплан пула: «хочу T комментариев в секунду» → сколько аккаунтов в работе, с какой нагрузкой,
сколько работают смену и сколько отдыхают, и сколько аккаунтов не хватает.

Идея (без привязки к часовым поясам):
  * нужный поток → нужная скорость запросов пула R = T / (новых твитов на запрос);
  * нагрузка работающего аккаунта L (доля лимита X) → одновременно в работе нужно K = R / (L · лимит) аккаунтов;
  * остальные аккаунты отдыхают; работа идёт «сменами» по PLAN_SHIFT_HOURS часов, смены сдвинуты друг относительно друга:
    в конце смены ПОДМЕШИВАЕТСЯ отдохнувший аккаунт (за PLAN_HANDOVER_SEC до ухода), ушедший отдыхает
    rest = смена · (1 − доля работы) / доля работы, потом снова в резерв;
  * умерли/заблокированы аккаунты → на их место сразу встают резервные; не хватает — плановик пишет, сколько добавить.

Режим работы выбирается автоматически:
  comfort — хватает аккаунтов: нагрузка ≤ PLAN_MAX_LOAD, доля работы ≤ PLAN_DUTY_MAX, запас PLAN_SPARE на блокировки;
  boost   — аккаунтов меньше, чем для комфорта: нагрузка растёт (до PLAN_HARD_MAX_LOAD), отдых сохраняется;
  no_rest — совсем мало: все работают без отдыха;
  short   — даже так не хватает: цель недостижима, считаем максимум и сколько добавить.

Запуск «что если» без парсера:  python3 planner.py --target 10 --accounts 41 [--healthy 38]
Состояние живого пула:           python3 planner.py --live        (читает status/plan.json)
"""
import argparse
import json
import math
import os
import random
import sys
import time
from dataclasses import asdict, dataclass


def _f(name: str, default: str) -> float:
    return float(os.getenv(name, default))


LIMIT_PER_WINDOW = _f("RATE_LIMIT_REAL", "50")        # запросов на аккаунт за окно (SearchByRawQuery)
WINDOW_SEC       = _f("RATE_WINDOW", "900")
FRESH_PER_PAGE   = 0.9                                 # доля страницы, что оказывается новой и доходит до коллектора
MAX_LOAD         = _f("PLAN_MAX_LOAD", "0.30")         # комфортная нагрузка работающего аккаунта (доля лимита X)
HARD_MAX_LOAD    = _f("PLAN_HARD_MAX_LOAD", "0.60")    # выше не поднимаем: лучше честно написать, что аккаунтов не хватает
DUTY_MAX         = _f("PLAN_DUTY_MAX", "0.85")         # максимальная доля времени «в работе» (остальное — отдых)
SPARE            = _f("PLAN_SPARE", "0.10")            # запас на блокировки: доля аккаунтов, которых считаем потерянными
SHIFT_HOURS      = _f("PLAN_SHIFT_HOURS", "4")         # длина смены
HANDOVER_SEC     = _f("PLAN_HANDOVER_SEC", "300")      # замена выходит за столько секунд до конца смены уходящего


def break_fraction() -> float:
    """Доля времени, которую аккаунт тратит на короткие перерывы джиттера (см. jitter.py)."""
    every = _f("BREAK_EVERY_MIN", "60") * 60.0
    if every <= 0:
        return 0.0
    mean_break = (_f("BREAK_MIN_SEC", "120") + _f("BREAK_MAX_SEC", "480")) / 2.0
    return mean_break / (every + mean_break)


@dataclass
class Plan:
    target: float            # цель, уникальных твитов/с
    accounts: int            # всего известных аккаунтов
    healthy: int             # из них пригодных (не в карантине/ошибке)
    mode: str                # comfort | boost | no_rest | short
    req_rate: float          # нужно запросов/с пула
    active: int              # K — одновременно в работе
    load: float              # нагрузка работающего аккаунта, доля лимита X
    duty: float              # доля времени «в работе» у каждого аккаунта
    shift_sec: float
    rest_sec: float
    achievable: float        # сколько твитов/с реально получится при этом режиме
    need_comfort: int        # сколько аккаунтов нужно для режима comfort
    need_more: int           # сколько добавить до comfort
    need_min_more: int       # сколько добавить, чтобы цель вообще достигалась (нагрузка ≤ PLAN_HARD_MAX_LOAD)
    message: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _ceil(x: float) -> int:
    return int(math.ceil(x - 1e-9))


def compute_plan(target: float, n_total: int, n_healthy=None, page: float = 20.0, *,
                 max_load=None, hard_max=None, duty_max=None, spare=None, shift_hours=None, avail=None) -> Plan:
    max_load  = MAX_LOAD if max_load is None else max_load
    hard_max  = HARD_MAX_LOAD if hard_max is None else hard_max
    duty_max  = DUTY_MAX if duty_max is None else duty_max
    spare     = SPARE if spare is None else spare
    shift_sec = (SHIFT_HOURS if shift_hours is None else shift_hours) * 3600.0
    avail     = (1.0 - break_fraction()) if avail is None else avail
    H         = n_total if n_healthy is None else n_healthy

    y      = FRESH_PER_PAGE * max(1.0, page)           # новых твитов на запрос
    R      = target / y                                 # запросов/с пула
    r_full = LIMIT_PER_WINDOW / WINDOW_SEC              # запросов/с одного аккаунта на 100% лимита

    def k_for(load: float) -> int:
        return max(1, _ceil(R / (load * r_full * avail)))

    k_comf       = k_for(max_load)
    need_comfort = _ceil(k_comf / (duty_max * (1.0 - spare)))
    need_min     = k_for(hard_max)

    if H >= need_comfort:
        mode, K, L = "comfort", k_comf, max_load
    else:
        K = min(H, int(H * (1.0 - spare) * duty_max))
        L = R / (K * r_full * avail) if K >= 1 else float("inf")
        if K >= 1 and L <= hard_max:
            mode = "boost"
        else:
            K = H
            L = R / (K * r_full * avail) if K >= 1 else float("inf")
            mode = "no_rest" if (K >= 1 and L <= hard_max) else "short"
            if mode == "short":
                L = hard_max

    K = max(0, min(K, H))
    duty = (K / H) if H else 0.0
    # Минимальный отдых считаем с запасом: если бы отдыхали ровно «по справедливости» (K/H), резерва не осталось бы,
    # и любой разброс смен давал бы провалы. Лишние отдохнувшие аккаунты ждут в резерве, фактическая доля работы = K/H.
    duty_eff = min(1.0, K / (H * (1.0 - spare))) if H else 0.0
    rest_sec = shift_sec * (1.0 - duty_eff) / duty_eff if 0 < duty_eff < 1 else 0.0
    achievable = min(target, K * L * r_full * avail * y) if K else 0.0

    p = Plan(target=target, accounts=n_total, healthy=H, mode=mode, req_rate=R, active=K, load=L, duty=duty,
             shift_sec=shift_sec, rest_sec=rest_sec, achievable=achievable, need_comfort=need_comfort,
             need_more=max(0, need_comfort - H), need_min_more=max(0, need_min - H))
    p.message = describe(p)
    return p


def _hours(sec: float) -> str:
    return f"{sec / 3600:.1f} ч"


def describe(p: Plan) -> str:
    base = (f"цель {p.target:g} твитов/с → {p.req_rate:.2f} запросов/с пула. Аккаунтов: {p.healthy} годных из {p.accounts}")
    if p.mode == "comfort":
        rest = f", отдых {_hours(p.rest_sec)}" if p.rest_sec else ""
        return (f"{base}. Режим comfort: в работе одновременно {p.active}, нагрузка {p.load:.0%} лимита X, "
                f"смена {_hours(p.shift_sec)}{rest}; остальные в резерве, запас на блокировки заложен.")
    if p.mode == "boost":
        return (f"{base}. Режим boost: в работе {p.active}, нагрузка повышена до {p.load:.0%} лимита, "
                f"смена {_hours(p.shift_sec)}, отдых {_hours(p.rest_sec)}. Чтобы вернуться к нагрузке "
                f"{MAX_LOAD:.0%} и запасу на блокировки, добавь ещё {p.need_more} аккаунт(ов) (всего нужно {p.need_comfort}).")
    if p.mode == "no_rest":
        return (f"{base}. Режим no_rest: аккаунтов мало, работают все {p.active} без отдыха, нагрузка {p.load:.0%} лимита. "
                f"Добавь ещё {p.need_more} аккаунт(ов) (всего нужно {p.need_comfort}) — тогда появятся отдых и запас.")
    return (f"{base}. ЦЕЛЬ НЕДОСТИЖИМА: все {p.active} аккаунтов на нагрузке {p.load:.0%} дадут максимум ≈{p.achievable:.1f} твитов/с. "
            f"Минимум нужно добавить ещё {p.need_min_more} аккаунт(ов) только чтобы достичь цели "
            f"(нагрузка ≤{HARD_MAX_LOAD:.0%}), и {p.need_more} — для режима comfort (всего {p.need_comfort}).")


# ── ротация: кто сейчас работает, кто отдыхает ──────────────────────────────

def step(state: dict, now: float, candidates, K: int, shift_sec: float, rest_sec: float,
         handover_sec: float, rng: random.Random):
    """Одна минута планировщика. state — прошлое состояние (из cadence.json), candidates — годные аккаунты
    (живые или отдыхающие по плану). → (новое состояние, отсортированный список «в работе», нехватка K).

    Правила: смена кончилась → отдых; отдых кончился → в резерв; в работе должно быть K аккаунтов, не считая тех,
    кому до конца смены меньше handover_sec (замена выходит заранее — «подмешиваем под конец смены»);
    берём в работу тех, кто дольше всех отдыхал; первая пачка получает смены разной длины (0.2…1.0 смены),
    чтобы они не уходили одновременно."""
    ph   = {int(k): [v[0], float(v[1])] for k, v in (state.get("ph") or {}).items()}
    last = {int(k): float(v) for k, v in (state.get("last") or {}).items()}
    cand = {int(i) for i in candidates}
    boot = not any(v[0] == "work" for v in ph.values())

    for i in list(ph):
        if i not in cand:                       # пропал/заблокирован → выпадает из плана, вернётся как резерв
            del ph[i]
    for i, (kind, until) in list(ph.items()):
        if kind == "work" and now >= until:
            ph[i] = ["rest", now + rest_sec * rng.uniform(0.85, 1.15)]
            last[i] = now
        elif kind == "rest" and now >= until:
            del ph[i]

    staying  = [i for i, v in ph.items() if v[0] == "work" and v[1] - now > handover_sec]
    need     = max(0, K - len(staying))
    eligible = sorted((i for i in cand if i not in ph), key=lambda i: (last.get(i, 0.0), i))
    if len(eligible) < need:       # резерв кончился: досрочно возвращаем тех, у кого отдых почти закончился (≥70% отдыха прошло)
        early = sorted((i for i, v in ph.items() if v[0] == "rest" and v[1] - now <= 0.3 * rest_sec),
                       key=lambda i: ph[i][1])
        eligible += early
    promote  = eligible[:need]
    for j, i in enumerate(promote):
        if boot:
            until = now + shift_sec * (0.2 + 0.8 * (j + 1) / len(promote))
        else:
            until = now + shift_sec * rng.uniform(0.85, 1.15)
        ph[i] = ["work", until]

    active = sorted(i for i, v in ph.items() if v[0] == "work")
    new_state = {"ph": {str(i): v for i, v in ph.items()}, "last": {str(i): t for i, t in last.items()}}
    return new_state, active, max(0, need - len(promote))


# ── командная строка ─────────────────────────────────────────────────────────

def _print_plan(p: Plan):
    print(p.message)
    print(f"\n  режим:               {p.mode}")
    print(f"  в работе одновременно: {p.active} из {p.healthy} годных ({p.accounts} всего)")
    print(f"  нагрузка аккаунта:   {p.load:.0%} лимита X ({p.load * LIMIT_PER_WINDOW:.0f} запросов за {WINDOW_SEC / 60:.0f} мин, "
          f"≈{p.load * LIMIT_PER_WINDOW / WINDOW_SEC * 86400:.0f} в сутки)")
    print(f"  смена / отдых:       {_hours(p.shift_sec)} / {_hours(p.rest_sec) if p.rest_sec else 'нет'} "
          f"(доля работы {p.duty:.0%})")
    print(f"  ожидаемый поток:     {p.achievable:.1f} твитов/с")
    if p.need_more:
        print(f"  не хватает до comfort: {p.need_more} аккаунт(ов) (нужно {p.need_comfort})")
    if p.need_min_more:
        print(f"  не хватает до цели:    {p.need_min_more} аккаунт(ов)")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Автоплан пула парсеров")
    ap.add_argument("--target", type=float, help="цель, уникальных твитов/с")
    ap.add_argument("--accounts", type=int, help="сколько всего аккаунтов")
    ap.add_argument("--healthy", type=int, help="сколько из них годных (по умолчанию все)")
    ap.add_argument("--live", action="store_true", help="показать состояние живого пула (status/plan.json)")
    ap.add_argument("--status-dir", default=os.getenv("STATUS_DIR", "status"))
    a = ap.parse_args(argv)
    if a.live:
        try:
            d = json.load(open(os.path.join(a.status_dir, "plan.json"), encoding="utf-8"))
        except Exception as e:
            print(f"нет данных плана ({e}). План пишется, когда запущены парсеры и задан TARGET_TWEETS_PER_SEC.")
            return 1
        age = time.time() - d.get("ts", 0)
        print(d["plan"]["message"])
        print(f"\n  в работе сейчас: {len(d['active'])}: {d['active']}")
        print(f"  отдыхают/резерв: {len(d['resting'])}: {d['resting']}")
        print(f"  план обновлён {age:.0f} с назад")
        return 0
    if not a.target or not a.accounts:
        ap.error("нужны --target и --accounts (или --live)")
    _print_plan(compute_plan(a.target, a.accounts, a.healthy))
    return 0


if __name__ == "__main__":
    sys.exit(main())
