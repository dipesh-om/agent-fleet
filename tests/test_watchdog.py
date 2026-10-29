"""fleet-watchdog: the pure run() logic with every outside effect injected.

Nothing here touches the real ~/coord, tmux or claude: a temp COORD dir, fake panes, a fake clock.
Pane texts are modelled on a real `tmux capture-pane -p -e` of a Claude Code lane (prompt box between two
rules, a footer line, `◯ agent  description  1h 1m 19s · ↓ 70.8k tokens` subagent rows); the
`claude agents --json` rows use the real keys (pid, cwd, kind, startedAt, sessionId, name, status).
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "lib"))

from fleetlib import watchdog  # noqa: E402

MIN = 60
T0 = 1_800_000_000.0
RULE = "─" * 40
DIM = "\x1b[2m"
OFF = "\x1b[0m"


def pane(text="", dim=False, footer="⏵⏵ auto mode on · PR #12 · ← for agents", above="", subs=()):
    """A visible screen: output, rule, prompt line, rule, footer."""
    body = ""
    if text:
        body = (DIM + text + OFF) if dim else ("\x1b[39m" + text + OFF)
    lines = ["  some earlier output", above, RULE, "❯ " + body, RULE, "  " + footer]
    lines += ["", "  ● main"] + ["  " + s for s in subs]
    return "\n".join(lines) + "\n"


MENU = ("  Do you want to proceed?\n  ❯ 1. Yes\n    2. No\n\n" + RULE + "\n❯ 1. Yes\n" + RULE + "\n  Esc to cancel\n")


def agent(name, status, cwd=None):
    return {"pid": 1, "cwd": cwd or "/w/" + name, "kind": "interactive", "startedAt": 1,
            "sessionId": "sid-" + name, "name": name + "-ab", "status": status}


class Rig:
    """Injected world: statuses, panes, transcript mtimes, load, clock."""

    def __init__(self, coord):
        self.coord = coord
        self.now = T0
        self.status = {}        # lane -> busy/idle
        self.panes = {}         # window -> raw capture, or list of captures (consumed one per call, last repeats)
        self.mtime = {}         # cwd -> transcript mtime
        self.load = 3.0         # 5-minute load average (None: unreadable)
        self.mem = 64.0         # MemAvailable in GiB (None: unreadable)
        self.keys = []
        self.nudges = []
        self.nudge_ok = True
        self.sleeps = []
        self.captures = []

    def deps(self):
        def agents():
            return [agent(l, s, "/home/x/watch" if l == "wb-watch" else None) for l, s in self.status.items()]

        def capture(w):
            self.captures.append(w)
            p = self.panes.get(w, pane())
            if isinstance(p, list):
                return p.pop(0) if len(p) > 1 else p[0]
            return p
        return watchdog.Deps(
            agents=agents, windows=lambda: list(self.status), capture=capture,
            press_enter=lambda w: self.keys.append(w),
            nudge=lambda m: (self.nudges.append(m), self.nudge_ok)[1],
            load5=lambda: self.load, mem_gib=lambda: self.mem, transcript_mtime=lambda cwd: self.mtime.get(cwd),
            sleep=lambda s: (self.sleeps.append(s), setattr(self, "now", self.now + s))[0],
            clock=lambda: self.now)

    def run(self, minutes=0, dry=False):
        self.now += minutes * MIN
        return watchdog.run(self.coord, self.deps(), dry_run=dry)

    def read(self, *p):
        with open(os.path.join(self.coord, *p)) as f:
            return json.load(f) if p[-1].endswith(".json") else f.read()

    def inbox(self):
        d = os.path.join(self.coord, "inbox")
        return sorted(os.listdir(d)) if os.path.isdir(d) else []


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wd-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.coord = os.path.join(self.tmp, "coord")
        os.makedirs(self.coord)
        self.rig = Rig(self.coord)


class PaneParse(Base):
    def test_dim_placeholder_is_not_real_input(self):
        p = watchdog.parse_pane(pane("Try \"fix lint\"", dim=True))
        self.assertTrue(p.dim)
        self.assertFalse(p.real_input)

    def test_real_text_is_real_input(self):
        p = watchdog.parse_pane(pane("please continue"))
        self.assertEqual(p.text, "please continue")
        self.assertTrue(p.real_input)

    def test_empty_box_is_not_input(self):
        self.assertFalse(watchdog.parse_pane(pane()).real_input)

    def test_menu_panes_are_menus(self):
        self.assertTrue(watchdog.parse_pane(MENU).menu)
        self.assertTrue(watchdog.parse_pane(pane("x", above="Do you want to make this edit?")).menu)
        self.assertFalse(watchdog.parse_pane(pane("x")).menu)

    def test_pr_from_footer(self):
        self.assertEqual(watchdog.parse_pane(pane()).pr, "12")
        self.assertIsNone(watchdog.parse_pane(pane(footer="auto mode on")).pr)

    def test_subagent_rows(self):
        screen = pane(subs=[
            "◯ general-purpose  Running docs check on test-kit … 28m 28s · ↓ 84.3k tokens",
            "◯ general-purpose  Waiting on shard 8 results.    1h 1m 19s · ↓ 70.8k tokens",
            "◯ general-purpose  Implement the thing        2s · ↑ 19.9k tokens"])
        rows = watchdog.parse_pane(screen).subagents
        self.assertEqual([(d, m) for _a, d, m in rows],
                         [("Running docs check on test-kit …", 28), ("Waiting on shard 8 results.", 61),
                          ("Implement the thing", 0)])

    def test_subagent_description_capped_at_80(self):
        row = "◯ general-purpose  " + "x" * 120 + "  50m 1s · ↓ 1k tokens"
        (_a, d, m), = watchdog.parse_pane(pane(subs=[row])).subagents
        self.assertEqual((len(d), m), (80, 50))

    def test_context_signals(self):
        self.assertTrue(watchdog.parse_pane(pane(footer="9% until auto-compact")).context_full)
        self.assertTrue(watchdog.parse_pane(pane(footer="<10% until auto-compact")).context_full)
        self.assertFalse(watchdog.parse_pane(pane(footer="10% until auto-compact")).context_full)
        self.assertTrue(watchdog.parse_pane(pane(footer="new task? /clear to save 190.2k tokens")).context_full)
        self.assertFalse(watchdog.parse_pane(pane(footer="new task? /clear to save 147.4k tokens")).context_full)


class CapTable(Base):
    def test_target_table(self):
        for load, mem, cap in [(10, 64, 3), (10, 35, 2), (10, 29.9, 1), (10, 30, 2), (31, 64, 1), (30.1, 64, 1),
                               (30, 64, 2), (22, 64, 2), (21.9, 64, 3), (21.9, 40, 3), (21.9, 39.9, 2),
                               (25, 64, 2), (None, 64, 1), (10, None, 1), (None, None, 1)]:
            self.assertEqual(watchdog.cap_from(load, mem), cap, (load, mem))

    def test_only_caps_1_2_3(self):
        self.assertFalse(hasattr(watchdog, "CAP_LEVELS"))
        for load in (0, 15, 25, 35, 99):
            for mem in (1, 35, 99):
                self.assertIn(watchdog.cap_from(load, mem), (1, 2, 3))

    def test_missing_state_is_failsafe_one_then_two_readings_raise(self):
        st = watchdog.step_cap(None, 10, 64, T0)
        self.assertEqual(st["cap"], 1)
        st = watchdog.step_cap(st, 10, 64, T0 + 180)
        self.assertEqual(st["cap"], 1)
        st = watchdog.step_cap(st, 10, 64, T0 + 360)
        self.assertEqual(st["cap"], 3)

    def test_corrupt_state_is_failsafe(self):
        os.makedirs(os.path.join(self.coord, "watchdog"))
        for body in ("{not json", '{"cap": {"cap": 16, "load": 1, "since": 1}}', '{"cap": {"cap": "x"}}', '{"cap": []}'):
            with open(os.path.join(self.coord, "watchdog", "state.json"), "w") as f:
                f.write(body)
            self.rig.run(0)
            self.assertEqual(self.rig.read("watchdog", "cap.json")["cap"], 1, body)

    def test_hysteresis_sequence(self):
        # (load5, mem GiB, cap after): lower at once, raise after 2 readings that agree on a higher target
        seq = [(10, 64, 1), (10, 64, 1), (10, 64, 3), (31, 64, 1), (10, 64, 1), (25, 64, 2), (25, 64, 2),
               (10, 64, 2), (10, 64, 3), (25, 64, 2), (10, 20, 1), (10, 64, 1), (10, 35, 2), (None, 64, 1),
               (10, 64, 1), (10, 64, 3)]
        st = None
        for i, (load, mem, want) in enumerate(seq):
            st = watchdog.step_cap(st, load, mem, T0 + i * 180)
            self.assertEqual(st["cap"], want, (i, load, mem))

    def test_since_changes_only_with_cap(self):
        st = watchdog.step_cap(None, 10, 64, T0)
        st2 = watchdog.step_cap(st, 11, 64, T0 + 180)
        self.assertEqual(st2["since"], T0)
        st3 = watchdog.step_cap(st2, 10, 64, T0 + 360)
        self.assertEqual((st3["cap"], st3["since"]), (3, T0 + 360))
        self.assertEqual(watchdog.step_cap(st3, 10, 64, T0 + 540)["since"], T0 + 360)

    def test_cap_json_and_health(self):
        self.rig.load = 20
        self.rig.mem = 64
        self.rig.run()
        want = {"cap": 1, "load5": 20, "mem_available_gib": 64, "since": T0}
        self.assertEqual(self.rig.read("watchdog", "cap.json"), want)
        self.assertEqual(self.rig.read("watchdog", "health.json")["cap"], want)

    def test_unreadable_inputs_give_one(self):
        self.rig.load = None
        self.rig.run()
        self.assertEqual(self.rig.read("watchdog", "cap.json")["cap"], 1)
        self.assertIsNone(self.rig.read("watchdog", "cap.json")["load5"])


class UndeliveredInput(Base):
    def lane(self, p):
        self.rig.status = {"lane-a": "idle"}
        self.rig.panes = {"lane-a": p}

    def test_dim_placeholder_never_gets_enter(self):
        self.lane(pane("Try \"fix lint\"", dim=True))
        for m in (0, 3, 3, 3, 3):
            self.rig.run(m)
        self.assertEqual(self.rig.keys, [])

    def test_real_text_waits_two_minutes_then_enter_once(self):
        self.lane(pane("go on"))
        self.rig.run(0)
        self.assertEqual(self.rig.keys, [])             # just seen
        self.rig.panes["lane-a"] = [pane("go on"), pane("go on"), pane()]  # check, look just before Enter, re-check after
        self.rig.run(3)
        self.assertEqual(self.rig.keys, ["lane-a"])
        self.assertEqual(self.rig.sleeps, [watchdog.RECHECK_SECONDS])
        self.assertEqual(self.rig.read("watchdog", "health.json")["enters"], [{"lane": "lane-a", "result": "delivered"}])

    def test_text_changed_resets_the_timer(self):
        self.lane(pane("one"))
        self.rig.run(0)
        self.rig.panes["lane-a"] = pane("two")
        self.rig.run(1)
        self.assertEqual(self.rig.keys, [])

    def test_still_there_after_enter_alerts_and_does_not_press_again(self):
        self.lane(pane("stuck text"))
        self.rig.run(0)
        self.rig.run(3)
        self.assertEqual(self.rig.keys, ["lane-a"])
        self.assertEqual(self.rig.read("watchdog", "health.json")["enters"], [{"lane": "lane-a", "result": "still-there"}])
        self.assertTrue(any("lane lane-a" in a and "undelivered" in a for a in watchdog.last_alerts(self.rig.coord)))
        self.rig.run(3)
        self.assertEqual(self.rig.keys, ["lane-a"])      # Enter once only for this text

    def test_busy_lane_is_left_alone(self):
        self.rig.status = {"lane-a": "busy"}
        self.rig.panes = {"lane-a": pane("typed")}
        self.rig.run(0)
        self.rig.run(10)
        self.assertEqual(self.rig.keys, [])

    def test_menu_pane_is_skipped_without_alert(self):
        for screen in (MENU, pane("x", above="Do you want to make this edit?")):
            self.lane(screen)
            self.rig.run(0)
            self.rig.run(10)
            self.assertEqual(self.rig.keys, [])
        self.assertEqual([a for a in watchdog.last_alerts(self.rig.coord) if "undelivered" in a], [])

    def test_pane_without_prompt_is_skipped(self):
        self.lane("just output, no prompt\n")
        self.rig.run(0)
        self.rig.run(10)
        self.assertEqual(self.rig.keys, [])


class IdleWithWork(Base):
    def setUp(self):
        super().setUp()
        self.rig.status = {"lane-a": "idle"}
        self.rig.panes = {"lane-a": pane()}

    def test_threshold_is_15_minutes(self):
        self.rig.run(0)
        self.rig.run(14)
        self.assertEqual(self.rig.inbox(), [])
        self.rig.run(2)                                   # idle 16 min
        text = self.rig.read("inbox", self.rig.inbox()[0])
        self.assertIn("lane-a", text)
        self.assertIn("idle 16 min", text)
        self.assertIn("PR #12", text)

    def test_busy_resets_idle(self):
        self.rig.run(0)
        self.rig.status["lane-a"] = "busy"
        self.rig.run(10)
        self.rig.status["lane-a"] = "idle"
        self.rig.run(10)
        self.rig.run(10)
        self.assertEqual(self.rig.inbox(), [])

    def test_health_has_idle_minutes_and_daily_total(self):
        self.rig.run(0)
        self.rig.run(20)
        h = self.rig.read("watchdog", "health.json")
        self.assertEqual(h["lanes"]["lane-a"], {"state": "idle", "idle_min": 20})
        (day,) = h["idle_with_work_min"].values()
        self.assertEqual(day, {"lane-a": 20})


class Cooldown(Base):
    def test_alert_cooldown_30_min(self):
        self.rig.status = {"lane-a": "idle", "lane-b": "idle"}
        self.rig.panes = {l: pane(footer="3% until auto-compact") for l in self.rig.status}
        self.rig.run(0)
        self.rig.run(3)
        self.rig.run(3)
        self.assertEqual(len([a for a in watchdog.last_alerts(self.rig.coord) if "context" in a]), 0)
        first = [f for f in self.rig.inbox() if f.endswith("-watchdog.md")]
        self.assertEqual(len(first), 1)                   # only the first run alerted
        self.rig.run(30)
        ctx = [a for a in watchdog.last_alerts(self.rig.coord) if "context" in a and "context_full" not in a]
        self.assertEqual(len(ctx), 2)                     # both lanes again, after the cooldown


class HungSubagent(Base):
    ROW = "◯ general-purpose  Waiting on shard 8 results.    1h 1m 19s · ↓ 70.8k tokens"

    def setUp(self):
        super().setUp()
        self.rig.status = {"lane-a": "busy"}
        self.rig.panes = {"lane-a": pane(subs=[self.ROW])}

    def test_quiet_transcript_is_hung(self):
        self.rig.mtime = {"/w/lane-a": T0 - 25 * MIN}
        self.rig.run(0)
        self.assertIn("lane lane-a: subagent hung (61m, transcript quiet)",
                      watchdog.last_alerts(self.rig.coord))
        self.assertEqual(self.rig.keys, [])               # never kills or types

    def test_recent_transcript_is_fine(self):
        self.rig.mtime = {"/w/lane-a": T0 - 5 * MIN}
        self.rig.run(0)
        self.assertEqual(watchdog.last_alerts(self.rig.coord), [])

    def test_short_subagent_is_fine(self):
        self.rig.panes = {"lane-a": pane(subs=["◯ general-purpose  Quick look  44m 0s · ↓ 1k tokens"])}
        self.rig.mtime = {"/w/lane-a": T0 - 90 * MIN}
        self.rig.run(0)
        self.assertEqual(watchdog.last_alerts(self.rig.coord), [])


class ContextFull(Base):
    def test_only_when_idle(self):
        self.rig.status = {"lane-a": "busy"}
        self.rig.panes = {"lane-a": pane(footer="6% until auto-compact")}
        self.rig.run(0)
        self.assertEqual(watchdog.last_alerts(self.rig.coord), [])
        self.rig.status["lane-a"] = "idle"
        self.rig.run(3)
        self.assertIn("lane lane-a: context nearly full; ask for a handover then /clear",
                      watchdog.last_alerts(self.rig.coord))


class Coordinator(Base):
    def test_stuck_input_gets_enter_like_a_lane(self):
        self.rig.status = {"wb-watch": "idle"}
        self.rig.panes = {"wb-watch": pane("relay this")}
        self.rig.run(0)
        self.rig.panes["wb-watch"] = [pane("relay this"), pane("relay this"), pane()]
        self.rig.run(3)
        self.assertEqual(self.rig.keys, ["wb-watch"])

    def test_busy_40_min_no_growth(self):
        self.rig.status = {"wb-watch": "busy"}
        self.rig.mtime = {"/home/x/watch": T0 - 5 * MIN}
        self.rig.run(0)
        self.rig.run(39)
        self.assertNotIn("ALERT-coordinator.md", self.rig.inbox())
        self.rig.run(2)
        self.assertIn("ALERT-coordinator.md", self.rig.inbox())

    def test_busy_40_min_growing_ok(self):
        self.rig.status = {"wb-watch": "busy"}
        self.rig.run(0)
        for _ in range(15):
            self.rig.mtime = {"/home/x/watch": self.rig.now + 60}
            self.rig.run(3)
        self.assertNotIn("ALERT-coordinator.md", self.rig.inbox())


class Delivery(Base):
    def alert(self):
        self.rig.status = {"lane-a": "idle"}
        self.rig.panes = {"lane-a": pane(footer="3% until auto-compact")}

    def test_one_pointer_line_names_the_inbox_file(self):
        self.alert()
        self.rig.run(0)
        (n,) = self.rig.nudges
        self.assertIn("-watchdog.md", n)
        self.assertNotIn("\n", n)
        self.assertEqual(len([f for f in self.rig.inbox() if f.endswith("-watchdog.md")]), 1)

    def test_at_most_one_nudge_per_10_minutes(self):
        self.alert()
        self.rig.run(0)
        self.rig.status["lane-b"] = "idle"
        self.rig.panes["lane-b"] = pane(footer="3% until auto-compact")
        self.rig.run(3)                                    # new alert, but too soon
        self.assertEqual(len(self.rig.nudges), 1)
        self.rig.status["lane-c"] = "idle"
        self.rig.panes["lane-c"] = pane(footer="3% until auto-compact")
        self.rig.run(8)                                    # 11 min after the first
        self.assertEqual(len(self.rig.nudges), 2)

    def test_nothing_new_nothing_sent(self):
        self.rig.status = {"lane-a": "busy"}
        self.rig.run(0)
        self.assertEqual((self.rig.nudges, self.rig.inbox()), ([], []))

    def test_failure_twice_writes_delivery_alert(self):
        self.alert()
        self.rig.nudge_ok = False
        self.rig.run(0)
        self.assertEqual(len(self.rig.nudges), 2)
        self.assertIn("ALERT-delivery.md", self.rig.inbox())

    def test_one_failure_then_success_is_fine(self):
        self.alert()
        outcomes = iter([False, True])
        deps = self.rig.deps()
        deps.nudge = lambda m: next(outcomes)
        watchdog.run(self.coord, deps)
        self.assertNotIn("ALERT-delivery.md", self.rig.inbox())


class DryRun(Base):
    def snapshot(self):
        out = {}
        for root, dirs, files in os.walk(self.tmp):
            for n in dirs + files:
                p = os.path.join(root, n)
                out[p] = os.stat(p).st_mtime_ns
        return out

    def test_touches_no_files_presses_nothing(self):
        self.rig.status = {"lane-a": "idle", "wb-watch": "idle"}
        self.rig.panes = {"lane-a": pane("real text"), "wb-watch": pane(footer="3% until auto-compact")}
        self.rig.run(0)                                    # a real run first, so state exists
        before = self.snapshot()
        listing = sorted(before)
        rep = self.rig.run(5, dry=True)
        self.rig.run(30, dry=True)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(sorted(self.snapshot()), listing)
        self.assertEqual((self.rig.keys, self.rig.nudges), ([], []))
        self.assertTrue(rep["dry_run"])

    def test_no_coord_dir_is_not_created(self):
        gone = os.path.join(self.tmp, "nope")
        self.rig.status = {"lane-a": "idle"}
        watchdog.run(gone, self.rig.deps(), dry_run=True)
        self.assertFalse(os.path.exists(gone))

    def test_main_dry_run_prints_only(self):
        import io
        from contextlib import redirect_stdout
        os.environ["COORD_DIR"] = self.coord
        self.addCleanup(os.environ.pop, "COORD_DIR", None)
        self.rig.status = {"lane-a": "idle"}
        buf = io.StringIO()
        before = self.snapshot()
        with redirect_stdout(buf):
            rc = watchdog.main(["--dry-run"], deps=self.rig.deps())
        self.assertEqual(rc, 0)
        self.assertIn("lane-a", buf.getvalue())
        self.assertEqual(self.snapshot(), before)


class Health(Base):
    def test_counts_and_names_only(self):
        self.rig.status = {"lane-a": "idle"}
        self.rig.panes = {"lane-a": pane("SECRET-PANE-TEXT", above="PRIVATE OUTPUT")}
        self.rig.run(0)
        self.rig.run(3)
        with open(os.path.join(self.coord, "watchdog", "health.json")) as f:
            raw = f.read()
        self.assertNotIn("SECRET-PANE-TEXT", raw)
        self.assertNotIn("PRIVATE OUTPUT", raw)
        h = json.loads(raw)
        for k in ("last_run", "lanes", "enters", "alerts", "cap", "idle_with_work_min"):
            self.assertIn(k, h)


if __name__ == "__main__":
    unittest.main()
