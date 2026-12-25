import os
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from bugpilot import db, schedule


def utc(hour, minute=0, second=0, microsecond=0, *, day=17):
    return datetime(2026, 12, day, hour, minute, second, microsecond, tzinfo=UTC)


def iso(value):
    return value.astimezone(UTC).isoformat()


@contextmanager
def local_timezone(name):
    previous = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        time.tzset()


class Clock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"BUGPILOT_HOME": str(root / "data")}))
        db.setup()
        self.clock = Clock(utc(10))
        self.enterContext(patch.object(schedule, "_now", self.clock))

    def test_interval_must_be_integer_between_one_and_1440(self):
        with db.connect(write=True) as conn:
            for bad in (0, -1, 1441, 15.0, True, "30", None):
                for func in (
                    schedule.reset,
                    schedule.next_scan_at,
                    schedule.take_turn,
                ):
                    with self.subTest(minutes=bad, func=func.__name__):
                        with self.assertRaises(ValueError):
                            func(conn, bad)
        with local_timezone("UTC"):
            with db.connect(write=True) as conn:
                schedule.reset(conn, 1)
                self.assertEqual(schedule.next_scan_at(conn, 1), iso(utc(10, 1)))
                schedule.reset(conn, 1440)
                self.assertEqual(
                    schedule.next_scan_at(conn, 1440),
                    iso(utc(10, day=18)),
                )

    def test_default_30_aligns_to_local_half_hours_and_runs_once(self):
        with local_timezone("Asia/Shanghai"):
            # 01:10 UTC is 09:10 local.
            self.clock.value = utc(1, 10)
            with db.connect(write=True) as conn:
                self.assertEqual(schedule.next_scan_at(conn, 30), iso(utc(1, 30)))
                self.assertFalse(schedule.take_turn(conn, 30))
                self.assertEqual(schedule.next_scan_at(conn, 30), iso(utc(1, 30)))
            self.clock.value = utc(1, 29, 59, 999999)
            with db.connect(write=True) as conn:
                self.assertFalse(schedule.take_turn(conn, 30))
            self.clock.value = utc(1, 30, 0, 200000)
            with db.connect(write=True) as conn:
                self.assertTrue(schedule.take_turn(conn, 30))
                self.assertEqual(schedule.next_scan_at(conn, 30), iso(utc(2)))
                self.assertFalse(schedule.take_turn(conn, 30))
                self.assertEqual(schedule.next_scan_at(conn, 30), iso(utc(2)))

    def test_first_start_at_aligned_minute_runs_but_other_times_wait(self):
        with local_timezone("Asia/Shanghai"):
            self.clock.value = utc(1, 30, 0, 500000)
            with db.connect(write=True) as conn:
                self.assertEqual(schedule.next_scan_at(conn, 30), iso(utc(1, 30)))
            with db.connect(write=True) as conn:
                self.assertTrue(schedule.take_turn(conn, 30))
                self.assertFalse(schedule.take_turn(conn, 30))
                self.assertEqual(schedule.next_scan_at(conn, 30), iso(utc(2)))

    def test_sleep_missed_rounds_catch_up_once_across_restart(self):
        with local_timezone("Asia/Shanghai"):
            self.clock.value = utc(1, 10)
            with db.connect(write=True) as conn:
                schedule.reset(conn, 30)
            # Woke at 12:40 local after missing 09:30 through 12:30.
            self.clock.value = utc(4, 40)
            with db.connect(write=True) as conn:
                self.assertTrue(schedule.take_turn(conn, 30))
                self.assertEqual(schedule.next_scan_at(conn, 30), iso(utc(5)))
                self.assertFalse(schedule.take_turn(conn, 30))
            # A fresh connection sees the persisted due time, not a replay.
            with db.connect(write=True) as conn:
                self.assertFalse(schedule.take_turn(conn, 30))
                self.assertEqual(schedule.next_scan_at(conn, 30), iso(utc(5)))
            self.clock.value = utc(5)
            with db.connect(write=True) as conn:
                self.assertTrue(schedule.take_turn(conn, 30))
                self.assertEqual(schedule.next_scan_at(conn, 30), iso(utc(5, 30)))

    def test_custom_interval_counts_from_save_and_switching_back_realigns(self):
        with local_timezone("UTC"):
            self.clock.value = utc(10, 7, 20)
            with db.connect(write=True) as conn:
                schedule.reset(conn, 15)
                due = schedule.next_scan_at(conn, 15)
                self.assertEqual(due, iso(utc(10, 22)))
                self.assertTrue(due.endswith("+00:00"))
            self.clock.value = utc(10, 21, 59)
            with db.connect(write=True) as conn:
                self.assertFalse(schedule.take_turn(conn, 15))
            self.clock.value = utc(10, 22)
            with db.connect(write=True) as conn:
                self.assertTrue(schedule.take_turn(conn, 15))
                self.assertEqual(schedule.next_scan_at(conn, 15), iso(utc(10, 37)))
                self.assertFalse(schedule.take_turn(conn, 15))
            self.clock.value = utc(10, 37)
            with db.connect(write=True) as conn:
                self.assertTrue(schedule.take_turn(conn, 15))
                self.assertEqual(schedule.next_scan_at(conn, 15), iso(utc(10, 52)))

            # Missed ticks collapse into one catch-up while keeping the saved anchor.
            self.clock.value = utc(10)
            with db.connect(write=True) as conn:
                schedule.reset(conn, 10)
            self.clock.value = utc(10, 45, 30)
            with db.connect(write=True) as conn:
                self.assertTrue(schedule.take_turn(conn, 10))
                self.assertEqual(schedule.next_scan_at(conn, 10), iso(utc(10, 50)))
                self.assertFalse(schedule.take_turn(conn, 10))
            self.clock.value = utc(10, 50)
            with db.connect(write=True) as conn:
                self.assertTrue(schedule.take_turn(conn, 10))
                self.assertEqual(schedule.next_scan_at(conn, 10), iso(utc(11)))

            self.clock.value = utc(10, 47, 10)
            with db.connect(write=True) as conn:
                schedule.reset(conn, 30)
                self.assertEqual(schedule.next_scan_at(conn, 30), iso(utc(11)))
            self.clock.value = utc(11)
            with db.connect(write=True) as conn:
                schedule.reset(conn, 30)
                self.assertEqual(schedule.next_scan_at(conn, 30), iso(utc(11, 30)))

    def test_legacy_unaligned_due_time_normalizes_to_whole_minute_on_turn(self):
        with local_timezone("UTC"):
            with db.connect(write=True) as conn:
                db.save_setting(conn, schedule.KEY, iso(utc(10, 22, 13)))
            self.clock.value = utc(10, 23)
            with db.connect(write=True) as conn:
                self.assertTrue(schedule.take_turn(conn, 15))
                self.assertEqual(schedule.next_scan_at(conn, 15), iso(utc(10, 37)))

    def test_uninitialized_custom_interval_does_not_run_immediately(self):
        with local_timezone("UTC"):
            self.clock.value = utc(10, 7, 20)
            with db.connect(write=True) as conn:
                self.assertEqual(schedule.next_scan_at(conn, 15), iso(utc(10, 22)))
                self.assertFalse(schedule.take_turn(conn, 15))
                self.assertEqual(schedule.next_scan_at(conn, 15), iso(utc(10, 22)))
            self.clock.value = utc(10, 22)
            with db.connect(write=True) as conn:
                self.assertTrue(schedule.take_turn(conn, 15))

    def test_not_due_ticks_do_not_write_and_next_scan_is_read_only(self):
        with local_timezone("UTC"):
            self.clock.value = utc(10, 5)
            with db.connect(write=True) as conn:
                schedule.reset(conn, 30)
            with db.connect(write=True) as conn:
                before = conn.total_changes
                stored = db.setting(conn, schedule.KEY)
                for minute in range(6, 30):
                    self.clock.value = utc(10, minute)
                    self.assertFalse(schedule.take_turn(conn, 30))
                self.assertEqual(conn.total_changes, before)
                self.assertEqual(db.setting(conn, schedule.KEY), stored)
                self.clock.value = utc(10, 30)
                self.assertTrue(schedule.take_turn(conn, 30))
                self.assertEqual(conn.total_changes, before + 1)
            with db.connect() as conn:
                conn.execute("PRAGMA query_only=ON")
                self.assertEqual(schedule.next_scan_at(conn, 30), iso(utc(11)))

            with db.connect(write=True) as conn:
                conn.execute("DELETE FROM settings WHERE key=?", (schedule.KEY,))
            self.clock.value = utc(10, 7, 20)
            with db.connect() as conn:
                conn.execute("PRAGMA query_only=ON")
                self.assertEqual(schedule.next_scan_at(conn, 30), iso(utc(10, 30)))
                self.assertEqual(schedule.next_scan_at(conn, 15), iso(utc(10, 22)))
            with db.connect() as conn:
                self.assertEqual(db.setting(conn, schedule.KEY), "")


if __name__ == "__main__":
    unittest.main()
