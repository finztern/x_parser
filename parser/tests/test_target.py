"""Режим целевой скорости пула (cadence.compute_target_delta) и ёмкость по аккаунтам."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import cadence


class TargetDeltaTests(unittest.TestCase):
    def test_start_value(self):
        d, unmet = cadence.compute_target_delta(None, None, 10.0, 20.0, 0.45, 4.0)
        self.assertAlmostEqual(d, 0.9 * 20 / 10, places=3)          # 1.8 с между запросами пула
        self.assertFalse(unmet)

    def test_restart_from_grid_max_rate(self):
        # раньше работали на максимуме (Δ≈0.45): новая цель не должна ползти к ней 10 минут
        d, _ = cadence.compute_target_delta(0.45, 30.0, 10.0, 20.0, 0.45, 4.0)
        self.assertAlmostEqual(d, 1.8, places=3)

    def test_closed_loop_converges(self):
        # модель: захват = min(20·0.8 / Δ, ∞) твитов/с; цель 10 → Δ* = 1.6
        d, rate = 1.8, 0.0
        for _ in range(40):
            rate = 20 * 0.8 / d
            d, _ = cadence.compute_target_delta(d, rate, 10.0, 20.0, 0.45, 4.0)
        self.assertAlmostEqual(20 * 0.8 / d, 10.0, delta=0.6)

    def test_no_data_keeps_step(self):
        d, _ = cadence.compute_target_delta(1.7, 0.0, 10.0, 20.0, 0.45, 4.0)
        self.assertEqual(d, 1.7)

    def test_unreachable_target_reported(self):
        # 5 аккаунтов: d_min = 18.4/5 = 3.7 с → максимум 20/3.7 ≈ 5 твитов/с, цель 10 недостижима
        d, unmet = cadence.compute_target_delta(3.7, 4.2, 10.0, 20.0, 3.7, 4.0)
        self.assertAlmostEqual(d, 3.7, places=2)
        self.assertTrue(unmet)

    def test_account_load_at_target(self):
        # 41 аккаунт, цель 10/с: Δ=1.8 → цикл аккаунта 74 с → нагрузка 18.4/74 ≈ 25% лимита вместо ~97%
        d, _ = cadence.compute_target_delta(None, None, 10.0, 20.0, 18.4 * 1.03 / 41, 4.0)
        load = 18.4 / (41 * d)
        self.assertTrue(0.2 < load < 0.3, load)


if __name__ == "__main__":
    unittest.main()
