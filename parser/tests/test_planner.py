"""Автоплан: математика ёмкости, ротация «смена/отдых», интеграция в очередь (cadence)."""
import json
import os
import random
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import cadence
import planner


class CapacityTests(unittest.TestCase):
    def test_comfort_with_many_accounts(self):
        p = planner.compute_plan(10, 120, avail=0.923)
        self.assertEqual(p.mode, "comfort")
        self.assertAlmostEqual(p.load, planner.MAX_LOAD)
        self.assertLess(p.duty, planner.DUTY_MAX)
        self.assertGreater(p.rest_sec, 0)
        self.assertEqual(p.need_more, 0)
        self.assertAlmostEqual(p.achievable, 10.0, places=1)

    def test_boost_when_somewhat_short(self):
        p = planner.compute_plan(10, 41, avail=0.923)
        self.assertEqual(p.mode, "boost")
        self.assertGreater(p.load, planner.MAX_LOAD)
        self.assertLessEqual(p.load, planner.HARD_MAX_LOAD)
        self.assertGreater(p.need_more, 0)
        self.assertEqual(p.need_min_more, 0)
        self.assertAlmostEqual(p.achievable, 10.0, delta=0.3)

    def test_short_reports_how_many_to_add(self):
        p = planner.compute_plan(10, 12, avail=0.923)
        self.assertEqual(p.mode, "short")
        self.assertLess(p.achievable, 10)
        self.assertGreater(p.need_min_more, 0)
        # добавили ровно столько, сколько просит план → цель достижима
        p2 = planner.compute_plan(10, 12 + p.need_min_more, avail=0.923)
        self.assertNotEqual(p2.mode, "short")
        self.assertIn("НЕДОСТИЖИМА", p.message)
        self.assertIn(str(p.need_min_more), p.message)

    def test_adding_comfort_accounts_gives_comfort(self):
        p = planner.compute_plan(10, 41, avail=0.923)
        p2 = planner.compute_plan(10, 41 + p.need_more, avail=0.923)
        self.assertEqual(p2.mode, "comfort")

    def test_unhealthy_accounts_count_less(self):
        a = planner.compute_plan(10, 60, 60, avail=0.923)
        b = planner.compute_plan(10, 60, 35, avail=0.923)
        self.assertNotEqual(a.mode, b.mode)
        self.assertGreater(b.load, a.load)


def simulate(n, target, hours, kill=(), avail=0.923, seed=1):
    """Минутная симуляция ротации. kill: [(час, [аккаунты])] — выпадают навсегда."""
    rng = random.Random(seed)
    dead, state, t0 = set(), {}, 1_700_000_000.0
    log = []
    worked = {i: 0 for i in range(1, n + 1)}
    starts = {}
    shifts = {i: [] for i in range(1, n + 1)}
    prev_active = set()
    for minute in range(int(hours * 60)):
        now = t0 + minute * 60
        for h, ids in kill:
            if minute == int(h * 60):
                dead.update(ids)
        cands = [i for i in range(1, n + 1) if i not in dead]
        plan = planner.compute_plan(target, n, len(cands), avail=avail)
        state, active, short = planner.step(state, now, cands, plan.active, plan.shift_sec, plan.rest_sec,
                                            planner.HANDOVER_SEC, rng)
        for i in active:
            worked[i] += 1
            if i not in prev_active:
                starts[i] = minute
        for i in prev_active - set(active):
            if i in starts:
                shifts[i].append((minute - starts[i]) / 60.0)
        prev_active = set(active)
        log.append((minute, len(active), short, plan))
    return log, worked, shifts


class RotationTests(unittest.TestCase):
    def test_steady_state_keeps_k_and_duty(self):
        log, worked, shifts = simulate(60, 10, 72)
        K = log[0][3].active
        after = [a for m, a, s, p in log if m >= 30]
        self.assertGreaterEqual(min(after), K)                       # замены выходят заранее — провалов нет
        self.assertLessEqual(max(after), K + 6)                      # перекрытие на смене небольшое
        duty = [w / (72 * 60) for w in worked.values()]
        self.assertLessEqual(max(duty), planner.DUTY_MAX + 0.12)     # никто не работает сутками без отдыха
        self.assertGreater(min(duty), 0.0)                           # резервные тоже включаются
        self.assertTrue(all(s == 0 for _, _, s, _ in log))

    def test_shift_lengths_and_no_mass_handover(self):
        log, worked, shifts = simulate(60, 10, 48)
        flat = [x for v in shifts.values() for x in v]
        self.assertTrue(flat)
        self.assertLessEqual(max(flat), planner.SHIFT_HOURS * 1.2 + 0.2)
        # смены первой пачки расходятся: уходят не все сразу
        leaving = {}
        prev = None
        for m, a, s, p in log:
            pass
        K = log[0][3].active
        changes = []
        state, rng, t0 = {}, random.Random(2), 1_700_000_000.0
        prev = set()
        for minute in range(48 * 60):
            plan = log[minute][3]
            state, active, _ = planner.step(state, t0 + minute * 60, range(1, 61), plan.active, plan.shift_sec,
                                            plan.rest_sec, planner.HANDOVER_SEC, rng)
            if minute > 30:
                changes.append(len(prev - set(active)))
            prev = set(active)
        self.assertLessEqual(max(changes), 4)

    def test_dead_accounts_replaced_from_reserve(self):
        log, _, _ = simulate(60, 10, 48, kill=[(24, list(range(1, 9)))])
        K = log[0][3].active
        late = [a for m, a, s, p in log if m >= 24 * 60 + 15]
        self.assertGreaterEqual(min(late), K - 2)                    # узкий резерв (52 годных) — редкие провалы на 1–2
        self.assertGreaterEqual(sum(late) / len(late), K)            # а в среднем держим не меньше цели

    def test_shortage_reported_when_too_many_die(self):
        log, _, _ = simulate(60, 10, 30, kill=[(10, list(range(1, 41)))])
        modes = {p.mode for m, a, s, p in log if m > 10 * 60 + 5}
        self.assertTrue(modes & {"short", "no_rest", "boost"})
        self.assertTrue(any(p.need_more or p.need_min_more for m, a, s, p in log[-5:]))


class CadencePlanTests(unittest.TestCase):
    def test_plan_in_cadence(self):
        old = (cadence.TARGET_RATE, cadence.AUTO_PLAN)
        cadence.TARGET_RATE, cadence.AUTO_PLAN = 10.0, True
        try:
            with tempfile.TemporaryDirectory() as d:
                N, t0 = 60, 1_700_000_000.0

                def write_status(now, dead=()):
                    for i in range(1, N + 1):
                        if i in dead:
                            continue
                        with open(os.path.join(d, f"parser_{i}.json"), "w") as f:
                            json.dump({"index": i, "state": "ok", "ts": now, "page_avg": 20.0}, f)

                write_status(t0)
                c = {i: cadence.Cadence(i, base_dir=d, mode="grid", base_interval_fn=lambda: 17.9) for i in (1, 30, 60)}
                self.assertTrue(all(x.plan_on for x in c.values()))
                for x in c.values():
                    x.refresh(t0 + 5)
                plan = c[1].plan
                self.assertIsNotNone(plan)
                self.assertEqual(c[1].active, c[30].active)                  # все видят один и тот же план
                self.assertEqual(len(c[1].active), plan["active"])
                self.assertTrue(set(c[1].members) <= c[1].active)
                resting = [i for i in (1, 30, 60) if i not in c[1].active]
                working = [i for i in (1, 30, 60) if i in c[1].active]
                for i in resting:
                    self.assertIsNotNone(c[i].rest_info(t0 + 5))
                for i in working:
                    self.assertIsNone(c[i].rest_info(t0 + 5))
                # план записан для `planner.py --live`
                self.assertTrue(os.path.isfile(os.path.join(d, "plan.json")))
                # через 5 часов смены закончились: часть аккаунтов поменялась, число работающих держится
                before = set(c[1].active)
                t = t0
                for step_min in range(0, 5 * 60, 1):
                    t = t0 + 60 * (step_min + 1) + 5
                    write_status(t)
                    for x in c.values():
                        x.refresh(t)
                self.assertNotEqual(before, c[1].active)
                self.assertGreaterEqual(len(c[1].active), plan["active"])
        finally:
            cadence.TARGET_RATE, cadence.AUTO_PLAN = old


if __name__ == "__main__":
    unittest.main()
