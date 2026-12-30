"""Offline tests for the Actions loop timing helper."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.desk_loop import seconds_until_next_mark  # noqa: E402


class DeskLoopTimingTest(unittest.TestCase):
    def test_sleeps_until_next_quarter_hour(self):
        # 12:07:00 UTC -> 8 minutes to 12:15:00
        self.assertEqual(seconds_until_next_mark(now=12 * 3600 + 7 * 60, step=900), 8 * 60)

    def test_on_the_mark_waits_a_full_interval(self):
        self.assertEqual(seconds_until_next_mark(now=900, step=900), 900)


if __name__ == "__main__":
    unittest.main()
