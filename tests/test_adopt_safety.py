"""fleet adopt: observe-only until cut-over, and the refusals that keep other people's windows safe."""
import os
import time

from tests.test_adopt import ASK, AdoptBase, read, wait_for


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
