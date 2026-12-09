"""Запуск (из parser/): python -m unittest discover -s tests -v"""
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import jitter


class SlotJitterTests(unittest.TestCase):
    def test_bounded_by_rate_limit(self):
        # 41 аккаунт: цикл 164 с, лимит аккаунта 18.4 с → сдвиг не больше pct*cycle = 41 с
        rng = random.Random(1)
        shifts = [jitter.slot_jitter(rng, 164.0, 4.0, 18.4, pct=0.25, hiccup_prob=0.0) for _ in range(5000)]
        self.assertLessEqual(max(shifts), 41.0 + 1e-6)
        self.assertGreaterEqual(min(shifts), -41.0 - 1e-6)
        self.assertGreater(max(shifts) - min(shifts), 60)          # разброс реально большой, а не 0.6 с

    def test_consecutive_polls_never_below_limit(self):
        # два соседних запроса аккаунта: интервал ≥ cycle − 2·сдвиг ≥ base·1.05 (при неотрицательном запасе)
        rng = random.Random(2)
        cycle, base = 60.0, 18.4
        for _ in range(5000):
            a = jitter.slot_jitter(rng, cycle, 4.0, base, pct=0.9, hiccup_prob=0.0)
            b = jitter.slot_jitter(rng, cycle, 4.0, base, pct=0.9, hiccup_prob=0.0)
            self.assertGreaterEqual(cycle + b - a, base * 1.05 - 1e-6)

    def test_small_cycle_falls_back_to_legacy(self):
        rng = random.Random(3)
        shifts = [jitter.slot_jitter(rng, 18.0, 18.0, 18.4, pct=0.5, hiccup_prob=0.0) for _ in range(500)]
        self.assertLessEqual(max(abs(x) for x in shifts), 0.15 * 18.0 + 1e-6)

    def test_hiccups_only_forward_and_rare(self):
        rng = random.Random(4)
        base = [jitter.slot_jitter(random.Random(9), 164.0, 4.0, 18.4, pct=0.0, hiccup_prob=0.0)]
        shifts = [jitter.slot_jitter(rng, 164.0, 4.0, 18.4, pct=0.0, hiccup_prob=0.1) for _ in range(5000)]
        big = [s for s in shifts if s > 0.15 * 4.0 + 1e-6]
        self.assertTrue(200 < len(big) < 800)                       # ≈10%
        self.assertTrue(all(jitter.HICCUP_MIN_SEC - 1 <= s <= jitter.HICCUP_MAX_SEC + 1 for s in big))

    def test_off(self):
        rng = random.Random(5)
        s = [jitter.slot_jitter(rng, 164.0, 4.0, 18.4, pct=0.0, hiccup_prob=0.0) for _ in range(200)]
        self.assertLessEqual(max(abs(x) for x in s), 0.15 * 4.0 + 1e-6)


class BreakTests(unittest.TestCase):
    def test_break_schedule(self):
        rng = random.Random(1)
        xs = [jitter.next_break_in(rng, 60) for _ in range(1000)]
        self.assertTrue(all(1800 <= x <= 5400 for x in xs))
        self.assertEqual(jitter.next_break_in(rng, 0), 0.0)

    def test_break_length(self):
        rng = random.Random(2)
        xs = [jitter.break_length(rng, 120, 480) for _ in range(1000)]
        self.assertTrue(all(120 <= x <= 480 for x in xs))


class RateSafetyTests(unittest.TestCase):
    def test_safety_caps_account_load(self):
        import cadence
        old = cadence.RATE_SAFETY
        try:
            for safety in (1.03, 1.6, 2.0):
                cadence.RATE_SAFETY = safety
                # поток настолько плотный, что шаг сжимается до минимума: нагрузка аккаунта = base / (N·Δ)
                delta = 5.0
                for _ in range(40):
                    delta = cadence.compute_delta(delta, r_cap=100.0, page=20, n_members=41, base_interval=18.4, max_spacing=4.0)
                load = 18.4 / (41 * delta)
                self.assertAlmostEqual(load, 1.0 / safety, places=2)
        finally:
            cadence.RATE_SAFETY = old


if __name__ == "__main__":
    unittest.main()
