"""Pool pilot metrics (spec section 2): daily numbers, the baseline table, the CLI."""
import contextlib
import io
import json
import os
import stat
from datetime import datetime, timezone
from unittest import mock

from tests.helpers import FleetTestCase

DAY = "2026-10-23"
D0 = int(datetime(2026, 10, 23, 0, 0, tzinfo=timezone.utc).timestamp())
D1 = D0 + 86400


class PoolMetricsTest(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib.pool import cli, config, metrics, queue
        self.metrics, self.queue, self.cli, self.config = metrics, queue, cli, config
        self.db = queue.open_db()
        self.baseline = os.path.join(self.fleet.home, "health.json")
        self.cfg = config.load()
        self.cfg["baseline_file"] = self.baseline
        self.cfg["timezone"] = "UTC"
        self.cfg["lanes"] = {"ce-o7": {"repos": ["workflow-builder"]}, "ux-ds2": {"repos": ["workflow-builder"]}}
        p = mock.patch.object(config, "load", return_value=self.cfg)
        p.start()
        self.addCleanup(p.stop)

    def ev(self, ts, lane, kind, detail, task=""):
        self.queue.log_event(self.db, ts, task, lane, kind, detail)

    def test_idle_with_ready_counts_only_when_work_was_ready(self):
        for i in range(5):
            self.metrics.record_idle(self.db, D0 + 3600 + 60 * i, "ce-o7", True)
        for i in range(7):  # idle, but nothing was ready: does not count
            self.metrics.record_idle(self.db, D0 + 7200 + 60 * i, "ce-o7", False)
        self.metrics.record_idle(self.db, D0 + 100, "ux-ds2", True)
        d = self.metrics.daily(self.db, DAY, self.cfg)
        self.assertEqual(d["idle_with_ready_min"], {"ce-o7": 5, "ux-ds2": 1})

    def test_deliveries_without_result_means_no_final_result(self):
        for i, detail in enumerate(["card sent", "card rate_limited", "fixes busy", "fixes down",
                                    "coordinator undelivered", "coordinator failed", "card sent"]):
            self.ev(D0 + 10 + i, "ce-o7", "deliver", detail)
        self.ev(D0 + 50, "ce-o7", "gh_sync", "x -> y busy")  # not a delivery
        d = self.metrics.daily(self.db, DAY, self.cfg)
        self.assertEqual(d["deliveries_without_result"], 2)  # the two coordinator failures, never followed by sent
        self.assertEqual(d["refused"], 2)  # busy and down are receipts, reported apart
        self.assertEqual(d["deliveries"], 7)

    def test_a_later_sent_for_the_same_lane_and_kind_resolves_a_failure(self):
        self.ev(D0 + 1, "ce-o7", "deliver", "fixes failed")
        self.ev(D0 + 2, "ce-o7", "deliver", "fixes sent")
        self.ev(D0 + 3, "ux-ds2", "deliver", "card pending")  # a reservation left forever
        self.ev(D0 + 4, "ce-o7", "deliver", "card error")
        self.ev(D0 + 5, "ux-ds2", "deliver", "fixes sent")  # another kind: does not resolve the card
        self.assertEqual(self.metrics.daily(self.db, DAY, self.cfg)["deliveries_without_result"], 2)

    def test_unowned_merge_does_not_break_write_daily(self):
        self.ev(D0 + 5, None, "gh_sync", "pr_open -> merged (#4)", "C-T1")
        self.ev(D0 + 6, "ce-o7", "gh_sync", "pr_open -> merged (#5)", "C-T2")
        d = self.metrics.daily(self.db, DAY, self.cfg)
        self.assertEqual(d["tasks_merged"], {"unowned": 1, "ce-o7": 1})
        path = self.metrics.write_daily(self.db, DAY, D0 + 100, self.cfg)
        with open(path) as f:
            self.assertEqual(json.load(f)["tasks_merged"], {"unowned": 1, "ce-o7": 1})

    def test_no_samples_is_n_a_not_zero(self):
        def idle_row():
            t = self.metrics.table(self.db, self.cfg, 1, DAY)
            return next(l.split() for l in t.splitlines() if l.startswith("idle_with_ready_min"))
        self.assertEqual(idle_row()[1], "n/a")
        self.metrics.record_idle(self.db, D0 + 1, "ce-o7", False)  # a sample exists, none with work ready
        self.assertEqual(idle_row()[1], "0.0")

    def test_baseline_rejects_nan_and_negative(self):
        with open(self.baseline, "w") as f:
            f.write('{"%s": {"x": {"idle_with_work": NaN, "tasks_merged": -3}, "y": {"idle_with_work": 10, "tasks_merged": 2}}}' % DAY)
        b = self.metrics.baseline(self.cfg, [DAY], {"ce-o7"})
        self.assertEqual(b, {"idle": 10.0, "merged": 2.0})

    def test_tasks_merged_and_detect_minutes(self):
        self.ev(D0 + 5, "ce-o7", "gh_sync", "pr_open -> merged (#4)", "C-T1")
        self.ev(D0 + 6, "ce-o7", "gh_sync", "pr_open -> merged (#5)", "C-T2")
        self.ev(D0 + 7, "ux-ds2", "gh_sync", "claimed -> pr_open (#6)", "C-T3")
        self.ev(D0 + 8, "ux-ds2", "gh_sync", "pr_open -> merged (#7)", "C-T4")
        self.metrics.record_stall(self.db, D0 + 500, "ce-o7", 4)
        self.metrics.record_stall(self.db, D0 + 900, "ux-ds2", 9)
        d = self.metrics.daily(self.db, DAY, self.cfg)
        self.assertEqual(d["tasks_merged"], {"ce-o7": 2, "ux-ds2": 1})
        self.assertEqual(d["detect_minutes"], 9)

    def test_dispatch_interventions_counts_cli_event_kinds(self):
        log = self.queue.log_event
        log(self.db, D0 + 1, "C-T1", "human", "queue_set", "merged")
        log(self.db, D0 + 2, "C-T2", "human", "queue_dep", "C-T1")
        log(self.db, D0 + 3, None, "ce-o7", "lane_add", "human")
        log(self.db, D0 + 4, "C-T3", None, "claim", "push fallback")  # the dispatcher itself: not counted
        log(self.db, D1 + 1, None, "ux-ds2", "lane_add", "human")  # next day
        self.assertEqual(self.metrics.daily(self.db, DAY, self.cfg)["dispatch_interventions"], 3)

    def test_lane_add_logs_lane_add_once(self):
        with mock.patch("fleetlib.pool.lanes.register", return_value={
                "name": "pool/ce-o7", "session_id": "s1", "tmux_target": "main:ce-o7"}):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(self.cli.main(["lane", "add", "ce-o7"]), 0)
        rows = [tuple(r) for r in self.db.execute("SELECT kind, detail FROM events")]
        self.assertEqual(rows, [("lane_add", "human")])

    def test_empty_db(self):
        d = self.metrics.daily(self.db, DAY, self.cfg)
        self.assertEqual(d, {"day": DAY, "idle_with_ready_min": {}, "idle_lanes": [], "deliveries_without_result": 0,
                             "detect_minutes": None, "tasks_merged": {}, "dispatch_interventions": 0,
                             "refused": 0, "deliveries": 0, "idle_samples": 0})

    def test_day_boundaries(self):
        self.ev(D0, "ce-o7", "deliver", "card failed")          # first second of the day
        self.ev(D1 - 1, "ce-o7", "deliver", "card failed")      # last second
        self.ev(D0 - 1, "ce-o7", "deliver", "card failed")      # previous day
        self.ev(D1, "ce-o7", "deliver", "card failed")          # next day
        self.assertEqual(self.metrics.daily(self.db, DAY, self.cfg)["deliveries_without_result"], 2)

    def test_timezone_sets_the_day(self):
        self.cfg["timezone"] = "Asia/Kolkata"  # +05:30: the day starts at D0 - 19800
        self.ev(D0 - 19800, "ce-o7", "deliver", "card failed")
        self.ev(D0 - 19801, "ce-o7", "deliver", "card failed")
        self.assertEqual(self.metrics.daily(self.db, DAY, self.cfg)["deliveries_without_result"], 1)

    def test_bad_day_raises_value_error(self):
        with self.assertRaises(ValueError):
            self.metrics.daily(self.db, "yesterday", self.cfg)

    def test_write_daily_is_private_and_has_no_pane_text(self):
        self.ev(D0 + 1, "ce-o7", "deliver", "card failed", "C-T1")
        self.ev(D0 + 2, "ce-o7", "note", "SECRET PANE TEXT $ ls")
        os.umask(0o022)
        p = self.metrics.write_daily(self.db, DAY, D0 + 80000, self.cfg)
        self.assertEqual(p, os.path.join(self.queue.pool_dir(), "metrics", DAY + ".json"))
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(p)).st_mode), 0o700)
        with open(p) as f:
            text = f.read()
        self.assertNotIn("SECRET", text)
        self.assertEqual(json.loads(text)["deliveries_without_result"], 1)

    def seed_week(self):
        for n in range(3):  # three days, ce-o7 idle 2/day, ux-ds2 idle 4/day; ce-o7 merges 1/day
            base = D0 + n * 86400
            for i in range(2):
                self.metrics.record_idle(self.db, base + 60 * i, "ce-o7", True)
            for i in range(4):
                self.metrics.record_idle(self.db, base + 60 * i, "ux-ds2", True)
            self.ev(base + 9, "ce-o7", "gh_sync", "pr_open -> merged (#1)", "T%d" % n)

    def write_baseline(self, data):
        with open(self.baseline, "w") as f:
            json.dump(data, f)

    def test_metrics_table_against_baseline(self):
        self.seed_week()
        days = {}
        for n in range(3):
            day = "2026-10-%02d" % (23 + n)
            days[day] = {"ce-o7": {"idle_with_work": 99}, "ux-ds2": {"idle_with_work": 99},  # pilot lanes ignored
                         "ce-a1": {"idle_with_work": 60, "tasks_merged": 2},
                         "ce-b2": {"idle_with_work": 120, "tasks_merged": 1}}
        self.write_baseline(days)
        out = self.metrics.table(self.db, self.cfg, 3, "2026-10-25")
        lines = out.splitlines()
        row = {l.split()[0]: l.split() for l in lines}
        self.assertEqual(row["idle_with_ready_min"][1:3], ["3.0", "90.0"])      # mean pilot lane-day vs baseline
        self.assertEqual(row["tasks_merged"][1:3], ["0.5", "1.5"])
        self.assertEqual(row["deliveries_without_result"][1], "0")
        self.assertIn("ce-o7", out)
        self.assertIn("-96.7%", out)  # (3 - 90) / 90

    def test_table_idle_mean_divides_by_sampled_lane_days(self):
        # 2 lanes x 3 days = 6 lane-days, but only one lane on one day has samples: 20 min / 1, not 20 / 6
        for i in range(20):
            self.metrics.record_idle(self.db, D0 + 3600 + 60 * i, "ce-o7", True)
        row = {l.split()[0]: l.split() for l in self.metrics.table(self.db, self.cfg, 3, DAY).splitlines()}
        self.assertEqual(row["idle_with_ready_min"][1], "20.0")
        for i in range(10):  # a second day, second lane: 30 / 2 pairs
            self.metrics.record_idle(self.db, D0 + 86400 + 60 * i, "ux-ds2", True)
        row = {l.split()[0]: l.split() for l in self.metrics.table(self.db, self.cfg, 3, "2026-10-%02d" % (int(DAY[-2:]) + 1)).splitlines()}
        self.assertEqual(row["idle_with_ready_min"][1], "15.0")

    def test_prune_drops_old_samples_only(self):
        now = D0 + 30 * 86400
        self.ev(now - 15 * 86400, "ce-o7", "lane_idle", "ready")
        self.ev(now - 15 * 86400, "ce-o7", "stall_detected", "9")
        self.ev(now - 15 * 86400, "ce-o7", "review", "MERGE-OK")
        self.ev(now - 86400, "ce-o7", "lane_idle", "ready")
        self.assertEqual(self.metrics.prune(self.db, now), 2)
        self.assertEqual(sorted(r[0] for r in self.db.execute("SELECT kind FROM events")), ["lane_idle", "review"])

    def test_table_without_baseline_shows_na(self):
        self.seed_week()
        out = self.metrics.table(self.db, self.cfg, 3, "2026-10-25")  # no file
        self.assertIn("n/a", out)
        self.write_baseline("not a dict")
        self.assertIn("n/a", self.metrics.table(self.db, self.cfg, 3, "2026-10-25"))
        with open(self.baseline, "w") as f:
            f.write("{broken")
        self.assertIn("n/a", self.metrics.table(self.db, self.cfg, 3, "2026-10-25"))

    def test_table_on_empty_db_does_not_crash(self):
        out = self.metrics.table(self.db, self.cfg, 7, "2026-10-25")
        self.assertIn("idle_with_ready_min", out)

    def test_table_has_no_pane_text(self):
        self.ev(D0 + 2, "ce-o7", "note", "SECRET PANE TEXT")
        self.assertNotIn("SECRET", self.metrics.table(self.db, self.cfg, 3, "2026-10-25"))

    def test_cli_metrics_prints_table(self):
        self.seed_week()
        buf = io.StringIO()
        with mock.patch.object(self.metrics, "today", return_value="2026-10-25"), contextlib.redirect_stdout(buf):
            self.assertEqual(self.cli.main(["metrics", "--days", "3"]), 0)
        self.assertIn("idle_with_ready_min", buf.getvalue())
        self.assertIn("n/a", buf.getvalue())  # baseline file absent
        with self.assertRaises(SystemExit):
            self.cli.main(["metrics", "--days", "0"])
