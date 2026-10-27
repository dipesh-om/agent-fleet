"""The default digest hours (10:00 and 18:00 UTC) add an event only inside their hour; the other tick tests must not depend on the time of day."""
from datetime import datetime, timezone

from tests.helpers import FleetTestCase


def epoch(h, m, s=0):
    return datetime(2026, 10, 22, h, m, s, tzinfo=timezone.utc).timestamp()


class DigestHoursTests(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import config, events, tick
        self.tick, self.events = tick, events
        self.cfg = config.load_config()  # no config file: the defaults

    def digests(self, now, cfg=None):
        st = {"digest_fired": []}
        return self.tick._digests(cfg or self.cfg, st, now)

    def test_default_config_has_the_two_digest_times(self):
        self.assertEqual(self.cfg["digest"], ["10:00", "18:00"])

    def test_digest_event_only_in_its_hour(self):
        self.assertEqual(self.digests(epoch(10, 0)), ["digest 10:00"])
        self.assertEqual(self.digests(epoch(10, 17)), ["digest 10:00"])
        self.assertEqual(self.digests(epoch(10, 59, 59)), ["digest 10:00"])
        self.assertEqual(self.digests(epoch(18, 0)), ["digest 18:00"])
        for h, m, s in ((0, 0, 0), (9, 59, 59), (11, 0, 0), (14, 30, 0), (17, 59, 59), (19, 0, 0), (23, 59, 59)):
            self.assertEqual(self.digests(epoch(h, m, s)), [], "%02d:%02d:%02d" % (h, m, s))

    def test_fires_once_per_day_time(self):
        st = {"digest_fired": []}
        self.assertEqual(self.tick._digests(self.cfg, st, epoch(10, 0)), ["digest 10:00"])
        self.assertEqual(self.tick._digests(self.cfg, st, epoch(10, 1)), [])

    def test_no_digest_config_never_fires(self):
        cfg = dict(self.cfg, digest=[])
        for h in (10, 18):
            self.assertEqual(self.digests(epoch(h, 0), cfg), [])
