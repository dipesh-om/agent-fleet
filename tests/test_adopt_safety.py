"""fleet adopt: observe-only until cut-over, and the refusals that keep other people's windows safe."""
import json
import os
import subprocess
import time

from tests.helpers import REPO
from tests.test_adopt import ASK, SID, AdoptBase, read, wait_for


class ObserveTests(AdoptBase):
    """A real tick must not feed events about a session another supervisor still drives."""

    def gov_lines(self):
        return [x for x in read(self.inp).splitlines() if x.startswith("[event ")]

    def start_governor(self):
        r = self.fleet.run(["fleet", "govern"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(wait_for(lambda: self.tmux.windows().get("governor")))
        self.assertTrue(wait_for(lambda: "❯" in self.tmux.capture("governor")))
        time.sleep(0.3)

    def tick_log(self):
        return read(os.path.join(self.fleet.home, ".local", "state", "fleet", "tick.log"))

    def test_real_tick_delivers_nothing_until_live(self):
        self.legacy()
        self.transcript(ASK, 5 * 60)
        self.start_governor()
        self.assertEqual(self.adopt().returncode, 0)
        for _ in range(2):
            t = self.fleet.run(["fleet-tick"])
            self.assertEqual(t.returncode, 0, t.stderr)
        self.assertEqual(self.gov_lines(), [])
        self.assertEqual(self.tick_log().count("observed: myapp/a"), 1)  # once per condition
        self.assertIn("asking", self.tick_log())
        self.assertEqual(self.live().returncode, 0)
        self.assertFalse(self.sup.get("myapp/a")["observe"])
        self.fleet.run(["fleet-tick"])
        self.assertTrue(wait_for(lambda: any("myapp/a: asking" in x for x in self.gov_lines())), read(self.inp))

    def test_live_is_only_for_adopted_records(self):
        self.assertEqual(self.live().returncode, 1)
        self.sup.register({"name": "myapp/a", "cwd": self.cwd, "kind": "track", "project": "myapp", "track": "a"})
        r = self.live()
        self.assertEqual(r.returncode, 1)
        self.assertIn("not adopted", r.stderr)
        self.assertNotIn("observe", self.sup.get("myapp/a"))

    def test_live_changes_only_observe_and_restart(self):
        self.legacy()
        self.adopt()
        before = self.sup.get("myapp/a")
        self.assertEqual(self.live().returncode, 0)
        after = self.sup.get("myapp/a")
        self.assertEqual({k: v for k, v in after.items() if k != "observe"},
                         {k: v for k, v in before.items() if k != "observe"})
        self.assertFalse(after["observe"])
        self.assertEqual(self.live("--restart").returncode, 0)
        self.assertTrue(self.sup.get("myapp/a")["restart"])

    def test_say_allowed_after_live(self):
        self.legacy()
        self.adopt()
        self.live()
        r = self.fleet.run(["fleet-say", "myapp/a", "hello live"])
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_dry_run_line_names_adopted(self):
        self.legacy()
        self.adopt()
        t = self.fleet.run(["fleet-tick", "--dry-run"])
        self.assertIn("1 adopted (observing/watch-only)", t.stdout)
        self.assertNotIn("would sync 1 registered", t.stdout)


class AdoptSafetyTests(AdoptBase):
    def refuses(self, r, word):
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(word, r.stderr)

    def test_multi_pane_window_refused(self):
        self.legacy()
        self.plain_window("two", panes=2)
        self.refuses(self.adopt(target="legacy:two"), "panes")
        self.assertIsNone(self.sup.get("myapp/a"))

    def test_multi_pane_after_adoption_blocks_restart(self):
        self.legacy()
        self.adopt("--restart")
        self.live()
        self.kill_claude()
        self.assertTrue(wait_for(lambda: self.tmux.windows().get("myapp/a") is False))
        self.fleet.tmux("split-window", "-d", "-t", "=legacy:=myapp-a", "sleep", "600")
        before = self.pane()
        self.assertEqual(self.sup.sync(), ["myapp/a: SKIP (adopted window has 2 panes)"])
        self.assertEqual(self.pane(), before)

    def test_duplicate_window_names_refused(self):
        self.legacy()
        self.plain_window("dup")
        self.plain_window("dup")
        self.refuses(self.adopt(target="legacy:dup"), "more than one")

    def test_fleets_own_session_refused(self):
        self.legacy()
        self.fleet.tmux("new-session", "-d", "-s", "fleet", "-n", "w", "sleep", "600")
        self.refuses(self.adopt(target="fleet:w"), "fleet's own")

    def test_same_target_twice_refused(self):
        self.legacy()
        self.assertEqual(self.adopt().returncode, 0)
        self.refuses(self.adopt(track="b"), "already adopted as myapp/a")
        self.assertIsNone(self.sup.get("myapp/b"))

    def test_force_readopt_same_target_ok(self):
        self.legacy()
        self.adopt()
        self.assertEqual(self.adopt("--force").returncode, 0)

    def test_warnings_are_not_refusals(self):
        self.plain_window("myapp-a")
        r = self.adopt()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("warning: no transcript", r.stderr)
        self.assertIn("warning: no claude", r.stderr)

    def test_cwd_is_realpath(self):
        self.legacy()
        link = os.path.join(self.fleet.home, "lnk")
        os.symlink(self.cwd, link)
        self.assertEqual(self.adopt(cwd=link).returncode, 0)
        self.assertEqual(self.sup.get("myapp/a")["cwd"], os.path.realpath(self.cwd))

    def test_unreadable_registry_is_a_clean_error(self):
        self.legacy()
        with open(self.paths.sessions_path(), "w") as f:
            f.write("{nope")
        r = self.adopt()
        self.refuses(r, "unreadable")
        self.assertNotIn("Traceback", r.stderr)

    def test_pause_says_adopted_not_paused(self):
        self.legacy()
        self.adopt()
        r = self.fleet.run(["fleet", "pause"])
        self.assertIn("myapp/a: adopted, not paused", r.stdout)

    def test_push_skips_adopted(self):
        self.legacy()
        self.adopt()
        r = self.fleet.run(["fleet", "push"])
        self.assertIn("myapp/a: adopted, not pushed", r.stdout)

    def test_launch_and_set_model_create_nothing(self):
        self.legacy()
        self.adopt()
        rec = self.sup.get("myapp/a")
        before = (self.windows(), self.pane())
        self.fleet.run(["fleet", "launch"])
        self.fleet.run(["fleet", "set-model", "a", "controller", "opus"])
        self.assertEqual(self.sup.get("myapp/a"), rec)
        self.assertEqual((self.windows(), self.pane()), before)
        names = self.fleet.tmux("list-windows", "-t", "=fleet", "-F", "#{window_name}").stdout.split()
        self.assertNotIn("myapp/a", names)

    def test_rebase_sees_adopted_as_running(self):
        from fleetlib import project, rebase
        self.legacy()
        self.adopt()
        p = project.load_project("myapp")
        self.assertEqual(rebase.running_track(p, "base-a"), "a")

    def test_restart_uses_track_settings_from_the_project_file(self):
        self.legacy()
        self.adopt("--restart")
        rec = self.sup.get("myapp/a")
        self.assertEqual(rec["rc"], "a")
        self.assertTrue(rec["model"])
        self.assertIn("CLAUDE_CODE_SUBAGENT_MODEL", rec["env"])


def pr(sha):
    return json.dumps([{"number": 1, "headRefName": "base-a", "isDraft": False, "mergeable": "MERGEABLE",
                        "headRefOid": sha, "state": "OPEN", "isCrossRepository": False}])


class Round2Tests(AdoptBase):
    def state_file(self, name):
        return os.path.join(self.fleet.home, ".local", "state", "fleet", name)

    def pending(self):
        return json.loads(read(self.state_file("tick.json")) or "{}").get("pending", [])

    def set_gh(self, sha):
        try:
            os.unlink(os.path.join(self.fleet.home, ".stub", "gh.replies"))
        except OSError:
            pass
        self.fleet.set_stub("gh", pr(sha))

    def test_pr_events_for_an_observed_track_are_not_enqueued(self):
        self.legacy()
        self.adopt()
        self.set_gh("aaa")
        self.fleet.run(["fleet-tick"])
        self.set_gh("bbb")
        self.fleet.run(["fleet-tick"])
        self.assertEqual(self.pending(), [])
        self.assertIn("observed: myapp/a: PR #1 new commits", read(self.state_file("tick.log")))
        self.set_gh("ccc")
        d = self.fleet.run(["fleet-tick", "--dry-run"])
        self.assertIn("myapp/a: PR #1", d.stdout)  # a dry run still shows what it would send
        self.live()
        self.fleet.run(["fleet-tick"])
        self.assertTrue(any("myapp/a: PR #1" in x for x in self.pending()), self.pending())  # no governor: stays queued

    def test_observing_helper_fails_closed(self):
        from fleetlib import supervisor
        self.assertTrue(supervisor.observing({"adopted": True}))
        self.assertTrue(supervisor.observing({"adopted": True, "observe": True}))
        self.assertFalse(supervisor.observing({"adopted": True, "observe": False}))
        self.assertFalse(supervisor.observing({"observe": True}))
        self.assertFalse(supervisor.observing(None))

    def test_legacy_adopted_record_without_observe_is_observing(self):
        self.legacy()
        self.adopt()
        recs = json.loads(read(self.paths.sessions_path()))
        for r in recs["sessions"]:
            r.pop("observe", None)
        with open(self.paths.sessions_path(), "w") as f:
            json.dump(recs, f)
        r = self.fleet.run(["fleet-say", "myapp/a", "hi"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("observing", r.stderr)
        self.assertRegex(self.fleet.run(["fleet", "status"]).stdout, r"adopted \(watch-only\)")

    def test_say_refusal_wording(self):
        self.legacy()
        self.adopt()
        r = self.fleet.run(["fleet-say", "myapp/a", "hi"])
        self.assertIn("(observing; a human can pass --adopted for a one-off message; the governor must not; best effort, `env` can bypass the check)",
                      r.stderr)

    def test_governor_cannot_use_adopted(self):
        self.legacy()
        self.adopt()
        self.assertEqual(self.fleet.tmux("new-session", "-d", "-s", "fleet", "-n", "governor",
                                         "sleep", "600").returncode, 0)
        pane = self.fleet.tmux("list-panes", "-t", "=fleet:=governor", "-F", "#{pane_id}").stdout.strip()
        env = dict(self.fleet.env, TMUX_PANE=pane)
        cmd = [os.path.join(REPO, "bin", "fleet-say"), "myapp/a", "hi", "--adopted"]
        r = subprocess.run(cmd, env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("governor", r.stderr)
        self.assertEqual(read(self.inp), "")
        env["TMUX_PANE"] = "%999"  # any other caller (a human's pane) may
        r = subprocess.run(cmd, env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_live_rejects_inapplicable_flags(self):
        self.legacy()
        self.adopt()
        for extra in (["--force"], ["--session-id", SID], ["--cwd", self.cwd], ["--tmux-target", "a:b"],
                      ["--remove"]):
            r = self.live(*extra)
            self.assertEqual(r.returncode, 1, extra)
            self.assertIn("--live", r.stderr)
        self.assertTrue(self.sup.get("myapp/a")["observe"])

    def test_remove_rejects_inapplicable_flags(self):
        self.legacy()
        self.adopt()
        r = self.fleet.run(["fleet", "adopt", "--remove", "myapp", "a", "--force"])
        self.assertEqual(r.returncode, 1)
        self.assertIsNotNone(self.sup.get("myapp/a"))

    def test_live_no_restart_clears_and_plain_live_carries_over(self):
        self.legacy()
        self.adopt("--restart")
        self.assertEqual(self.live().returncode, 0)
        self.assertTrue(self.sup.get("myapp/a")["restart"])  # carried over from the adoption
        self.assertEqual(self.live("--no-restart").returncode, 0)
        self.assertFalse(self.sup.get("myapp/a")["restart"])

    def test_live_refreshes_settings_from_the_project_file(self):
        self.legacy()
        self.adopt()
        recs = json.loads(read(self.paths.sessions_path()))
        for r in recs["sessions"]:
            r["model"] = "stale"
        with open(self.paths.sessions_path(), "w") as f:
            json.dump(recs, f)
        self.live()
        self.assertNotEqual(self.sup.get("myapp/a")["model"], "stale")

    def test_tick_state_forgets_observed_keys_of_non_observing_records(self):
        self.legacy()
        self.transcript(ASK, 5 * 60)
        self.adopt()
        self.fleet.run(["fleet-tick"])
        self.assertTrue(json.loads(read(self.state_file("tick.json")))["observed"])
        self.live()
        self.assertEqual(json.loads(read(self.state_file("tick.json")))["observed"], {})
        self.adopt("--force")
        self.fleet.run(["fleet-tick"])
        self.assertTrue(json.loads(read(self.state_file("tick.json")))["observed"])
        self.fleet.run(["fleet", "adopt", "--remove", "myapp", "a"])
        self.assertEqual(json.loads(read(self.state_file("tick.json")))["observed"], {})

    def test_launch_on_adopted_says_so(self):
        self.legacy()
        self.adopt()
        r = self.fleet.run(["fleet", "launch"])
        self.assertIn("adopted", r.stdout + r.stderr)
        self.assertTrue(self.sup.get("myapp/a")["adopted"])

    def test_set_model_on_adopted_says_so(self):
        self.legacy()
        self.adopt()
        r = self.fleet.run(["fleet", "set-model", "a", "controller", "opus"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("adopted", r.stdout)

    def test_recreated_window_is_gone_not_adopted(self):
        self.legacy()
        self.adopt("--restart")
        self.live()
        self.fleet.tmux("new-window", "-d", "-t", "=legacy:", "-n", "keep", "sleep", "600")
        self.fleet.tmux("kill-window", "-t", "=legacy:=myapp-a")
        self.fleet.tmux("new-window", "-d", "-t", "=legacy:", "-n", "myapp-a", "sleep", "600")
        before = self.windows()
        self.assertNotIn("myapp/a", self.tmux.windows())
        self.assertEqual(self.tmux.capture("myapp/a"), "")
        self.assertEqual(self.sup.sync(), ["myapp/a: SKIP (adopted window changed: re-adopt with --force)"])
        r = self.fleet.run(["fleet-say", "myapp/a", "hi"])
        self.assertEqual(r.returncode, 1)
        self.assertEqual(read(self.inp), "")
        self.assertEqual(self.windows(), before)
        self.assertIn("window changed", self.fleet.run(["fleet", "status"]).stdout)

    def test_tick_prunes_observed_keys_of_names_that_are_not_observing(self):
        self.legacy()
        self.adopt()
        self.live()
        st = json.loads(read(self.state_file("tick.json")) or "{}")
        st["observed"] = {"myapp/a:asking": 1, "myapp/gone:stalled": 1}
        with open(self.state_file("tick.json"), "w") as f:
            json.dump(st, f)
        self.fleet.run(["fleet-tick"])
        self.assertEqual(json.loads(read(self.state_file("tick.json")))["observed"], {})
