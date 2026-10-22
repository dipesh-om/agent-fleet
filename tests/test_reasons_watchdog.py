"""Watchdog + reasons: lanes.json, idle minutes by reason, mem_hog, cpu_hog, orphan_process, the box guard."""
import json
import os
import sys
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "lib"))

from tests.test_reaper import H, MANAGER, NOW, P, SYSTEMD, UID, table  # noqa: E402
from tests.test_watchdog import MENU, Base, agent, pane  # noqa: E402
from tests.test_watchdog_safety import tree_text  # noqa: E402

from fleetlib import reaper, watchdog  # noqa: E402

MIB = 1024
SECRET = "ZZ-ARG-SECRET-QQ"
TYPED = "ZZ-TYPED-QQ"


class W(Base):
    LANES = ("lane-a", "lane-b", "lane-c", "lane-d")

    def setUp(self):
        super().setUp()
        self.rig.now = NOW
        self.rig.status = {"lane-a": "idle"}
        self.rig.mem = 64.0
        self.sig = []
        self.procs = table()
        self.swap = None
        self.listen = set()
        self.protected = os.path.join(self.tmp, "protected.txt")
        with open(self.protected, "w") as f:
            f.write("snapshot-builder\n")
        for l in self.LANES:
            self.rig.mtime[self.wt(l)] = NOW - 3600

    def wt(self, lane):
        return os.path.join(self.tmp, "worktrees", lane)

    def proc(self, pid, lane, rss_mib, comm="node", age_h=1, cpu=0, **kw):
        p = P(pid, ppid=50, comm=comm, cwd=self.wt(lane) + "/app", age_h=age_h, rss_kib=rss_mib * MIB,
              cmd=f"{comm} server.js --token={SECRET}", **kw)
        p.cpu_ticks = cpu
        self.procs[pid] = p
        return p

    def deps(self):
        d = self.rig.deps()
        d.agents = lambda: [agent(l, s, self.wt(l)) for l, s in self.rig.status.items()]
        d.procs = lambda: dict(self.procs)
        d.read_proc = lambda pid: self.procs.get(pid)
        d.listening = lambda pid: pid in self.listen
        d.kill = lambda pid, sg: self.sig.append((pid, sg))
        d.pr_merged = lambda lane, pr, cwd: None
        d.manager_pids = lambda: {MANAGER}
        d.uid = UID
        d.protected_path = self.protected
        d.guard = lambda pid: False
        d.handle = None
        d.swap_used_pct = lambda: self.swap
        return d

    def go(self, minutes=0, **kw):
        self.rig.now += minutes * 60
        return watchdog.run(self.coord, self.deps(), **kw)

    def lanes(self):
        with open(os.path.join(self.coord, "watchdog", "lanes.json")) as f:
            return {r["lane"]: r for r in json.load(f)}

    def health(self):
        return self.rig.read("watchdog", "health.json")


class LanesJson(W):
    def test_fields_and_no_text(self):
        self.rig.status = {"lane-a": "idle", "lane-b": "busy"}
        self.rig.panes = {"lane-a": pane(), "lane-b": pane()}
        self.proc(300, "lane-a", 100)
        self.go()
        rows = self.lanes()
        self.assertEqual(sorted(rows), ["lane-a", "lane-b"])
        a = rows["lane-a"]
        self.assertEqual(sorted(a), ["action", "code", "detail", "escalate_at", "lane", "owner", "since", "status"])
        self.assertEqual((a["status"], a["code"], a["owner"], a["since"], a["escalate_at"]), ("idle", "unknown", "wb-watch", NOW, NOW + 30 * 60))
        self.assertEqual(rows["lane-b"]["code"], "working")

    def test_no_pane_text_or_command_line_anywhere(self):
        self.rig.status = {"lane-a": "idle"}
        self.rig.panes = {"lane-a": pane(TYPED)}
        self.proc(300, "lane-a", 9000)
        self.go()
        self.go(3)
        for path, text in tree_text(self.coord).items():
            self.assertNotIn(TYPED, text, path)
            self.assertNotIn(SECRET, text, path)
            self.assertNotIn("server.js", text, path)

    def test_dry_run_writes_nothing(self):
        self.go(dry_run=True)
        self.assertEqual(os.listdir(self.coord), [])

    def test_since_is_kept_between_runs_and_resets_on_a_new_code(self):
        self.rig.panes = {"lane-a": pane()}
        self.go()
        self.go(3)
        self.assertEqual(self.lanes()["lane-a"]["since"], NOW)
        self.rig.panes = {"lane-a": MENU}
        self.go(3)
        r = self.lanes()["lane-a"]
        self.assertEqual((r["code"], r["since"]), ("permission_blocked", NOW + 360))

    def test_health_idle_minutes_by_reason(self):
        self.rig.panes = {"lane-a": pane()}
        for m in (0, 3, 3, 3):
            self.go(m)
        h = self.health()["idle_minutes_by_reason"]
        self.assertEqual(list(h.values()), [{"unknown": 9}])

    def test_manual_lane_detectors_from_the_pane(self):
        cases = {"permission_blocked": MENU, "context_full": pane(footer="3% until auto-compact"),
                 "usage_limit": pane(above="5-hour limit reached - resets 3pm"), "undelivered": pane("stuck")}
        for want, screen in cases.items():
            with self.subTest(want):
                self.rig.panes = {"lane-a": screen}
                self.go()
                self.assertEqual(self.lanes()["lane-a"]["code"], want)

    def test_capped_when_busy_lanes_reach_the_cap(self):
        self.rig.status = {"lane-a": "idle", "lane-b": "busy"}
        self.rig.mem = 35.0              # cap 2 is the natural cap after warm-up; cap 1 at start
        self.go()
        self.assertEqual(self.lanes()["lane-a"]["code"], "capped")

    def test_escalation_alert_fires_once(self):
        self.rig.panes = {"lane-a": pane()}
        self.go()
        self.go(29)
        self.assertFalse(any("unknown" in a for a in watchdog.last_alerts(self.coord)))
        self.go(2)
        self.assertTrue(any("lane lane-a: unknown for 31 min (owner wb-watch)" in a for a in watchdog.last_alerts(self.coord)), watchdog.last_alerts(self.coord))
        self.go(3)
        self.assertFalse(any("unknown for" in a for a in watchdog.last_alerts(self.coord)))

    def test_permission_blocked_escalates_at_once_and_nothing_is_typed(self):
        self.rig.panes = {"lane-a": MENU}
        self.go()
        self.assertTrue(any("permission_blocked" in a for a in watchdog.last_alerts(self.coord)))
        self.assertEqual(self.rig.keys, [])
        self.assertEqual(self.rig.nudges, [])


class Precedence(W):
    def test_undelivered_then_orphan_then_permission(self):
        self.proc(300, "lane-a", 100, age_h=7, ppid=SYSTEMD)
        self.procs[300].ppid = SYSTEMD
        self.rig.panes = {"lane-a": MENU}
        self.go()
        self.assertEqual(self.lanes()["lane-a"]["code"], "orphan_process")
        self.rig.panes = {"lane-a": pane("stuck")}
        self.go(3)
        self.assertEqual(self.lanes()["lane-a"]["code"], "undelivered")


class OrphanReason(W):
    def orphan(self, mib):
        self.proc(300, "lane-a", mib, age_h=7)
        self.procs[300].ppid = SYSTEMD

    def test_reaper_is_the_action_and_big_orphans_escalate_at_once(self):
        self.orphan(5000)
        self.go()
        r = self.lanes()["lane-a"]
        self.assertEqual((r["code"], r["escalate_at"]), ("orphan_process", NOW))
        self.assertIn("reaper", r["action"])
        self.assertEqual(self.sig, [])

    def test_small_orphan_does_not_escalate(self):
        self.orphan(500)
        self.go()
        self.assertIsNone(self.lanes()["lane-a"]["escalate_at"])

    def test_with_reap_the_reaper_stops_it(self):
        self.orphan(500)
        self.go(reap=True)
        self.assertEqual([p for p, _s in self.sig], [300])


class MemHog(W):
    def test_tree_over_8_gib_alerts_with_top_process_only(self):
        self.proc(300, "lane-a", 6000, comm="node", age_h=3)
        self.proc(301, "lane-a", 3000, comm="bash")
        rep = self.go()
        line = [a for a in rep["alerts"] if "mem_hog" in a]
        self.assertEqual(line, ["lane lane-a: mem_hog tree 9000 MiB, top node 6000 MiB age 3h"])
        self.assertEqual(self.lanes()["lane-a"]["code"], "mem_hog")
        self.assertNotIn(SECRET, "\n".join(rep["alerts"]))

    def test_idle_dev_server_asks_the_lane_to_stop_its_stack_in_text_only(self):
        self.proc(300, "lane-a", 9000, comm="node", age_h=3)
        self.listen.add(300)
        rep = self.go()
        self.assertIn("ask the lane to stop its stack", [a for a in rep["alerts"] if "mem_hog" in a][0])
        self.assertEqual((self.rig.keys, self.rig.nudges, self.sig), ([], [], []))

    def test_busy_lane_gets_no_stop_request(self):
        self.rig.status = {"lane-a": "busy"}
        self.proc(300, "lane-a", 9000)
        self.listen.add(300)
        rep = self.go()
        self.assertNotIn("stop its stack", [a for a in rep["alerts"] if "mem_hog" in a][0])

    def test_growth_needs_three_samples(self):
        sizes = [3000, 3300, 3600]
        out = []
        for i, mib in enumerate(sizes):
            self.proc(300, "lane-a", mib)
            out.append([a for a in self.go(0 if i == 0 else 3)["alerts"] if "mem_hog" in a])
        self.assertEqual(out[0], [])
        self.assertEqual(out[1], [])
        self.assertEqual(len(out[2]), 1)           # 600 MiB in 6 minutes is 6 GiB per hour

    def test_slow_or_shrinking_growth_is_not_a_hog(self):
        for i, mib in enumerate([3000, 3001, 3002]):
            self.proc(300, "lane-a", mib)
            rep = self.go(0 if i == 0 else 3)
        self.assertEqual([a for a in rep["alerts"] if "mem_hog" in a], [])
        for i, mib in enumerate([4000, 3000, 3500]):
            self.proc(300, "lane-a", mib)
            rep = self.go(3)
        self.assertEqual([a for a in rep["alerts"] if "mem_hog" in a], [])

    def test_samples_hold_numbers_only(self):
        self.proc(300, "lane-a", 3000)
        self.go()
        with open(os.path.join(self.coord, "watchdog", "state.json")) as f:
            text = f.read()
        self.assertIn("mem_samples", text)
        self.assertNotIn("node", text)
        self.assertNotIn(SECRET, text)

    def test_agent_process_tree_counts_even_when_cwd_is_elsewhere(self):
        d = self.deps()
        d.agents = lambda: [dict(agent("lane-a", "idle", self.wt("lane-a")), pid=60)]
        self.procs[60] = P(60, ppid=1, comm="claude", cwd=self.wt("lane-a"), age_h=1, rss_kib=1 * MIB)
        self.procs[61] = P(61, ppid=60, comm="node", cwd="/elsewhere", age_h=1, rss_kib=9000 * MIB)
        rep = watchdog.run(self.coord, d)
        self.assertTrue(any("mem_hog tree 9001 MiB" in a for a in rep["alerts"]), rep["alerts"])


class CpuHog(W):
    def step(self, minutes, pct, status="idle"):
        self.rig.status = {"lane-a": status}
        base = self.procs[300].cpu_ticks if 300 in self.procs else 0
        self.proc(300, "lane-a", 200, comm="node", age_h=1, cpu=base + int(pct / 100 * watchdog.CLK_TCK * minutes * 60))
        return self.go(minutes)

    def test_hot_for_30_minutes_while_idle_alerts(self):
        self.step(0, 0)
        out = [self.step(5, 95) for _ in range(7)]
        hit = [a for r in out for a in r["alerts"] if "cpu_hog" in a]
        self.assertEqual(len(hit), 1)
        self.assertRegex(hit[0], r"^lane lane-a: cpu_hog node pid 300 at \d+% for \d+ min while idle; ask the lane what it runs$")
        self.assertEqual(self.lanes()["lane-a"]["code"], "cpu_hog")
        self.assertEqual(self.sig, [])

    def test_a_dip_resets_the_clock(self):
        self.step(0, 0)
        for _ in range(4):
            self.step(5, 95)
        self.step(5, 10)
        out = [self.step(5, 95) for _ in range(4)]
        self.assertEqual([a for r in out for a in r["alerts"] if "cpu_hog" in a], [])

    def test_busy_lane_never_cpu_hog(self):
        self.step(0, 0, "busy")
        out = [self.step(5, 99, "busy") for _ in range(8)]
        self.assertEqual([a for r in out for a in r["alerts"] if "cpu_hog" in a], [])

    def test_recent_transcript_growth_means_a_tool_is_running(self):
        self.step(0, 0)
        for _ in range(7):
            self.rig.mtime[self.wt("lane-a")] = self.rig.now
            r = self.step(5, 95)
        self.assertEqual([a for a in r["alerts"] if "cpu_hog" in a], [])


class BoxGuard(W):
    def warm(self):
        self.rig.panes = {"lane-a": pane()}
        for m in (0, 3, 3):
            self.go(m)
        self.assertEqual(self.rig.read("watchdog", "cap.json")["cap"], 3)

    def cap(self):
        return self.rig.read("watchdog", "cap.json")["cap"]

    def test_low_memory_alerts_at_once_with_top_three_lanes_and_lowers_the_cap(self):
        self.warm()
        self.rig.status = {l: "busy" for l in self.LANES}
        for i, (l, mib) in enumerate(zip(self.LANES, (900, 4000, 2500, 3000))):
            self.proc(300 + i, l, mib)
        self.rig.mem = 12.0
        rep = self.go(3)
        line = [a for a in rep["alerts"] if a.startswith("watchdog: box")][0]
        self.assertIn("lane-b 4000 MiB, lane-d 3000 MiB, lane-c 2500 MiB", line)
        self.assertNotIn("lane-a", line)
        self.assertNotIn(SECRET, line)
        self.assertEqual(self.cap(), 1)

    def test_high_swap_lowers_cap_by_one_step_and_recovers_with_hysteresis(self):
        self.warm()
        self.swap = 85
        rep = self.go(3)
        self.assertTrue(any(a.startswith("watchdog: box") for a in rep["alerts"]))
        self.assertEqual(self.cap(), 2)
        self.swap, self.rig.mem = 75, 64.0
        self.go(3)
        self.assertEqual(self.cap(), 2)            # not below 70 yet
        self.swap = 60
        self.go(3)
        self.assertEqual(self.cap(), 3)

    def test_memory_recovery_needs_18_gib(self):
        self.warm()
        self.rig.mem = 14.0
        self.go(3)
        self.assertTrue(self.rig.read("watchdog", "state.json")["guard"]["active"])
        self.rig.mem = 17.0
        self.go(3)
        self.assertTrue(self.rig.read("watchdog", "state.json")["guard"]["active"])
        self.rig.mem = 18.0
        self.go(3)
        self.assertFalse(self.rig.read("watchdog", "state.json")["guard"]["active"])

    def test_cap_never_below_one(self):
        self.rig.mem = 10.0
        self.go()
        self.go(3)
        self.assertEqual(self.cap(), 1)

    def test_unreadable_swap_does_not_trigger(self):
        self.warm()
        self.swap = None
        rep = self.go(3)
        self.assertFalse(any(a.startswith("watchdog: box") for a in rep["alerts"]))
        self.assertEqual(self.cap(), 3)

    def test_guard_alert_repeats_only_after_the_cooldown(self):
        self.warm()
        self.swap = 90
        self.go(3)
        rep = self.go(3)
        self.assertFalse(any(a.startswith("watchdog: box") for a in rep["alerts"]))


class Proc(unittest.TestCase):
    def test_reader_gets_cpu_ticks(self):
        from tests.test_reaper import ProcReader
        r = ProcReader("test_table_fields")
        r.setUp()
        self.addCleanup(r.tearDown)
        r.add(10, 1, "node", "/w", 5, 1, "node")
        path = os.path.join(r.root, "10", "stat")
        with open(path) as f:
            parts = f.read().split(") ", 1)
        rest = parts[1].split()
        rest[11], rest[12] = "300", "50"
        with open(path, "w") as f:
            f.write(parts[0] + ") " + " ".join(rest) + "\n")
        self.assertEqual(r.read()[10].cpu_ticks, 350)

    def test_swap_percent_from_meminfo(self):
        import tempfile
        d = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, d, True)
        p = os.path.join(d, "meminfo")
        with open(p, "w") as f:
            f.write("MemAvailable: 1 kB\nSwapTotal: 1000 kB\nSwapFree: 150 kB\n")
        self.assertEqual(watchdog.swap_used_pct(p), 85.0)
        with open(p, "w") as f:
            f.write("SwapTotal: 0 kB\nSwapFree: 0 kB\n")
        self.assertEqual(watchdog.swap_used_pct(p), 0.0)
        self.assertIsNone(watchdog.swap_used_pct(os.path.join(d, "missing")))


if __name__ == "__main__":
    unittest.main()
