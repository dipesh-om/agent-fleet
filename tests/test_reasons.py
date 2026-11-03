"""fleetlib.reasons: one reason per lane, first match wins; since/minutes tracking; escalation once."""
import os
import sys
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "lib"))

from fleetlib import reasons  # noqa: E402
from fleetlib.reasons import Facts, classify  # noqa: E402

CODES = ["undelivered", "orphan_process", "mem_hog", "permission_blocked", "usage_limit", "hung_subagent", "cpu_hog",
         "context_full", "ci_failed", "waiting_human", "waiting_dependency", "waiting_ci", "waiting_review", "capped",
         "no_work", "unknown"]
T0 = 1_800_000_000


def F(**kw):
    kw.setdefault("lane", "lane-a")
    kw.setdefault("status", "idle")
    return Facts(**kw)


def code(**kw):
    return classify(F(**kw)).code


ORPH = [{"pid": 5, "rss_mib": 300, "code": "would_reap"}]
MEM = {"tree_mib": 9000, "growth_mib_h": None, "samples": 1, "top": {"name": "node", "rss_mib": 6000, "age_h": 3, "dev_server": False}}
CPU = {"name": "node", "pid": 7, "pct": 95, "minutes": 31}


class Table(unittest.TestCase):
    def test_tables_are_complete_and_ordered(self):
        self.assertEqual(list(reasons.ORDER), CODES)
        for c in CODES + ["working"]:
            self.assertIn(c, reasons.ACTIONS)
            self.assertIn(c, reasons.OWNERS)
            self.assertIn(c, reasons.ESCALATE)
        self.assertEqual(reasons.ESCALATE["mem_hog"], 15)
        self.assertEqual(reasons.ESCALATE["cpu_hog"], 30)
        self.assertEqual(reasons.OWNERS["orphan_process"], "wb-watch")
        self.assertEqual((reasons.OWNERS["permission_blocked"], reasons.ESCALATE["permission_blocked"]), ("human", 0))
        self.assertIn("reaper", reasons.ACTIONS["orphan_process"])


class Detectors(unittest.TestCase):
    def test_busy_lane_is_working(self):
        self.assertEqual(code(status="busy", real_input=True), "working")

    def test_undelivered(self):
        self.assertEqual(code(real_input=True), "undelivered")
        self.assertEqual(code(status="busy", real_input=True), "working")

    def test_orphan_process_idle_or_busy(self):
        self.assertEqual(code(orphans=ORPH), "orphan_process")
        self.assertEqual(code(status="busy", orphans=ORPH), "orphan_process")

    def test_orphan_only_actionable_outcomes_count(self):
        for c in ("would_reap", "reaped", "killed", "skip_lane_busy", "skip_lane_active", "skip_lane_unknown", "skip_merged_listening"):
            self.assertEqual(code(orphans=[{"pid": 1, "rss_mib": 1, "code": c}]), "orphan_process", c)
        for c in ("skip_protected", "skip_wb_live", "skip_runner", "skip_heavy_run", "skip_agent_tree", "skip_systemd_service"):
            self.assertNotEqual(code(orphans=[{"pid": 1, "rss_mib": 1, "code": c}]), "orphan_process", c)

    def test_big_orphan_escalates_now(self):
        small = classify(F(orphans=[{"pid": 1, "rss_mib": 4095, "code": "would_reap"}]))
        big = classify(F(orphans=[{"pid": 1, "rss_mib": 100, "code": "would_reap"}, {"pid": 2, "rss_mib": 4096, "code": "would_reap"}]))
        self.assertIsNone(small.escalate_after_min)
        self.assertEqual(big.escalate_after_min, 0)
        self.assertEqual(big.owner, "wb-watch")

    def test_mem_hog_by_size_and_by_growth(self):
        self.assertEqual(code(mem=dict(MEM, tree_mib=8192)), "mem_hog")
        self.assertEqual(code(mem=dict(MEM, tree_mib=8191)), "unknown")
        grow = dict(MEM, tree_mib=3000, growth_mib_h=1024, samples=3)
        self.assertEqual(code(mem=grow), "mem_hog")
        self.assertEqual(code(mem=dict(grow, growth_mib_h=1023)), "unknown")
        self.assertEqual(code(mem=dict(grow, samples=2)), "unknown")
        self.assertEqual(code(status="busy", mem=MEM), "mem_hog")
        r = classify(F(mem=MEM))
        self.assertEqual((r.owner, r.escalate_after_min), ("wb-watch", 15))
        self.assertIn("node", r.detail)
        self.assertIn("6000", r.detail)

    def test_permission_blocked(self):
        self.assertEqual(code(menu=True), "permission_blocked")
        self.assertEqual(code(denied_recent=True), "permission_blocked")
        r = classify(F(menu=True))
        self.assertEqual((r.owner, r.escalate_after_min), ("human", 0))

    def test_usage_limit(self):
        self.assertEqual(code(usage_paused=True), "usage_limit")
        self.assertEqual(code(limit_message=True), "usage_limit")
        self.assertIsNone(classify(F(usage_paused=True)).escalate_after_min)

    def test_hung_subagent(self):
        self.assertEqual(code(subagent_quiet_min=20), "hung_subagent")
        self.assertEqual(code(subagent_quiet_min=19), "unknown")

    def test_cpu_hog_needs_idle_90_pct_30_min(self):
        self.assertEqual(code(cpu=CPU), "cpu_hog")
        self.assertEqual(code(cpu=dict(CPU, minutes=29)), "unknown")
        self.assertEqual(code(cpu=dict(CPU, pct=89)), "unknown")
        self.assertEqual(code(status="busy", cpu=CPU), "working")
        r = classify(F(cpu=CPU))
        self.assertEqual((r.owner, r.escalate_after_min), ("wb-watch", 30))

    def test_context_full(self):
        self.assertEqual(code(context_full=True), "context_full")

    def test_ci_failed(self):
        self.assertEqual(code(pr={"number": 1, "checks": "fail"}), "ci_failed")

    def test_waiting_human(self):
        self.assertEqual(code(needs_human=True), "waiting_human")
        self.assertEqual(classify(F(needs_human=True)).owner, "human")

    def test_waiting_dependency(self):
        self.assertEqual(code(task={"id": "t", "deps_open": True}), "waiting_dependency")
        self.assertEqual(code(task={"id": "t", "deps_open": False}), "unknown")

    def test_waiting_ci(self):
        self.assertEqual(code(pr={"number": 1, "checks": "pending"}), "waiting_ci")

    def test_waiting_review(self):
        self.assertEqual(code(pr={"number": 1, "checks": "pass", "reviewed_at_head": False}), "waiting_review")
        self.assertEqual(code(pr={"number": 1, "checks": "pass", "reviewed_at_head": True}), "unknown")

    def test_capped(self):
        self.assertEqual(code(cap_reached=True), "capped")

    def test_no_work_only_when_known(self):
        self.assertEqual(code(work_known=True), "no_work")
        self.assertEqual(code(work_known=True, pr={"number": 1}), "unknown")
        self.assertEqual(code(), "unknown")

    def test_unknown(self):
        r = classify(F())
        self.assertEqual((r.code, r.owner, r.escalate_after_min), ("unknown", "wb-watch", 30))

    def test_detail_is_short(self):
        for kw in ({"orphans": ORPH}, {"mem": MEM}, {"cpu": CPU}, {"menu": True}, {}):
            self.assertLessEqual(len(classify(F(**kw)).detail), 80)


class Precedence(unittest.TestCase):
    def test_undelivered_beats_everything(self):
        self.assertEqual(code(real_input=True, orphans=ORPH, mem=MEM, menu=True, cap_reached=True), "undelivered")

    def test_orphan_then_mem_come_right_after_undelivered(self):
        self.assertEqual(code(orphans=ORPH, mem=MEM, menu=True, usage_paused=True), "orphan_process")
        self.assertEqual(code(mem=MEM, menu=True, usage_paused=True, subagent_quiet_min=50), "mem_hog")
        self.assertEqual(code(menu=True, usage_paused=True), "permission_blocked")

    def test_full_order(self):
        seq = {"orphans": ORPH, "mem": MEM, "menu": True, "usage_paused": True, "subagent_quiet_min": 30, "cpu": CPU,
               "context_full": True, "pr": {"number": 1, "checks": "fail"}, "needs_human": True,
               "task": {"id": "t", "deps_open": True}, "cap_reached": True, "work_known": True}
        got = []
        kw = dict(seq)
        for _ in CODES[1:-1]:
            got.append(code(**kw))
            for k in list(kw):
                if reasons.DETECT_KEY.get(got[-1]) == k:
                    del kw[k]
        self.assertEqual(got[:9], ["orphan_process", "mem_hog", "permission_blocked", "usage_limit", "hung_subagent",
                                   "cpu_hog", "context_full", "ci_failed", "waiting_human"])


class Tracking(unittest.TestCase):
    def setUp(self):
        self.st = {}

    def r(self, c="unknown"):
        return reasons.Reason(c, "", "", "wb-watch", 30)

    def test_since_resets_on_code_change(self):
        a = reasons.track(self.st, "l", self.r("unknown"), T0)
        self.assertEqual(a["since"], T0)
        a = reasons.track(self.st, "l", self.r("unknown"), T0 + 180)
        self.assertEqual(a["since"], T0)
        a = reasons.track(self.st, "l", self.r("no_work"), T0 + 360)
        self.assertEqual((a["code"], a["since"]), ("no_work", T0 + 360))

    def test_minutes_accumulate_for_idle_codes_only(self):
        for i in range(4):
            reasons.track(self.st, "l", self.r("unknown"), T0 + 180 * i)
        for i in range(4, 6):
            reasons.track(self.st, "l", self.r("working"), T0 + 180 * i)
        day = list(self.st["minutes"])[0]
        # the interval ending in the first working run still belongs to the idle code it started in
        self.assertEqual(reasons.minutes_view(self.st)[day], {"unknown": 12})

    def test_a_long_gap_counts_at_most_ten_minutes(self):
        reasons.track(self.st, "l", self.r(), T0)
        reasons.track(self.st, "l", self.r(), T0 + 5 * 3600)
        self.assertEqual(list(reasons.minutes_view(self.st).values())[0], {"unknown": 10})

    def test_escalation_fires_once(self):
        rs = self.r()
        reasons.track(self.st, "l", rs, T0)
        self.assertFalse(reasons.due(self.st, "l", rs, T0 + 29 * 60))
        self.assertTrue(reasons.due(self.st, "l", rs, T0 + 30 * 60))
        self.assertFalse(reasons.due(self.st, "l", rs, T0 + 40 * 60))
        reasons.track(self.st, "l", self.r("no_work"), T0 + 41 * 60)       # new episode
        reasons.track(self.st, "l", self.r("unknown"), T0 + 42 * 60)
        self.assertTrue(reasons.due(self.st, "l", rs, T0 + 80 * 60))

    def test_no_escalation_without_a_time(self):
        rs = reasons.Reason("capped", "", "", "none", None)
        reasons.track(self.st, "l", rs, T0)
        self.assertFalse(reasons.due(self.st, "l", rs, T0 + 99999))

    def test_zero_means_at_once(self):
        rs = reasons.Reason("permission_blocked", "", "", "human", 0)
        reasons.track(self.st, "l", rs, T0)
        self.assertTrue(reasons.due(self.st, "l", rs, T0))

    def test_sanitize(self):
        self.assertEqual(reasons.sanitize("junk"), {"lanes": {}, "minutes": {}})
        self.assertEqual(reasons.sanitize({"lanes": {"a": {"code": 5}}, "minutes": {"d": {"x": "y"}}}), {"lanes": {}, "minutes": {"d": {}}})


if __name__ == "__main__":
    unittest.main()
