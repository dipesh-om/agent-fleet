import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone

from tests.helpers import FleetTestCase


@dataclass
class Cond:
    key: str
    kind: str
    text: str


def cond(name, kind="stalled", text="stalled 45m"):
    return Cond(f"{name}:{kind}", kind, text)


class EventsTest(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import events, paths
        self.events, self.paths = events, paths

    def test_load_missing_gives_defaults(self):
        st = self.events.load_state()
        self.assertEqual(st["active"], {})
        self.assertEqual(st["pending"], [])
        self.assertEqual(st["sent"], [])
        self.assertEqual(st["last_usage_check"], 0)
        self.assertEqual(st["digest_fired"], [])
        self.assertIs(st["paused_events"], False)
        self.assertEqual(st["quality_sent"], {})

    def test_load_corrupt_gives_defaults(self):
        for junk in ("{not json", "[1, 2]", ""):
            with open(self.paths.tick_path(), "w") as f:
                f.write(junk)
            st = self.events.load_state()
            self.assertEqual(st["pending"], [])
            self.assertIn("quality_sent", st)

    def test_load_fills_missing_keys(self):
        with open(self.paths.tick_path(), "w") as f:
            json.dump({"pending": ["a"]}, f)
        st = self.events.load_state()
        self.assertEqual(st["pending"], ["a"])
        self.assertEqual(st["active"], {})

    def test_save_roundtrip_atomic(self):
        st = self.events.load_state()
        st["pending"] = ["x"]
        self.events.save_state(st)
        self.assertEqual(self.events.load_state()["pending"], ["x"])
        left = [n for n in os.listdir(os.path.dirname(self.paths.tick_path())) if n.startswith("tick.json")]
        self.assertEqual(left, ["tick.json"])

    def test_fresh_fires_once_and_again_after_clear(self):
        st = self.events.load_state()
        c = [cond("myapp/api")]
        self.assertEqual(self.events.fresh(st, c, {"myapp/api"}), ["myapp/api: stalled 45m"])
        self.assertEqual(self.events.fresh(st, c, {"myapp/api"}), [])
        self.assertEqual(self.events.fresh(st, [], {"myapp/api"}), [])
        self.assertEqual(self.events.fresh(st, c, {"myapp/api"}), ["myapp/api: stalled 45m"])

    def test_fresh_keeps_keys_out_of_scope(self):
        st = self.events.load_state()
        self.events.fresh(st, [cond("myapp/api"), cond("myapp/ui")], {"myapp/api", "myapp/ui"})
        # only ui was checked, and it cleared; api was not checked so its key stays
        self.events.fresh(st, [], {"myapp/ui"})
        self.assertIn("myapp/api:stalled", st["active"])
        self.assertNotIn("myapp/ui:stalled", st["active"])
        self.assertEqual(self.events.fresh(st, [cond("myapp/api")], {"myapp/api"}), [])

    def test_fresh_kinds_are_independent(self):
        st = self.events.load_state()
        self.events.fresh(st, [cond("myapp/api", "stalled")], {"myapp/api"})
        out = self.events.fresh(st, [cond("myapp/api", "stalled"), cond("myapp/api", "asking", "asking: \"ok?\"")],
                                {"myapp/api"})
        self.assertEqual(out, ["myapp/api: asking: \"ok?\""])

    def test_cap_30_per_rolling_hour(self):
        st = self.events.load_state()
        self.events.enqueue(st, [f"l{i}" for i in range(35)])
        got = self.events.take_batch(st, 1000.0)
        self.assertEqual(len(got), 30)
        self.assertEqual(got[0], "l0")
        self.assertEqual(len(st["pending"]), 5)
        self.assertEqual(self.events.take_batch(st, 1000.0 + 3599), [])
        self.assertEqual(len(st["pending"]), 5)
        self.assertEqual(self.events.take_batch(st, 1000.0 + 3600), [f"l{i}" for i in range(30, 35)])
        self.assertEqual(st["pending"], [])

    def test_cap_counts_partial_hour(self):
        st = self.events.load_state()
        self.events.enqueue(st, [f"a{i}" for i in range(20)])
        self.assertEqual(len(self.events.take_batch(st, 0.0)), 20)
        self.events.enqueue(st, [f"b{i}" for i in range(20)])
        self.assertEqual(len(self.events.take_batch(st, 60.0)), 10)
        self.assertEqual(len(st["pending"]), 10)

    def test_take_batch_empty_records_nothing(self):
        st = self.events.load_state()
        self.assertEqual(self.events.take_batch(st, 5.0), [])
        self.assertEqual(st["sent"], [])

    def test_format_batch_spec_example(self):
        lines = ["myapp/types: PR #13 draft→ready, mergeable",
                 "myapp/api: stalled 45m (\"waiting on Task 5 agent\"; agent log silent since 21:55)",
                 "myapp/ui: asking: \"api is merged but its client isn't exported — stub it or wait?\""]
        now = datetime(2026, 9, 29, 23, 42, tzinfo=timezone.utc)
        self.assertEqual(self.events.format_batch(lines, now, "UTC"), (
            "[event 23:42] 3 changes\n"
            "- myapp/types: PR #13 draft→ready, mergeable\n"
            "- myapp/api: stalled 45m (\"waiting on Task 5 agent\"; agent log silent since 21:55)\n"
            "- myapp/ui: asking: \"api is merged but its client isn't exported — stub it or wait?\""))

    def test_format_batch_singular_and_timezone(self):
        now = datetime(2026, 9, 29, 21, 42, tzinfo=timezone.utc)
        self.assertEqual(self.events.format_batch(["myapp/api: x"], now, "Europe/Berlin"),
                         "[event 23:42] 1 change\n- myapp/api: x")
        self.assertTrue(self.events.format_batch(["a"], now.timestamp(), "Nope/Zone").startswith("[event 21:42] 1 change"))
