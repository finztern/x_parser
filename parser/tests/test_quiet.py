"""Запуск (из parser/): python -m unittest discover -s tests -v"""
import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import quiet


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


class QuietTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(quiet.parse_window("1-6"), (60, 360))
        self.assertEqual(quiet.parse_window("23:30-5:15"), (1410, 315))
        self.assertIsNone(quiet.parse_window(""))
        self.assertIsNone(quiet.parse_window("abc"))
        self.assertIsNone(quiet.parse_window("3-3"))

    def test_inside_and_outside_utc(self):
        self.assertIsNotNone(quiet.quiet_end(utc(2026, 12, 9, 3, 30), "1-6", "UTC", "k", 0))
        self.assertIsNone(quiet.quiet_end(utc(2026, 12, 9, 12, 0), "1-6", "UTC", "k", 0))
        end = quiet.quiet_end(utc(2026, 12, 9, 3, 30), "1-6", "UTC", "k", 0)
        self.assertEqual((end.hour, end.minute), (6, 0))

    def test_wraps_midnight(self):
        self.assertIsNotNone(quiet.quiet_end(utc(2026, 12, 9, 23, 30), "23-5", "UTC", "k", 0))
        self.assertIsNotNone(quiet.quiet_end(utc(2026, 12, 10, 2, 0), "23-5", "UTC", "k", 0))
        self.assertIsNone(quiet.quiet_end(utc(2026, 12, 10, 6, 0), "23-5", "UTC", "k", 0))

    def test_timezone(self):
        # 00:30 UTC = 03:30 в Москве → внутри окна 1-6 по Москве, но вне окна по UTC
        self.assertIsNotNone(quiet.quiet_end(utc(2026, 12, 9, 0, 30), "1-6", "Europe/Moscow", "k", 0))
        self.assertIsNone(quiet.quiet_end(utc(2026, 12, 9, 10, 0), "1-6", "Europe/Moscow", "k", 0))

    def test_jitter_deterministic_and_differs_per_account(self):
        now = utc(2026, 12, 9, 3, 0)
        a1 = quiet.quiet_end(now, "1-6", "UTC", "acc1", 40)
        a2 = quiet.quiet_end(now, "1-6", "UTC", "acc1", 40)
        b = quiet.quiet_end(now, "1-6", "UTC", "acc2", 40)
        self.assertEqual(a1, a2)
        self.assertNotEqual(a1, b)
        self.assertLessEqual(abs((a1 - utc(2026, 12, 9, 6, 0)).total_seconds()), 40 * 60)

    def test_off(self):
        self.assertIsNone(quiet.quiet_end(utc(2026, 12, 9, 3, 0), "", "UTC", "k", 40))


if __name__ == "__main__":
    unittest.main()
