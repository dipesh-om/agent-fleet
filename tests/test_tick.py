"""fleet-tick end to end: stub claude in a private tmux server, stub gh, fixture transcripts."""
import fcntl
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from unittest import mock

from tests import gitrepo
from tests.gitrepo import GitRepo
from tests.helpers import FleetTestCase, REPO

YAML = """\
repo: {repo}
base: base
tracks:
  api: {{ branch: base-api, brief: briefs/api.md, plan: PLAN.md }}
  types: {{ branch: base-types, brief: briefs/types.md }}
"""
STALLED_TEXT = "Waiting on Task 5 agent to finish; it is still running."
ASKING_TEXT = "Two options exist. Which one should I take, A or B?"
BATCH_RE = re.compile(r"^\[event \d\d:\d\d\] (\d+) changes?$")


def wait_for(fn, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.1)
    return fn()


def assistant(text):
    return json.dumps({"type": "assistant", "message": {
        "role": "assistant", "content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}})


class TickBase(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import paths, supervisor, tmux
        self.paths, self.sup, self.tmux = paths, supervisor, tmux
        self.repo = os.path.join(self.fleet.home, "src")
        self.pdir = os.path.join(self.fleet.home, "fleet", "myapp")
        os.makedirs(os.path.join(self.pdir, "briefs"))
        for t in ("api", "types"):
            os.makedirs(os.path.join(self.repo, ".claude", "worktrees", t))
            with open(os.path.join(self.pdir, "briefs", t + ".md"), "w") as f:
                f.write("# " + t + "\n")
        with open(os.path.join(self.pdir, "fleet.yaml"), "w") as f:
            f.write(YAML.format(repo=self.repo))
        self.state = os.path.join(self.fleet.home, ".local", "state", "fleet")
        self.gh("[]")
        self.write_config("")  # no digest events unless a test asks for them (the default fires at 10:00 and 18:00 UTC)

    # -- setup helpers
    def gh(self, stdout, code=0):
        """Replace the stub gh's canned reply."""
        try:
            os.unlink(os.path.join(self.fleet.home, ".stub", "gh.replies"))
        except OSError:
            pass
        self.fleet.set_stub("gh", stdout, code=code)

    def wt(self, track):
        return os.path.join(self.repo, ".claude", "worktrees", track)

    def start(self, tracks=("api", "types")):
        for t in tracks:
            self.sup.register({"name": "myapp/" + t, "cwd": self.wt(t), "rc": t, "kind": "track",
                               "project": "myapp", "track": t, "prompt": "Read and follow your brief: x"})
        r = self.fleet.run(["fleet", "govern"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        names = ["governor"] + ["myapp/" + t for t in tracks]
        self.assertTrue(wait_for(lambda: all(self.tmux.windows().get(n) for n in names)), self.tmux.windows())
        time.sleep(0.3)  # the stubs print their first prompt

    def transcript(self, track, text, age):
        rec = self.sup.get("myapp/" + track)
        path = self.paths.claude_project_dir(rec["cwd"])
        os.makedirs(path, exist_ok=True)
        f = os.path.join(path, rec["session_id"] + ".jsonl")
        with open(f, "w") as h:
            h.write(assistant(text) + "\n")
        t = time.time() - age
        os.utime(f, (t, t))
        return f

    def stall_and_ask(self):
        self.transcript("api", STALLED_TEXT, 25 * 60 + 5)
        self.transcript("types", ASKING_TEXT, 5 * 60)

    def tick(self, *args):
        return self.fleet.run(["fleet-tick", *args])

    def tick_ok(self, *args):
        r = self.tick(*args)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def read(self, name):
        with open(os.path.join(self.state, name)) as f:
            return f.read()

    def tick_state(self):
        with open(os.path.join(self.state, "tick.json")) as f:
            return json.load(f)

    def tick_log(self):
        try:
            with open(os.path.join(self.state, "tick.log")) as f:
                return f.read()
        except OSError:
            return ""

    def gov_input(self):
        try:
            with open(os.path.join(self.fleet.home, ".stub", "claude.input")) as f:
                return f.read().splitlines()
        except OSError:
            return []

    def batches(self):
        return [x for x in self.gov_input() if x.startswith("[event ")]

    def to_window(self, name, *keys, literal=False):
        args = ["send-keys", "-t", "=fleet:=" + name] + (["-l"] if literal else []) + list(keys)
        self.fleet.tmux(*args)

    def pane(self, name):
        return self.fleet.tmux("capture-pane", "-p", "-t", "=fleet:=" + name).stdout

    def die(self, name):
        """End the stub so the window falls back to a bare shell."""
        self.to_window(name, "C-d")
        self.assertTrue(wait_for(lambda: self.tmux.windows().get(name) is False))

    def write_config(self, text):
        """The test config. Digests are off unless `text` sets `digest`, so a run between 10:00 and 11:00 UTC (or 18:00 and 19:00) sees no digest event."""
        if not re.search(r"^digest:", text, re.M):
            text = "digest: []\n" + text
        os.makedirs(os.path.dirname(self.paths.config_path()), exist_ok=True)
        with open(self.paths.config_path(), "w") as f:
            f.write(text)


class DryRunTests(TickBase):
    def test_dry_run_prints_batch(self):
        self.start()
        self.stall_and_ask()
        before = os.path.join(self.state, "tick.json")
        with open(before, "w") as f:
            f.write('{"pending": []}\n')
        sessions_before = self.read("sessions.json")
        self.die("governor")  # a sync would restart it
        r = self.tick_ok("--dry-run")
        lines = r.stdout.splitlines()
        heads = [i for i, x in enumerate(lines) if BATCH_RE.match(x)]
        self.assertEqual(len(heads), 1, r.stdout)
        self.assertEqual(BATCH_RE.match(lines[heads[0]]).group(1), "2")
        body = lines[heads[0] + 1:]
        self.assertEqual(len(body), 2, r.stdout)
        self.assertRegex(body[0], r'^- myapp/api: stalled 2\dm \("Waiting on Task 5 agent"; '
                                  r'agent log silent since \d\d:\d\d\)$')
        self.assertRegex(body[1], r'^- myapp/types: asking: "Two options exist\. Which one should I take, A or B\?"$')
        self.assertEqual(self.gov_input(), [])
        with open(before) as f:
            self.assertEqual(f.read(), '{"pending": []}\n')
        self.assertFalse(os.path.exists(os.path.join(self.state, "gh", "myapp.json")))
        self.assertEqual(self.read("sessions.json"), sessions_before)
        self.assertFalse(self.tmux.windows()["governor"], "dry run must not sync")
        self.assertFalse(any("/usage" in " ".join(a) for a in self.fleet.stub_log("claude")))
        for argv in self.fleet.stub_log("gh"):
            self.assertEqual(argv[:2], ["pr", "list"])  # reads only
        self.assertIn("dry run", r.stdout)

    def test_dry_run_leaves_no_state_files(self):
        self.start()
        self.stall_and_ask()
        self.tick_ok("--dry-run")
        self.assertFalse(os.path.exists(os.path.join(self.state, "tick.json")))
        self.assertFalse(os.path.exists(os.path.join(self.state, "gh", "myapp.json")))

    def test_dry_run_with_nothing_to_report(self):
        self.start()
        r = self.tick_ok("--dry-run")
        self.assertNotRegex(r.stdout, r"\[event ")
        self.assertIn("no events", r.stdout)


class DeliveryTests(TickBase):
    def test_event_delivered_once(self):
        self.start()
        self.stall_and_ask()
        self.tick_ok()
        self.assertTrue(wait_for(lambda: self.batches()), self.gov_input())
        batch = self.batches()[0]
        self.assertTrue(batch.startswith("[event "), batch)
        self.assertRegex(batch, r"^\[event \d\d:\d\d\] 2 changes / - myapp/api: stalled .* / - myapp/types: asking: ")
        self.assertNotIn("\n", batch)
        st = self.tick_state()
        self.assertEqual(st["pending"], [])
        self.assertEqual(len(st["sent"]), 2)
        self.tick_ok()
        time.sleep(0.5)
        self.assertEqual(len(self.batches()), 1)
        self.assertEqual(len(self.gov_input()), 1)

    def test_busy_governor_keeps_pending(self):
        self.start()
        self.stall_and_ask()
        self.to_window("governor", "/busy", "Enter")
        self.assertTrue(wait_for(lambda: self.tmux.is_busy(self.pane("governor"))))
        self.tick_ok()
        time.sleep(0.4)
        self.assertEqual(self.gov_input(), [])
        st = self.tick_state()
        self.assertEqual(len(st["pending"]), 2)
        self.assertEqual(st["sent"], [], "undelivered events must not count towards the hourly cap")
        self.assertTrue(st["pending"][0].startswith("myapp/api: stalled"), st["pending"])
        self.to_window("governor", "/idle", "Enter")
        self.assertTrue(wait_for(lambda: not self.tmux.is_busy(self.pane("governor"))))
        self.tick_ok()
        self.assertTrue(wait_for(lambda: self.batches()))
        self.assertRegex(self.batches()[0], r"2 changes")
        self.assertEqual(self.tick_state()["pending"], [])
        self.assertEqual(len(self.batches()), 1)

    def test_unsent_text_in_governor_input_is_never_typed_over(self):
        self.start()
        self.stall_and_ask()
        self.to_window("governor", "half typed", literal=True)
        self.assertTrue(wait_for(lambda: "half typed" in self.pane("governor")))
        self.tick_ok()
        time.sleep(0.4)
        self.assertEqual(self.gov_input(), [])
        self.assertEqual(len(self.tick_state()["pending"]), 2)
        self.assertIn("half typed", self.pane("governor"))
        self.to_window("governor", "C-u")
        self.assertTrue(wait_for(lambda: "half typed" not in self.pane("governor")))
        self.tick_ok()
        self.assertTrue(wait_for(lambda: self.batches()))
        self.assertEqual(self.tick_state()["pending"], [])

    def test_new_events_queue_behind_pending(self):
        self.start()
        self.stall_and_ask()
        self.to_window("governor", "/busy", "Enter")
        self.assertTrue(wait_for(lambda: self.tmux.is_busy(self.pane("governor"))))
        self.tick_ok()
        self.transcript("types", "All done. Draft PR #3 is open.", 5 * 60)
        self.tick_ok()
        pend = self.tick_state()["pending"]
        self.assertEqual([x.split(":")[0] for x in pend], ["myapp/api", "myapp/types", "myapp/types"])

    def test_missing_governor_window_types_nothing(self):
        self.start()
        self.stall_and_ask()
        self.sup.set_enabled("governor", False)
        self.fleet.tmux("kill-window", "-t", "=fleet:=governor")
        self.tick_ok()
        self.assertEqual(len(self.tick_state()["pending"]), 2)
        self.assertNotIn("governor", self.tmux.windows())

    def test_unregistered_windows_are_never_typed_into_or_read(self):
        self.start()
        self.stall_and_ask()
        rogue = os.path.join(self.fleet.home, "rogue.txt")
        self.fleet.tmux("new-window", "-d", "-t", "=fleet:", "-n", "rogue", "bash", "-c",
                        "echo \"You've hit your 5-hour limit\"; cat > " + rogue)
        self.assertTrue(wait_for(lambda: "rogue" in self.tmux.windows()))
        time.sleep(0.3)
        self.tick_ok()
        self.tick_ok()
        time.sleep(0.4)
        if os.path.exists(rogue):
            with open(rogue) as f:
                self.assertEqual(f.read(), "")
        self.assertNotIn("rogue", json.dumps(self.tick_state()))
        self.assertNotIn("rogue", " ".join(self.gov_input()))
        self.assertEqual(sum("usage limit" in x for x in self.tick_state()["pending"]), 0)

    def test_unregistered_governor_window_is_left_alone(self):
        self.start()
        self.stall_and_ask()
        self.sup.unregister("governor")  # the window keeps running, but it is no longer the governor's
        self.tick_ok()
        time.sleep(0.4)
        self.assertEqual(self.gov_input(), [])
        self.assertEqual(len(self.tick_state()["pending"]), 2)

    def test_cleared_condition_can_fire_again(self):
        self.start()
        self.transcript("types", ASKING_TEXT, 5 * 60)
        self.tick_ok()
        self.assertTrue(wait_for(lambda: len(self.batches()) == 1))
        self.transcript("types", "Going with A.", 5 * 60)  # the question is answered: condition clears
        self.tick_ok()
        self.transcript("types", ASKING_TEXT, 5 * 60)
        self.tick_ok()
        self.assertTrue(wait_for(lambda: len(self.batches()) == 2), self.batches())

    def test_usage_keys_survive_session_scoped_clearing(self):
        self.start()
        self.fleet.set_stub("claude", "Current session: 85% used\n", when="/usage")
        self.tick_ok()
        self.assertIn("usage:warn", self.tick_state()["active"])
        self.tick_ok()  # a second tick checks sessions and clears vanished keys under its scope
        self.assertIn("usage:warn", self.tick_state()["active"])

    def test_dropped_pending_is_logged(self):
        self.start()
        self.sup.set_enabled("governor", False)
        with open(os.path.join(self.state, "tick.json"), "w") as f:
            json.dump({"pending": ["myapp/api: e%d" % i for i in range(510)]}, f)
        self.tick_ok()
        self.assertEqual(len(self.tick_state()["pending"]), 500)
        self.assertRegex(self.tick_log(), r"dropped 10 oldest pending")

    def test_enter_failure_is_logged_and_shown_in_summary(self):
        from fleetlib import tick, tmux
        self.start()
        self.stall_and_ask()
        with mock.patch.object(tmux, "send_keys", return_value=False):
            self.assertEqual(tick.main([]), 0)
        log = self.tick_log()
        self.assertIn("governor input blocked", log)
        self.assertEqual(len(self.tick_state()["pending"]), 2)

    def test_usage_error_goes_to_stderr(self):
        r = self.tick("--bogus")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(r.stdout, "")
        self.assertIn("usage: fleet-tick", r.stderr)

    def test_hourly_cap_leaves_the_rest_pending(self):
        self.start()
        with open(os.path.join(self.state, "tick.json"), "w") as f:
            json.dump({"pending": ["myapp/api: e%d" % i for i in range(35)]}, f)
        self.tick_ok()
        self.assertTrue(wait_for(lambda: self.batches()))
        self.assertIn("30 changes", self.batches()[0])
        self.assertEqual(len(self.tick_state()["pending"]), 5)


class FailureTests(TickBase):
    def test_detector_failure_does_not_stop_sync(self):
        self.start()
        self.gh("boom", code=1)
        self.transcript("types", "\x00{garbage", 3000)
        with open(self.transcript("api", "x", 10), "w") as f:
            f.write('{"type": "assistant", "mess')  # truncated last line
        self.die("myapp/api")
        r = self.tick_ok()
        self.assertTrue(wait_for(lambda: self.tmux.windows().get("myapp/api")), "session was not restarted")
        self.assertTrue(wait_for(lambda: self.batches()))
        batch = self.batches()[0]
        self.assertIn("myapp/api: restarted", batch)
        self.assertNotIn("PR #", batch)
        self.assertIn("gh: myapp: pr list failed", self.tick_log())
        self.assertEqual(r.stderr.strip(), "")

    def test_each_step_failure_is_isolated(self):
        from fleetlib import clock, detect, ghwatch, pushing, quality, supervisor, tick
        self.start(tracks=("api",))
        canned = {
            "sync": (supervisor, "sync", ["myapp/x: restarted"], "myapp/x: restarted"),
            "usage": (pushing, "usage_guard", ["usage: 90% (warn at 80)"], "usage: 90%"),
            "sessions": (detect, "session_conditions",
                         [detect.Condition("myapp/api:asking", "asking", "asking: q")], "myapp/api: asking: q"),
            "github": (ghwatch, "diff", ["myapp/api: PR #1 opened"], "PR #1 opened"),
            "quality": (quality, "suggestions", ["myapp/api: quality: q"], "quality: q"),
            "digest": (clock, "due_digests", ["2020-01-01 10:00"], "digest 10:00"),
        }
        for broken in canned:
            with self.subTest(broken=broken):
                for f in ("tick.json", "tick.log"):
                    try:
                        os.unlink(os.path.join(self.state, f))
                    except OSError:
                        pass
                before = len(self.batches())
                patches = [mock.patch.object(ghwatch, "snapshot", lambda p: {"1": {}})]
                for key, (mod, attr, value, _t) in canned.items():
                    if key == broken:
                        patches.append(mock.patch.object(mod, attr, side_effect=RuntimeError("boom-" + key)))
                    else:
                        patches.append(mock.patch.object(mod, attr, return_value=value))
                for p in patches:
                    p.start()
                try:
                    rc = tick.main([])
                finally:
                    for p in patches:
                        p.stop()
                self.assertEqual(rc, 0)
                self.assertTrue(wait_for(lambda: len(self.batches()) > before), broken)
                batch = self.batches()[-1]
                for key, (_m, _a, _v, text) in canned.items():
                    if key == broken:
                        self.assertNotIn(text, batch)
                    else:
                        self.assertIn(text, batch, (broken, key))
                self.assertIn("boom-" + broken, self.tick_log())
                self.assertIn("Traceback", self.tick_log())

    def test_state_file_survives_corrupt_tick_json(self):
        self.start()
        self.stall_and_ask()
        with open(os.path.join(self.state, "tick.json"), "w") as f:
            f.write("{not json")
        self.tick_ok()
        self.assertTrue(wait_for(lambda: self.batches()))
        self.assertEqual(self.tick_state()["pending"], [])

    def test_gh_failure_gives_no_github_lines_and_logs(self):
        self.start()
        self.gh("not json at all")
        self.tick_ok()
        self.tick_ok()
        self.assertEqual(self.tick_state()["pending"], [])
        self.assertEqual(self.batches(), [])
        self.assertIn("gh: myapp: pr list failed", self.tick_log())
        self.assertFalse(os.path.exists(os.path.join(self.state, "gh", "myapp.json")))

    def test_second_tick_while_first_runs_does_nothing(self):
        self.start()
        self.stall_and_ask()
        fd = os.open(os.path.join(self.state, "tick.lock"), os.O_CREAT | os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.tick_ok()
        finally:
            os.close(fd)
        self.assertEqual(self.gov_input(), [])
        self.assertFalse(os.path.exists(os.path.join(self.state, "tick.json")))

    def test_log_is_trimmed_when_large(self):
        self.start()
        with open(os.path.join(self.state, "tick.log"), "w") as f:
            f.write(("x" * 99 + "\n") * 20000)  # 2 MB
        self.tick_ok()
        self.assertLess(os.path.getsize(os.path.join(self.state, "tick.log")), 1_000_000)
        self.assertRegex(self.tick_log().splitlines()[-1], r"tick")


class GithubTests(TickBase):
    PR = {"number": 7, "headRefName": "base-api", "isDraft": True, "mergeable": "MERGEABLE",
          "headRefOid": "abc", "state": "OPEN"}

    def test_first_sight_records_only_then_changes_are_reported(self):
        self.start()
        self.tick_ok()
        self.assertEqual(self.tick_state()["pending"], [])
        self.assertTrue(os.path.exists(os.path.join(self.state, "gh", "myapp.json")))
        self.gh(json.dumps([self.PR]))
        self.tick_ok()
        self.assertTrue(wait_for(lambda: self.batches()))
        self.assertRegex(self.batches()[0], r"1 change / - myapp/api: PR #7 opened \(draft\)$")
        self.tick_ok()
        self.assertEqual(len(self.batches()), 1)


class GovernTests(TickBase):
    @property
    def marker(self):
        return os.path.join(self.state, "events.paused")

    def govern(self, flag):
        r = self.fleet.run(["fleet", "govern", flag])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def test_pause_marker_survives_corrupt_tick_json_and_is_idempotent(self):
        self.start()
        self.stall_and_ask()
        for _ in range(2):
            self.govern("--pause")
        self.assertTrue(os.path.exists(self.marker))
        with open(os.path.join(self.state, "tick.json"), "w") as f:
            f.write("{not json")
        self.tick_ok()
        time.sleep(0.3)
        self.assertEqual(self.gov_input(), [])
        self.assertTrue(os.path.exists(self.marker))
        self.assertEqual(len(self.tick_state()["pending"]), 2)
        for _ in range(2):
            self.govern("--resume")
        self.assertFalse(os.path.exists(self.marker))
        self.tick_ok()
        self.assertTrue(wait_for(lambda: self.batches()))

    def test_pause_during_a_running_tick_holds_the_batch(self):
        from fleetlib import tick
        self.start()
        self.stall_and_ask()

        def pause_mid_tick(*a, **k):  # the human pauses after the detectors, before delivery
            self.govern("--pause")
            return []
        with mock.patch.object(tick, "_digests", pause_mid_tick):
            self.assertEqual(tick.main([]), 0)
        time.sleep(0.4)
        self.assertEqual(self.gov_input(), [])
        st = self.tick_state()
        self.assertEqual(len(st["pending"]), 2)
        self.assertNotIn("paused_events", st, "the flag lives in the marker file, not tick.json")
        self.govern("--resume")
        self.tick_ok()
        self.assertTrue(wait_for(lambda: self.batches()))
        self.assertEqual(self.tick_state()["pending"], [])

    def test_pause_is_not_undone_by_a_tick_saving_stale_state(self):
        self.start()
        self.stall_and_ask()
        fd = os.open(os.path.join(self.state, "tick.lock"), os.O_CREAT | os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)  # a long tick holds the lock
            self.govern("--pause")
        finally:
            os.close(fd)
        self.tick_ok()
        self.assertTrue(os.path.exists(self.marker))
        self.assertEqual(self.gov_input(), [])

    def test_govern_shows_paused_state(self):
        self.start()
        self.govern("--pause")
        r = self.fleet.run(["fleet", "govern"])
        self.assertIn("events: paused", r.stdout)
        r = self.fleet.run(["fleet", "status"])
        self.assertIn("events: paused", r.stdout)
        self.govern("--resume")
        self.assertNotIn("events: paused", self.fleet.run(["fleet", "govern"]).stdout)

    def test_govern_pause_resume(self):
        self.start()
        self.stall_and_ask()
        r = self.fleet.run(["fleet", "govern", "--pause"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(os.path.exists(self.marker))
        self.assertIn("events to the governor paused (steps 1-2 keep running)", r.stdout)
        self.die("myapp/types")
        self.tick_ok()
        self.assertTrue(wait_for(lambda: self.tmux.windows().get("myapp/types")), "restarts still happen")
        time.sleep(0.3)
        self.assertEqual(self.gov_input(), [])
        st = self.tick_state()
        self.assertTrue(len(st["pending"]) >= 3, st["pending"])
        self.assertTrue(any("/usage" in " ".join(a) for a in self.fleet.stub_log("claude")),
                        "usage guard runs while paused")
        r = self.fleet.run(["fleet", "govern", "--resume"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(self.marker))
        self.assertIn("events to the governor resumed (steps 1-2 keep running)", r.stdout)
        self.tick_ok()
        self.assertTrue(wait_for(lambda: self.batches()))
        self.assertIn("myapp/types: restarted", self.batches()[0])
        self.assertEqual(self.tick_state()["pending"], [])

    def test_govern_rejects_unknown_option(self):
        r = self.fleet.run(["fleet", "govern", "--bogus"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("usage: fleet govern", r.stdout + r.stderr)


class SignalTests(TickBase):
    def test_usage_warn_reaches_the_batch_once(self):
        self.start()
        self.fleet.set_stub("claude", "Current session: 85% used\n", when="/usage")
        self.tick_ok()
        self.assertTrue(wait_for(lambda: self.batches()))
        self.assertIn("usage: 85% (warn at 80)", self.batches()[0])
        st = self.tick_state()
        st["last_usage_check"] = 0
        with open(os.path.join(self.state, "tick.json"), "w") as f:
            json.dump(st, f)
        self.tick_ok()
        self.assertEqual(len([a for a in self.fleet.stub_log("claude") if "/usage" in a]), 2)
        time.sleep(0.4)
        self.assertEqual(len(self.batches()), 1)

    def test_digest_fires_once_at_its_time(self):
        now = datetime.fromtimestamp(time.time(), timezone.utc)  # time.time(), so a faked clock (tests/helpers.py) applies
        if now.hour == 0 and now.minute < 5:
            self.skipTest("too close to midnight for a digest one minute ago")
        at = now - timedelta(minutes=1)
        self.write_config('digest: ["%s"]\n' % at.strftime("%H:%M"))
        self.start()
        self.tick_ok()
        self.assertTrue(wait_for(lambda: self.batches()))
        self.assertRegex(self.batches()[0], r"1 change / - digest %s$" % at.strftime("%H:%M"))
        self.assertEqual(len(self.tick_state()["digest_fired"]), 1)
        self.tick_ok()
        time.sleep(0.4)
        self.assertEqual(len(self.batches()), 1)

    def test_batch_header_uses_configured_timezone(self):
        now = datetime.fromtimestamp(time.time(), timezone.utc)  # time.time(), so a faked clock (tests/helpers.py) applies
        if now.hour == 0 and now.minute < 5:
            self.skipTest("too close to midnight")
        self.write_config("timezone: Asia/Kolkata\n")
        self.start()
        self.stall_and_ask()
        self.tick_ok()
        self.assertTrue(wait_for(lambda: self.batches()))
        head = re.match(r"\[event (\d\d):(\d\d)\]", self.batches()[0])
        got = int(head.group(1)) * 60 + int(head.group(2))
        want = (now.hour * 60 + now.minute + 330) % 1440
        self.assertLessEqual(min(abs(got - want), 1440 - abs(got - want)), 3)

    def test_silent_since_uses_configured_timezone(self):
        self.write_config("timezone: America/New_York\n")
        self.start()
        self.stall_and_ask()
        r = self.tick_ok("--dry-run")
        head = re.search(r"\[event (\d\d):(\d\d)\]", r.stdout)
        since = re.search(r"silent since (\d\d):(\d\d)\)", r.stdout)
        gap = (int(head.group(1)) * 60 + int(head.group(2)) - int(since.group(1)) * 60 - int(since.group(2))) % 1440
        self.assertTrue(15 <= gap <= 90, (head.group(0), since.group(0)))

    def test_limit_pane_triggers_usage_guard_now(self):
        self.start()
        self.fleet.set_stub("claude", "Current session: 30% used\n", when="/usage")
        self.tick_ok()  # the regular guard runs and is then quiet for ten minutes
        self.assertEqual(len([a for a in self.fleet.stub_log("claude") if "/usage" in a]), 1)
        self.to_window("myapp/api", "/limit", "Enter")
        self.assertTrue(wait_for(lambda: "hit your" in self.pane("myapp/api")))
        self.tick_ok()
        self.assertEqual(len([a for a in self.fleet.stub_log("claude") if "/usage" in a]), 2)
        self.assertTrue(wait_for(lambda: self.batches()))
        self.assertIn("myapp/api: hit the usage limit", self.batches()[0])
        self.tick_ok()  # still limited: no repeat, no new forced check
        self.assertEqual(len([a for a in self.fleet.stub_log("claude") if "/usage" in a]), 2)
        time.sleep(0.4)
        self.assertEqual(len(self.batches()), 1)

    def test_restart_event(self):
        self.start()
        self.die("myapp/api")
        self.tick_ok()
        self.assertTrue(wait_for(lambda: self.batches()))
        self.assertRegex(self.batches()[0], r"1 change / - myapp/api: restarted$")


class QualityTickTests(TickBase):
    def test_quality_suggestion_end_to_end(self):
        from fleetlib import quality
        gitrepo.init_repo(self.wt("api"))
        sha = gitrepo.commit_file_at(self.wt("api"), "a.txt", "a", "a", time.time() - 86400)
        with open(os.path.join(self.wt("api"), "PLAN.md"), "w") as f:
            f.write("- Task 1 - %s - review: fixes\n" % sha[:12])
        self.start()
        quality.record_verify("myapp", 5, "api", False)
        quality.record_verify("myapp", 5, "api", False)
        self.tick_ok()
        self.assertTrue(wait_for(lambda: self.batches()))
        batch = self.batches()[0]
        self.assertIn("myapp/api: quality: 1 review needed fixes and 2 PR checks failed this week; "
                      "suggest tracks.api.model: opus (controller)", batch)
        self.assertEqual(batch.count("quality:"), 1)
        self.tick_ok()
        time.sleep(0.4)
        self.assertEqual(len(self.batches()), 1)
        self.assertEqual(self.tick_state()["pending"], [])


class StatusHookTests(TickBase):
    def states(self):
        r = self.fleet.run(["fleet", "status"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        rows = {}
        for line in r.stdout.splitlines()[1:]:
            cells = line.split()
            rows[cells[0]] = cells[1]
        return rows

    def test_states_come_from_the_detectors(self):
        self.start()
        self.assertEqual(self.states(), {"api": "idle", "types": "idle"})
        self.stall_and_ask()
        self.assertEqual(self.states(), {"api": "stalled", "types": "asking"})
        self.transcript("api", "x", 5)
        self.to_window("myapp/api", "/busy", "Enter")
        self.assertTrue(wait_for(lambda: self.tmux.is_busy(self.pane("myapp/api"))))
        self.assertEqual(self.states()["api"], "coding")
        self.to_window("myapp/api", "/limit", "Enter")
        self.assertTrue(wait_for(lambda: self.states()["api"] == "limit"))
        self.transcript("types", "All done. Draft PR #3 is open.", 5 * 60)
        self.assertEqual(self.states()["types"], "finished")
        self.transcript("types", "still going", 40 * 60)
        self.to_window("myapp/types", "/busy", "Enter")
        self.assertTrue(wait_for(lambda: self.tmux.is_busy(self.pane("myapp/types"))))
        self.assertEqual(self.states()["types"], "hung")


class LaunchGovernorTests(FleetTestCase):
    def test_launch_starts_governor(self):
        git = GitRepo(os.path.join(self.fleet.home, "src"))
        with open(os.path.join(self.fleet.home, ".claude.json"), "w") as f:
            json.dump({"projects": {git.clone: {"hasTrustDialogAccepted": True}}}, f)
        d = os.path.join(self.fleet.home, "fleet", "myapp")
        os.makedirs(os.path.join(d, "briefs"))
        with open(os.path.join(d, "briefs", "api.md"), "w") as f:
            f.write("# api\n")
        with open(os.path.join(d, "fleet.yaml"), "w") as f:
            f.write("repo: %s\nbase: base\ntracks:\n  api: { branch: base-api, brief: briefs/api.md }\n" % git.clone)
        self.fleet.set_stub("gh", "[]", when="pr list")
        for _ in range(2):
            r = self.fleet.run(["fleet", "launch"])
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(os.path.join(self.fleet.home, ".local/state/fleet/sessions.json")) as f:
            sessions = json.load(f)["sessions"]
        gov = [s for s in sessions if s["name"] == "governor"]
        self.assertEqual(len(gov), 1)
        g = gov[0]
        gdir = os.path.join(self.fleet.home, "fleet", "governor")
        self.assertEqual((g["cwd"], g["rc"], g["model"], g["effort"], g["mode"], g["kind"]),
                         (gdir, "governor", "sonnet", "medium", "auto", "governor"))
        self.assertEqual(g["env"], {"CLAUDE_CODE_SUBAGENT_MODEL": "sonnet", "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "50"})
        self.assertEqual(g["prompt"], "Use the fleet-governor skill. Read %s first." % os.path.join(gdir, "state.md"))
        self.assertTrue(g["enabled"])
        self.assertTrue(os.path.isfile(os.path.join(gdir, "state.md")))
        self.assertTrue(os.path.isdir(os.path.join(gdir, "log")))
        argv_file = os.path.join(self.fleet.home, ".stub", "claude.argv.governor")
        self.assertTrue(wait_for(lambda: os.path.exists(argv_file) and os.path.getsize(argv_file) > 0))
        with open(argv_file) as f:
            argv = f.read().splitlines()
        self.assertEqual(argv[argv.index("--model") + 1], "sonnet")
        self.assertEqual(argv[argv.index("--effort") + 1], "medium")
        self.assertEqual(argv[argv.index("--remote-control") + 1], "governor")
        windows = self.fleet.tmux("list-windows", "-t", "=fleet", "-F", "#{window_name}").stdout.split()
        self.assertEqual(windows.count("governor"), 1)
        with open(os.path.join(self.fleet.home, ".stub", "claude.env.governor")) as f:
            env = f.read()
        self.assertIn("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=50", env)

    def test_ensure_governor_keeps_existing_record_and_session_id(self):
        from fleetlib import config, governor, supervisor
        cfg = config.load_config()
        governor.ensure_governor(cfg)
        sid = supervisor.get("governor")["session_id"]
        with open(os.path.join(self.fleet.home, "fleet", "governor", "state.md"), "w") as f:
            f.write("# my notes\n")
        governor.ensure_governor(cfg)
        self.assertEqual(supervisor.get("governor")["session_id"], sid)
        with open(os.path.join(self.fleet.home, "fleet", "governor", "state.md")) as f:
            text = f.read()
        self.assertTrue(text.endswith("# my notes\n"), "the governor's own text stays; only the rules section is added")
        self.assertEqual(text.count("## Human rules (read first)"), 1)

    def test_deliver_refuses_a_missing_or_unregistered_governor(self):
        from fleetlib import governor
        self.assertFalse(governor.deliver("[event 10:00] 1 change / - x"))

    def test_deliver_accepts_bool_or_completed_process_results(self):
        import subprocess
        from fleetlib import config, governor, tmux
        governor.ensure_governor(config.load_config())
        self.assertTrue(wait_for(lambda: tmux.windows().get("governor")))
        time.sleep(0.3)

        def cp(code):
            return subprocess.CompletedProcess([], code)
        cases = [((True, True), True), ((cp(0), cp(0)), True), ((True, cp(0)), True), ((cp(0), True), True),
                 ((False, True), False), ((cp(1), cp(0)), False), ((True, cp(1)), False), ((True, False), False),
                 ((None, True), False)]
        for (lit, enter), want in cases:
            with mock.patch.object(tmux, "send_literal", return_value=lit), \
                    mock.patch.object(tmux, "send_keys", return_value=enter):
                self.assertIs(governor.deliver("[event 10:00] 1 change / - x"), want, (lit, enter))

    def test_deliver_rejects_command_like_text(self):
        from fleetlib import config, governor
        governor.ensure_governor(config.load_config())
        for bad in ("/clear", "!ls", "# note", ""):
            with self.assertRaises(ValueError):
                governor.deliver(bad)
