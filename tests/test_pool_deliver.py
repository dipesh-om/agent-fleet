"""Pool delivery: fleet-say only (Task 1 verdict: say-only), logged receipts, card rate limit, alerts."""
import os
from unittest import mock

from tests.helpers import FleetTestCase


class PoolDeliverTest(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib.pool import config, deliver, queue
        self.deliver, self.queue = deliver, queue
        self.db = queue.open_db()
        self.alerts = os.path.join(self.fleet.home, "alerts")
        cfg = config.load()
        cfg["alerts_dir"] = self.alerts
        p = mock.patch.object(config, "load", return_value=cfg)
        p.start()
        self.addCleanup(p.stop)

    def events(self):
        return [tuple(r) for r in self.db.execute("SELECT lane, kind, detail FROM events WHERE kind='deliver' ORDER BY rowid")]

    def say(self, *results):
        res = list(results) or [(True, "sent", "")]
        return mock.patch("fleetlib.say.say_ex", side_effect=lambda *a, **k: res.pop(0) if len(res) > 1 else res[0])

    def test_prefix_and_cap_false(self):
        with self.say() as m:
            ok, code = self.deliver.send(self.db, "ce-o7", "do the thing", 1000, "card")
        self.assertEqual((ok, code), (True, "sent"))
        args, kwargs = m.call_args
        self.assertEqual(args[0], "pool/ce-o7")
        self.assertEqual(args[1], "[from pool] do the thing")
        self.assertEqual(args[2], 1000)
        self.assertIs(kwargs.get("cap", args[3] if len(args) > 3 else None), False)

    def test_multiline_text_is_flattened(self):
        with self.say() as m:
            self.deliver.send(self.db, "ce-o7", "line one\n\nline two\n", 1000, "fixes")
        self.assertEqual(m.call_args[0][1], "[from pool] line one line two")

    def test_undelivered_card_still_holds_the_rate_limit_slot(self):
        with self.say((False, "undelivered", ""), (True, "sent", "")):
            self.assertEqual(self.deliver.send(self.db, "ce-o7", "a", 1000, "card"), (False, "undelivered"))
            self.assertEqual(self.deliver.send(self.db, "ce-o7", "b", 1100, "card"), (False, "rate_limited"))
            self.assertEqual(self.deliver.send(self.db, "ce-o7", "c", 1400, "card"), (True, "sent"))

    def test_card_rate_limit(self):
        with self.say() as m:
            self.assertEqual(self.deliver.send(self.db, "ce-o7", "a", 1000, "card"), (True, "sent"))
            self.assertEqual(self.deliver.send(self.db, "ce-o7", "b", 1100, "card"), (False, "rate_limited"))
            self.assertEqual(m.call_count, 1)
            # other lanes, other kinds, and a later card are not limited
            self.assertEqual(self.deliver.send(self.db, "ux-ds2", "c", 1100, "card")[0], True)
            self.assertEqual(self.deliver.send(self.db, "ce-o7", "d", 1100, "fixes")[0], True)
            self.assertEqual(self.deliver.send(self.db, "ce-o7", "e", 1100, "coordinator")[0], True)
            self.assertEqual(self.deliver.send(self.db, "ce-o7", "f", 1301, "card")[0], True)

    def test_failed_card_does_not_start_the_limit(self):
        with self.say((False, "busy", ""), (True, "sent", "")):
            self.assertEqual(self.deliver.send(self.db, "ce-o7", "a", 1000, "card"), (False, "busy"))
            self.assertEqual(self.deliver.send(self.db, "ce-o7", "a", 1010, "card"), (True, "sent"))

    def test_two_failures_write_alert(self):
        path = os.path.join(self.alerts, "ALERT-delivery.md")
        with self.say((False, "busy", ""), (False, "undelivered", ""), (False, "down", "")):
            self.deliver.send(self.db, "ce-o7", "a", 1000, "fixes")
            self.assertFalse(os.path.exists(path))
            self.deliver.send(self.db, "ce-o7", "b", 1500, "fixes")
            with open(path) as f:
                lines = f.read().splitlines()
            self.assertEqual(len([l for l in lines if "ce-o7" in l]), 1)
            self.deliver.send(self.db, "ce-o7", "c", 1550, "fixes")
            with open(path) as f:
                self.assertEqual(len([l for l in f.read().splitlines() if "ce-o7" in l]), 1)  # overwritten, not appended
        self.assertEqual(os.stat(path).st_mode & 0o077, 0)

    def test_failures_spread_over_time_do_not_alert(self):
        with self.say((False, "busy", "")):
            self.deliver.send(self.db, "ce-o7", "a", 1000, "fixes")
            self.deliver.send(self.db, "ce-o7", "b", 1601, "fixes")
        self.assertFalse(os.path.exists(os.path.join(self.alerts, "ALERT-delivery.md")))

    def test_every_send_logged_with_code(self):
        with self.say((True, "sent", ""), (False, "busy", ""), (False, "down", "")):
            self.deliver.send(self.db, "ce-o7", "a", 1000, "card")
            self.deliver.send(self.db, "ce-o7", "b", 1010, "fixes")
            self.deliver.send(self.db, "ux-ds2", "c", 1020, "coordinator")
            self.deliver.send(self.db, "ce-o7", "d", 1030, "card")  # rate limited, still logged
        self.assertEqual(self.events(), [
            ("ce-o7", "deliver", "card sent"), ("ce-o7", "deliver", "fixes busy"),
            ("ux-ds2", "deliver", "coordinator down"), ("ce-o7", "deliver", "card rate_limited")])

    def test_log_holds_no_message_text(self):
        with self.say():
            self.deliver.send(self.db, "ce-o7", "secret-ish words", 1000, "fixes")
        self.assertNotIn("secret", repr(self.events()))

    def test_say_crash_is_a_failed_receipt(self):
        with mock.patch("fleetlib.say.say_ex", side_effect=OSError("boom")):
            self.assertEqual(self.deliver.send(self.db, "ce-o7", "a", 1000, "fixes"), (False, "failed"))
        self.assertEqual(self.events(), [("ce-o7", "deliver", "fixes failed")])

    def test_alert_clears_when_a_send_succeeds(self):
        path = os.path.join(self.alerts, "ALERT-delivery.md")
        with self.say((False, "busy", ""), (False, "down", ""), (False, "busy", ""), (False, "down", ""),
                      (True, "sent", "")):
            self.deliver.send(self.db, "ce-o7", "a", 1000, "fixes")
            self.deliver.send(self.db, "ce-o7", "b", 1010, "fixes")
            self.deliver.send(self.db, "ux-ds2", "c", 1020, "fixes")
            self.deliver.send(self.db, "ux-ds2", "d", 1030, "fixes")
            with open(path) as f:
                text = f.read()
            self.assertIn("ce-o7", text)
            self.assertIn("ux-ds2", text)
            self.deliver.send(self.db, "ce-o7", "e", 1040, "fixes")  # ce-o7 recovers
            with open(path) as f:
                text = f.read()
            self.assertNotIn("ce-o7", text)
            self.assertIn("ux-ds2", text)

    def test_alert_file_removed_when_empty(self):
        path = os.path.join(self.alerts, "ALERT-delivery.md")
        with self.say((False, "busy", ""), (False, "busy", ""), (True, "sent", "")):
            self.deliver.send(self.db, "ce-o7", "a", 1000, "fixes")
            self.deliver.send(self.db, "ce-o7", "b", 1010, "fixes")
            self.assertTrue(os.path.exists(path))
            self.deliver.send(self.db, "ce-o7", "c", 1020, "fixes")
        self.assertFalse(os.path.exists(path))

    def test_card_in_flight_blocks_a_second_card(self):
        inner = []

        def fake(name, msg, now, cap=True):
            inner.append(self.deliver.send(self.db, "ce-o7", "again", now + 1, "card"))
            return True, "sent", ""
        with mock.patch("fleetlib.say.say_ex", side_effect=fake):
            self.assertEqual(self.deliver.send(self.db, "ce-o7", "a", 1000, "card"), (True, "sent"))
        self.assertEqual(inner, [(False, "rate_limited")])
        self.assertEqual(self.events()[-2:], [("ce-o7", "deliver", "card sent"), ("ce-o7", "deliver", "card rate_limited")])
