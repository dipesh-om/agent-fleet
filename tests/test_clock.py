from datetime import datetime, timezone

from tests.helpers import FleetTestCase


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


class ClockTest(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import clock
        self.clock = clock
        self.cfg = {"timezone": "Europe/Berlin", "digest": ["10:00", "18:00"]}

    def test_fires_once_in_local_time(self):
        now = utc(2026, 9, 29, 8, 5)  # 10:05 Berlin (CEST)
        fired = []
        self.assertEqual(self.clock.due_digests(self.cfg, now, fired), ["10:00"])
        self.clock.mark_fired(fired, self.cfg, now, ["10:00"])
        self.assertEqual(fired, ["2026-09-29 10:00"])
        self.assertEqual(self.clock.due_digests(self.cfg, now, fired), [])
        self.assertEqual(self.clock.due_digests(self.cfg, utc(2026, 9, 29, 8, 7), fired), [])

    def test_not_late(self):
        self.assertEqual(self.clock.due_digests(self.cfg, utc(2026, 9, 29, 9, 30), []), [])  # 11:30 local
        self.assertEqual(self.clock.due_digests(self.cfg, utc(2026, 9, 29, 8, 0), []), ["10:00"])  # exactly on time
        self.assertEqual(self.clock.due_digests(self.cfg, utc(2026, 9, 29, 8, 59), []), ["10:00"])
        self.assertEqual(self.clock.due_digests(self.cfg, utc(2026, 9, 29, 9, 0), []), [])  # 60 min: too late

    def test_not_early(self):
        self.assertEqual(self.clock.due_digests(self.cfg, utc(2026, 9, 29, 7, 59), []), [])

    def test_next_day_fires_again(self):
        fired = ["2026-09-29 10:00"]
        self.assertEqual(self.clock.due_digests(self.cfg, utc(2026, 9, 30, 8, 5), fired), ["10:00"])

    def test_evening_and_both(self):
        self.assertEqual(self.clock.due_digests(self.cfg, utc(2026, 9, 29, 16, 20), []), ["18:00"])
        cfg = {"timezone": "UTC", "digest": ["10:00", "10:30"]}
        self.assertEqual(self.clock.due_digests(cfg, utc(2026, 9, 29, 10, 40), []), ["10:00", "10:30"])

    def test_invalid_timezone_falls_back_to_utc(self):
        cfg = {"timezone": "Not/AZone", "digest": ["10:00"]}
        self.assertEqual(self.clock.due_digests(cfg, utc(2026, 9, 29, 10, 5), []), ["10:00"])
        self.assertEqual(self.clock.due_digests({"digest": ["10:00"]}, utc(2026, 9, 29, 10, 5), []), ["10:00"])

    def test_bad_digest_entries_ignored(self):
        cfg = {"timezone": "UTC", "digest": ["soon", "25:00", 10, "10:00"]}
        self.assertEqual(self.clock.due_digests(cfg, utc(2026, 9, 29, 10, 5), []), ["10:00"])

    def test_mark_fired_keeps_list_short(self):
        fired = [f"2026-01-{d:02d} 10:00" for d in range(1, 21)]
        self.clock.mark_fired(fired, self.cfg, utc(2026, 9, 29, 8, 5), ["10:00"])
        self.assertEqual(fired[-1], "2026-09-29 10:00")
        self.assertLessEqual(len(fired), 10)
