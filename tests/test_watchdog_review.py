"""fleet-watchdog review fixes: unrecognised dialogs, crash safety, write order, stranded pointer,
lane map health, timer unit, tmux timeouts. Everything injected; no real ~/coord, tmux or claude."""
import json
import os
import subprocess
import sys
import unittest

from tests.test_watchdog import Base, MENU, MIN, REPO, T0, agent, pane  # noqa: F401

from fleetlib import watchdog  # noqa: E402

SELECT = ("❯ please run the tests\n\n  Select a model\n  Use arrows to move, Enter to confirm\n")


def state(rig):
    return rig.read("watchdog", "state.json")


def health(rig):
    return rig.read("watchdog", "health.json")


class PaneRecognition(Base):
    def test_unrecognised_dialog_below_a_prompt_line(self):
        p = watchdog.parse_pane(SELECT)
        self.assertFalse(p.real_input)

    def test_prompt_line_far_up_is_not_the_input(self):
        raw = pane("old text") + "\n".join("  output line %d" % i for i in range(12)) + "\n"
        self.assertFalse(watchdog.parse_pane(raw).real_input)

    def test_prompt_without_box_rule_below_is_not_input(self):
        raw = "  out\n" + "─" * 40 + "\n❯ typed\n  ⏵⏵ auto mode on\n"
        self.assertFalse(watchdog.parse_pane(raw).real_input)

    def test_normal_box_with_subagent_rows_is_input(self):
        raw = pane("typed", subs=["◯ general-purpose  Work item  2m 1s · ↓ 1k tokens", "  9% until auto-compact"])
        self.assertTrue(watchdog.parse_pane(raw).real_input)

    def test_nothing_pressed_for_unrecognised_dialog(self):
        self.rig.status = {"lane-a": "idle"}
        self.rig.panes = {"lane-a": SELECT}
        self.rig.run(0)
        self.rig.run(10)
        self.assertEqual(self.rig.keys, [])

    def test_recapture_before_enter_rechecks_menu_and_text(self):
        for second in (MENU, pane("different"), pane("go on", footer="esc to interrupt")):
            self.setUp()
            self.rig.status = {"lane-a": "idle"}
            self.rig.panes = {"lane-a": pane("go on")}
            self.rig.run(0)
            self.rig.panes["lane-a"] = [pane("go on"), second]
            self.rig.run(3)
            self.assertEqual(self.rig.keys, [], second)


class CrashSafety(Base):
    def run_main(self, deps):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        os.environ["COORD_DIR"] = self.coord
        self.addCleanup(os.environ.pop, "COORD_DIR", None)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return watchdog.main([], deps=deps)

    def test_agents_raising_writes_degraded_health(self):
        self.rig.status = {"lane-a": "idle"}
        d = self.rig.deps()

        def boom():
            raise ValueError("bad json")
        d.agents = boom
        self.run_main(d)
        self.assertIn("error", health(self.rig))

    def test_any_exception_in_main_still_writes_health(self):
        d = self.rig.deps()

        def boom():
            raise KeyError("x")
        d.windows = boom
        self.assertNotEqual(self.run_main(d), 0)
        self.assertIn("error", health(self.rig))

    def test_degraded_health_not_written_in_dry_run(self):
        import io
        from contextlib import redirect_stderr
        os.environ["COORD_DIR"] = self.coord
        self.addCleanup(os.environ.pop, "COORD_DIR", None)
        d = self.rig.deps()
        d.windows = lambda: 1 / 0
        with redirect_stderr(io.StringIO()):
            watchdog.main(["--dry-run"], deps=d)
        self.assertFalse(os.path.exists(os.path.join(self.coord, "watchdog")))

    def test_wrong_shaped_state_files(self):
        shapes = ['[]', '"x"', '{"lanes": []}', '{"lanes": {"lane-a": "s"}}',
                  '{"lanes": {"lane-a": {"idle_since": "x", "input": [], "alerts": 3}}}',
                  '{"cap": {"cap": 8}}', '{"cap": {"cap": "a", "since": null}}', '{"idle_with_work_min": []}',
                  '{"pending_files": "x", "last_nudge": "y"}']
        for body in shapes:
            self.setUp()
            os.makedirs(os.path.join(self.coord, "watchdog"))
            with open(os.path.join(self.coord, "watchdog", "state.json"), "w") as f:
                f.write(body)
            self.rig.status = {"lane-a": "idle"}
            self.rig.run(0)
            self.rig.run(20)
            self.assertNotIn("error", health(self.rig), body)

    def test_one_lane_failing_does_not_stop_the_others(self):
        self.rig.status = {"lane-a": "idle", "lane-b": "idle"}
        self.rig.panes = {"lane-b": pane(footer="3% until auto-compact")}
        d = self.rig.deps()
        real = d.capture
        d.capture = lambda w: (_ for _ in ()).throw(OSError("x")) if w == "lane-a" else real(w)
        watchdog.run(self.coord, d)
        self.assertIn("lane lane-b: context nearly full; ask for a handover then /clear", watchdog.last_alerts(self.coord))
        self.assertEqual(health(self.rig)["lane_errors"], 1)


class WriteOrder(Base):
    def test_state_is_saved_before_delivery(self):
        self.rig.status = {"lane-a": "idle"}
        self.rig.panes = {"lane-a": pane(footer="3% until auto-compact")}
        seen = []
        d = self.rig.deps()

        def nudge(m):
            seen.append([os.path.exists(os.path.join(self.coord, "watchdog", n))
                         for n in ("state.json", "cap.json", "health.json")])
            return True
        d.nudge = nudge
        watchdog.run(self.coord, d)
        self.assertEqual(seen, [[True, True, True]])

    def test_delivery_blowing_up_after_enter_keeps_entered(self):
        self.rig.status = {"lane-a": "idle"}
        self.rig.panes = {"lane-a": pane("stuck")}
        self.rig.run(0)
        self.rig.panes["lane-a"] = pane("stuck")
        d = self.rig.deps()
        d.nudge = lambda m: (_ for _ in ()).throw(TimeoutError("slow"))
        self.rig.now += 3 * MIN
        watchdog.run(self.coord, d)
        self.assertTrue(state(self.rig)["lanes"]["lane-a"]["input"]["entered"])
        self.assertEqual(self.rig.keys, ["lane-a"])

    def test_nudge_timeout_fits_the_unit_timeout(self):
        self.assertLessEqual(watchdog.NUDGE_TIMEOUT, 90)


class StrandedPointer(Base):
    def ctx(self, *lanes):
        for l in lanes:
            self.rig.status[l] = "idle"
            self.rig.panes[l] = pane(footer="3% until auto-compact")

    def test_pointer_flushed_without_new_alerts(self):
        self.ctx("lane-a")
        self.rig.run(0)
        self.ctx("lane-b")
        self.rig.run(3)                       # new alert, but rate limited
        self.assertEqual(len(self.rig.nudges), 1)
        self.rig.run(3)
        self.assertEqual(len(self.rig.nudges), 1)
        self.rig.run(6)                       # 12 min after the first, nothing new
        self.assertEqual(len(self.rig.nudges), 2)
        self.rig.run(3)
        self.rig.run(10)
        self.assertEqual(len(self.rig.nudges), 2)   # nothing pending any more

    def test_delivery_alert_needs_two_failed_attempts_and_clears_on_success(self):
        self.ctx("lane-a")
        outcomes = iter([False, True])
        d = self.rig.deps()
        d.nudge = lambda m: next(outcomes)
        watchdog.run(self.coord, d)
        self.assertNotIn("ALERT-delivery.md", self.rig.inbox())
        self.assertEqual(state(self.rig)["delivery_failures"], 0)
        self.setUp()
        self.ctx("lane-a")
        self.rig.nudge_ok = False
        self.rig.run(0)
        self.assertIn("ALERT-delivery.md", self.rig.inbox())
        self.rig.nudge_ok = True
        self.rig.run(11)
        self.assertNotIn("ALERT-delivery.md", self.rig.inbox())

    def test_failures_count_across_runs(self):
        self.ctx("lane-a")
        d = self.rig.deps()
        calls = []
        d.nudge = lambda m: (calls.append(1), False)[1]
        d.nudge  # one attempt per flush is enough to count; two failed attempts in total raise the alert
        watchdog.run(self.coord, d)
        self.assertIn("ALERT-delivery.md", self.rig.inbox())
        self.assertGreaterEqual(state(self.rig)["delivery_failures"], 2)


class LaneMap(Base):
    def test_health_has_seen_and_unmapped(self):
        self.rig.status = {"lane-a": "idle"}
        d = self.rig.deps()
        d.windows = lambda: ["lane-a", "ghost", "bash"]
        watchdog.run(self.coord, d)
        h = health(self.rig)
        self.assertEqual(h["lanes_seen"], 1)
        self.assertEqual(h["unmapped_windows"], ["bash", "ghost"])

    def test_zero_mapped_lanes_alerts(self):
        d = self.rig.deps()
        d.windows = lambda: ["bash"]
        d.agents = lambda: [agent("lane-a", "idle")]
        watchdog.run(self.coord, d)
        self.assertTrue(any("no lane" in a for a in watchdog.last_alerts(self.coord)))

    def test_duplicate_cwd_basenames_warn(self):
        d = self.rig.deps()
        d.windows = lambda: ["lane-a"]
        d.agents = lambda: [agent("one", "idle", "/p/lane-a"), agent("two", "busy", "/q/lane-a")]
        watchdog.run(self.coord, d)
        self.assertTrue(any("duplicate" in a and "lane-a" in a for a in watchdog.last_alerts(self.coord)))

    def test_one_failed_agent_list_keeps_lane_state(self):
        self.rig.status = {"lane-a": "idle"}
        self.rig.run(0)
        d = self.rig.deps()
        d.agents = lambda: []
        self.rig.now += 3 * MIN
        watchdog.run(self.coord, d)
        self.assertIn("lane-a", state(self.rig)["lanes"])
        self.rig.now += 3 * MIN
        watchdog.run(self.coord, d)                  # second miss in a row: forgotten
        self.assertNotIn("lane-a", state(self.rig)["lanes"])
        self.assertTrue(any("agents" in a for a in watchdog.last_alerts(self.coord)))

    def test_agents_raising_once_keeps_lane_state(self):
        self.rig.status = {"lane-a": "idle"}
        self.rig.run(0)
        d = self.rig.deps()
        d.agents = lambda: (_ for _ in ()).throw(RuntimeError("down"))
        self.rig.now += 3 * MIN
        watchdog.run(self.coord, d)
        self.assertIn("lane-a", state(self.rig)["lanes"])

    def test_session_name_override_and_default(self):
        got = []

        def fake(*a, **k):
            got.append(a)
            return subprocess.CompletedProcess(a, 1, "", "")
        old = watchdog._tmux
        watchdog._tmux = fake
        self.addCleanup(setattr, watchdog, "_tmux", old)
        os.environ.pop("WATCHDOG_TMUX_SESSION", None)
        self.assertEqual(watchdog.real_deps().windows(), [])
        os.environ["WATCHDOG_TMUX_SESSION"] = "other"
        self.addCleanup(os.environ.pop, "WATCHDOG_TMUX_SESSION", None)
        watchdog.real_deps().windows()
        self.assertIn("=main", got[0])
        self.assertIn("=other", got[1])


class TmuxCalls(unittest.TestCase):
    def test_window_names_filtered(self):
        old = watchdog._tmux
        watchdog._tmux = lambda *a, **k: subprocess.CompletedProcess(a, 0, "ok\nbad:name\nwith space\nx.y\n=eq\n\nfine-1\n", "")
        self.addCleanup(setattr, watchdog, "_tmux", old)
        self.assertEqual(watchdog.real_deps().windows(), ["ok", "fine-1"])

    def test_tmux_has_a_timeout(self):
        seen = {}

        def fake_run(cmd, **kw):
            seen.update(kw)
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        old = watchdog.subprocess.run
        watchdog.subprocess.run = fake_run
        self.addCleanup(setattr, watchdog.subprocess, "run", old)
        r = watchdog._tmux("list-windows")
        self.assertIsNotNone(seen.get("timeout"))
        self.assertNotEqual(r.returncode, 0)


class Units(unittest.TestCase):
    def read(self, rel):
        with open(os.path.join(REPO, rel)) as f:
            return f.read()

    def test_timer_is_calendar_based(self):
        t = self.read("systemd/fleet-watchdog.timer")
        self.assertIn("OnCalendar=*:0/3", t)
        self.assertIn("OnBootSec=60s", t)
        for gone in ("OnUnitActiveSec", "OnActiveSec", "Persistent"):
            self.assertNotIn(gone + "=", t)

    def test_service_names_the_session(self):
        self.assertIn("Environment=WATCHDOG_TMUX_SESSION=main", self.read("systemd/fleet-watchdog.service"))

    def test_docs_note_the_deviation(self):
        d = self.read("docs/fleet-watchdog.md")
        self.assertIn("OnUnitActiveSec", d)
        self.assertIn("OnCalendar", d)


if __name__ == "__main__":
    unittest.main()
