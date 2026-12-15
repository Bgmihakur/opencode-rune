import pathlib
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import schedule


class ScheduleTests(unittest.TestCase):
    def test_aware_offset_before_due(self):
        s = {"due_at": "2026-03-01T12:00:00+02:00"}
        now = datetime(2026, 3, 1, 4, 59, 59, tzinfo=timezone.utc)
        self.assertFalse(schedule.is_due(s, now))

    def test_next_window_utc(self):
        s = {"due_at": "2026-03-01T12:00:00+02:00"}
        self.assertEqual(schedule.next_window_start(s, None), "2026-03-01T10:00:00+00:00")


if __name__ == "__main__":
    unittest.main()
