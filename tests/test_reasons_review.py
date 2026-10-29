"""Review fixes for lane reasons: growth rules, hot clock, big orphan alert, per-lane errors, guard re-alert,
name sanitising, and no wiping of state or lanes.json when the agent list is unavailable."""
import json
import os
import re
import sys
import unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "lib"))

from tests import test_reasons_watchdog as T  # noqa: E402
from tests.test_reaper import P, SYSTEMD  # noqa: E402
from tests.test_watchdog import pane  # noqa: E402

from fleetlib import reaper, watchdog  # noqa: E402

MIB, SECRET = T.MIB, T.SECRET


def mem_alerts(rep):
    return [a for a in rep["alerts"] if "mem_hog" in a]


class Growth(T.W):
    def feed(self, sizes, gap):
        out = []
        for i, mib in enumerate(sizes):
            self.proc(300, "lane-a", mib)
            out.append(mem_alerts(self.go(0 if i == 0 else gap)))
        return out

    def test_three_samples_ten_minutes_apart_and_over_a_gib_alerts(self):
        out = self.feed([3000, 3600, 4200], 10)
        self.assertEqual((out[0], out[1]), ([], []))
        self.assertEqual(len(out[2]), 1)

    def test_short_span_is_not_enough(self):
        self.assertEqual(self.feed([3000, 3600, 4200], 3)[2], [])      # 6 minutes

    def test_under_a_gib_in_total_is_not_enough(self):
        self.assertEqual(self.feed([3000, 3300, 3600], 10)[2], [])     # 600 MiB over 20 minutes

    def test_series_is_dropped_when_the_newest_sample_is_old(self):
        self.feed([3000, 3600], 10)
        self.proc(300, "lane-a", 4200)
        self.assertEqual(mem_alerts(self.go(20)), [])
        with open(os.path.join(self.coord, "watchdog", "state.json")) as f:
            self.assertEqual(len(json.load(f)["mem_samples"]["lane-a"]), 1)

    def test_a_timestamp_in_the_future_resets_the_series(self):
        self.proc(300, "lane-a", 3000)
        self.go()
        path = os.path.join(self.coord, "watchdog", "state.json")
        with open(path) as f:
            st = json.load(f)
        st["mem_samples"]["lane-a"] = [[self.rig.now + 99999, 1000], [self.rig.now + 99999, 2000]]
        with open(path, "w") as f:
            json.dump(st, f)
        self.proc(300, "lane-a", 4200)
        self.go(10)
        with open(path) as f:
            self.assertEqual(len(json.load(f)["mem_samples"]["lane-a"]), 1)


class Hot(T.CpuHog):
    def test_busy_time_does_not_count_toward_the_hot_clock(self):
        self.step(0, 0, "busy")
        for _ in range(6):
            self.step(5, 95, "busy")
        out = [self.step(5, 95) for _ in range(4)]                       # 20 minutes idle
        self.assertEqual([a for r in out for a in r["alerts"] if "cpu_hog" in a], [])

    def test_tool_call_time_does_not_count(self):
        self.step(0, 0)
        for _ in range(6):
            self.rig.mtime[self.wt("lane-a")] = self.rig.now
            self.step(5, 95)
        self.rig.mtime[self.wt("lane-a")] = self.rig.now - 3600
        out = [self.step(5, 95) for _ in range(4)]
        self.assertEqual([a for r in out for a in r["alerts"] if "cpu_hog" in a], [])


class AgentsDown(T.W):
    def down(self):
        d = self.deps()

        def boom():
            raise RuntimeError("down")
        d.agents = boom
        return watchdog.run(self.coord, d)

    def test_samples_survive_and_lanes_json_is_kept(self):
        self.rig.panes = {"lane-a": pane()}
        self.proc(300, "lane-a", 3000)
        self.go()
        self.go(3)
        lanes = os.path.join(self.coord, "watchdog", "lanes.json")
        with open(lanes) as f:
            before = f.read()
        with open(os.path.join(self.coord, "watchdog", "state.json")) as f:
            st = json.load(f)
        self.rig.now += 180
        self.down()
        with open(lanes) as f:
            self.assertEqual(f.read(), before)
        with open(os.path.join(self.coord, "watchdog", "state.json")) as f:
            after = json.load(f)
        self.assertEqual(after["mem_samples"], st["mem_samples"])
        self.assertEqual(after["cpu_samples"], st["cpu_samples"])
        self.assertEqual(after["reasons"]["lanes"].keys(), st["reasons"]["lanes"].keys())


class BigOrphan(T.W):
    def test_explicit_alert_even_after_a_small_orphan_alert(self):
        self.proc(300, "lane-a", 500, age_h=7, ppid=SYSTEMD)
        self.go()
        self.proc(301, "lane-a", 5000, age_h=7, ppid=SYSTEMD)
        rep = self.go(3)
        big = [a for a in rep["alerts"] if "largest orphan >= 4 GiB" in a]
        self.assertEqual(len(big), 1, rep["alerts"])
        self.assertIn("pid 301", big[0])
        self.assertNotIn(T.SECRET, big[0])
        again = [a for a in self.go(3)["alerts"] if "largest orphan >= 4 GiB" in a]
        self.assertEqual(again, [])

    def test_second_big_orphan_gets_its_own_alert(self):
        self.proc(301, "lane-a", 5000, age_h=7, ppid=SYSTEMD)
        self.go()
        self.proc(302, "lane-a", 6000, age_h=7, ppid=SYSTEMD)
        big = [a for a in self.go(3)["alerts"] if "largest orphan >= 4 GiB" in a]
        self.assertEqual(len(big), 1)
        self.assertIn("pid 302", big[0])


class LaneErrors(T.W):
    def test_a_broken_lane_does_not_stop_the_others(self):
        class Bad(reaper.Proc):
            @property
            def cpu_ticks(self):
                raise RuntimeError("bad")

            @cpu_ticks.setter
            def cpu_ticks(self, v):
                pass
        self.rig.status = {"lane-a": "idle", "lane-b": "idle"}
        self.rig.panes = {"lane-a": pane(), "lane-b": pane()}
        p = self.proc(300, "lane-a", 100)
        bad = Bad.__new__(Bad)
        bad.__dict__.update(p.__dict__)
        self.procs[300] = bad
        self.proc(310, "lane-b", 9000)
        rep = self.go()
        self.assertTrue(any("lane lane-b: mem_hog" in a for a in rep["alerts"]), rep["alerts"])
        self.assertGreaterEqual(self.health()["lane_errors"], 1)

    def test_reason_stage_error_in_one_lane_keeps_the_rest(self):
        self.rig.status = {"lane-a": "idle", "lane-b": "idle"}
        self.rig.panes = {"lane-a": pane(), "lane-b": pane()}
        real = watchdog.reasons.classify

        def classify(f):
            if f.lane == "lane-a":
                raise RuntimeError("x")
            return real(f)
        with mock.patch.object(watchdog.reasons, "classify", classify):
            self.go()
        with open(os.path.join(self.coord, "watchdog", "lanes.json")) as f:
            self.assertEqual([r["lane"] for r in json.load(f)], ["lane-b"])
        self.assertGreaterEqual(self.health()["lane_errors"], 1)

    def test_box_guard_error_leaves_the_cap_alone(self):
        self.rig.panes = {"lane-a": pane()}
        with mock.patch.object(watchdog._Run, "box_guard", side_effect=RuntimeError("x")):
            for m in (0, 3, 3):
                self.go(m)
        self.assertEqual(self.rig.read("watchdog", "cap.json")["cap"], 3)


class Names(T.W):
    def test_process_names_are_sanitised(self):
        self.rig.panes = {"lane-a": pane()}
        self.proc(300, "lane-a", 9000, comm="a b;$(x)\x1b[31mlongername12345")
        rep = self.go()
        line = mem_alerts(rep)[0]
        name = re.search(r"top (\S+) 9000 MiB", line).group(1)
        self.assertRegex(name, r"^[A-Za-z0-9._+-]{1,15}$")
        with open(os.path.join(self.coord, "watchdog", "lanes.json")) as f:
            text = f.read()
        self.assertNotIn("\\u001b", text)
        self.assertNotIn(";$(", text)

    def test_cpu_name_is_sanitised(self):
        c = T.CpuHog("test_hot_half_hour_idle_alerts")
        c.setUp()
        self.addCleanup(c.tearDown)
        c.step(0, 0)
        base = c.procs[300].cpu_ticks
        out = []
        for _ in range(7):
            base += int(0.95 * watchdog.CLK_TCK * 300)
            c.proc(300, "lane-a", 200, comm="n o;de", cpu=base)
            out.append(c.go(5))
        hit = [a for r in out for a in r["alerts"] if "cpu_hog" in a]
        self.assertEqual(len(hit), 1)
        self.assertRegex(hit[0], r"^lane lane-a: cpu_hog [A-Za-z0-9._+-]+ pid 300 ")


class GuardRealert(T.BoxGuard):
    def test_sustained_pressure_alerts_again_every_hour(self):
        self.warm()
        self.swap = 90
        first = self.go(3)
        self.assertTrue(any(a.startswith("watchdog: box") for a in first["alerts"]))
        quiet = self.go(31)
        self.assertFalse(any(a.startswith("watchdog: box") for a in quiet["alerts"]))
        later = self.go(31)
        self.assertTrue(any(a.startswith("watchdog: box") for a in later["alerts"]))
        self.assertEqual(self.cap(), 2)


if __name__ == "__main__":
    unittest.main()
