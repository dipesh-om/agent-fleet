import json
import os
import subprocess
import sys
import time

import yaml

from tests.helpers import REPO, _YAML_DIR, FleetTestCase


class PoolHooksTest(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib.pool import hooks, queue
        self.hooks, self.queue = hooks, queue
        self.wt = os.path.join(self.fleet.home, "wt", "ce-o7")
        os.makedirs(self.wt)
        with open(os.path.join(queue.pool_dir(), "pool.yaml"), "w") as f:
            yaml.safe_dump({"mode": "live", "lanes": {"ce-o7": {"repos": ["wb"], "worktree": self.wt}}}, f)
        self.db = queue.open_db()

    def add(self, n, repo="wb"):
        return self.queue.upsert_task(self.db, f"CLEAN4-T{n}", "clean4", repo, f"Task {n}",
                                      "docs/plan.md", f"### Task {n}: x", [], 100 + n)

    def payload(self, **kw):
        return {"session_id": "s", "cwd": self.wt, "stop_hook_active": False, **kw}

    def test_stop_claims_and_blocks(self):
        self.add(1)
        out = self.hooks.stop_hook(self.payload(), 1000)
        self.assertEqual(out["decision"], "block")
        self.assertIn("CLEAN4-T1", out["reason"])
        self.assertIn("CLEAN4-T1: ", out["reason"])
        row = self.queue.get(self.db, "CLEAN4-T1")
        self.assertEqual((row["state"], row["owner"]), ("claimed", "ce-o7"))
        with open(os.path.join(self.wt, ".claude", "task-card.md")) as f:
            self.assertEqual(f.read(), out["reason"])

    def test_stop_with_changes_returns_findings_first(self):
        self.add(1)
        self.add(2)
        self.queue.claim(self.db, "ce-o7", ["wb"], 900)
        self.queue.set_state(self.db, "CLEAN4-T1", "changes", note=json.dumps(["fix the null check in foo()"]))
        out = self.hooks.stop_hook(self.payload(), 1000)
        self.assertEqual(out["decision"], "block")
        self.assertIn("CLEAN4-T1", out["reason"])
        self.assertIn("fix the null check", out["reason"])
        self.assertEqual(self.queue.get(self.db, "CLEAN4-T2")["state"], "todo")

    def test_stop_with_claimed_task_lets_lane_stop(self):
        self.add(1)
        self.add(2)
        self.queue.claim(self.db, "ce-o7", ["wb"], 900)
        self.assertIsNone(self.hooks.stop_hook(self.payload(), 1000))
        self.assertEqual(self.queue.get(self.db, "CLEAN4-T2")["state"], "todo")

    def test_pr_open_lane_claims_next_and_never_double_claims(self):
        self.add(1)
        self.add(2)
        self.queue.claim(self.db, "ce-o7", ["wb"], 900)
        self.queue.set_state(self.db, "CLEAN4-T1", "pr_open", pr=7)
        out = self.hooks.stop_hook(self.payload(), 1000)
        self.assertIn("CLEAN4-T2", out["reason"])
        # the push fallback claiming in the same minute gets the same task, and the hook then lets the lane stop
        self.assertEqual(self.queue.claim(self.db, "ce-o7", ["wb"], 1010)["id"], "CLEAN4-T2")
        self.assertIsNone(self.hooks.stop_hook(self.payload(), 1020))
        owned = [r["id"] for r in self.queue.held_by(self.db, "ce-o7")]
        self.assertEqual(owned, ["CLEAN4-T1", "CLEAN4-T2"])

    def test_empty_queue_lets_lane_stop(self):
        self.assertIsNone(self.hooks.stop_hook(self.payload(), 1000))
        self.assertIsNone(self.hooks.stop_hook(self.payload(cwd="/nowhere"), 1000))

    def test_loop_guard(self):
        self.add(1)
        self.add(2)
        self.queue.claim(self.db, "ce-o7", ["wb"], 900)
        self.queue.set_state(self.db, "CLEAN4-T1", "changes", note="fix it")
        first = self.hooks.stop_hook(self.payload(), 1000)
        self.assertIsNotNone(first)
        self.assertIsNone(self.hooks.stop_hook(self.payload(stop_hook_active=True), 1010))
        # without stop_hook_active the same card is still delivered
        self.assertEqual(self.hooks.stop_hook(self.payload(), 1020), first)
        # a different card is not suppressed
        self.queue.set_state(self.db, "CLEAN4-T1", "changes", note="fix something else")
        again = self.hooks.stop_hook(self.payload(stop_hook_active=True), 1030)
        self.assertIsNotNone(again)
        self.assertNotEqual(again, first)

    def test_paused_lets_lane_stop(self):
        self.add(1)
        with open(os.path.join(self.queue.pool_dir(), "paused"), "w") as f:
            f.write("1")
        self.assertIsNone(self.hooks.stop_hook(self.payload(), 1000))
        self.assertEqual(self.queue.get(self.db, "CLEAN4-T1")["state"], "todo")

    def test_card_under_1500_chars(self):
        self.add(1)
        self.queue.claim(self.db, "ce-o7", ["wb"], 900)
        for note in ("x" * 5000, json.dumps(["finding %d " % i + "y" * 400 for i in range(20)])):
            self.queue.set_state(self.db, "CLEAN4-T1", "changes", note=note)
            text = self.hooks.card(self.queue.get(self.db, "CLEAN4-T1"), {})
            self.assertLessEqual(len(text), 1500)
            self.assertIn("CLEAN4-T1: ", text)
            self.assertIn("end your turn", text)
        self.queue.set_state(self.db, "CLEAN4-T1", "claimed", title="t" * 3000)
        self.assertLessEqual(len(self.hooks.card(self.queue.get(self.db, "CLEAN4-T1"), {})), 1500)

    def test_session_start_reinjects_card(self):
        self.assertIsNone(self.hooks.session_start_hook({"source": "clear", "cwd": self.wt}))
        self.hooks.write_card(self.wt, "the card text")
        out = self.hooks.session_start_hook({"source": "compact", "cwd": self.wt})
        self.assertEqual(out, {"hookSpecificOutput": {"hookEventName": "SessionStart",
                                                      "additionalContext": "the card text"}})
        self.assertIsNone(self.hooks.session_start_hook({"source": "startup", "cwd": self.wt}))

    def test_hook_error_is_silent(self):
        for sub in ("stop", "session-start"):
            r = subprocess.run([sys.executable, os.path.join(REPO, "bin", "fleet-pool"), "hook", sub],
                               input="not json {{{", capture_output=True, text=True,
                               env={**self.fleet.env, "HOME": self.fleet.home})
            self.assertEqual(r.returncode, 0)
            self.assertEqual(r.stdout, "")
        log = os.path.join(self.queue.pool_dir(), "hooks.log")
        self.assertTrue(os.path.exists(log))
        self.assertEqual(os.stat(log).st_mode & 0o777, 0o600)

    # ---- review round 2 ----
    def test_write_card_does_not_follow_symlinks(self):
        victim = os.path.join(self.fleet.home, "victim")
        with open(victim, "w") as f:
            f.write("keep")
        os.makedirs(os.path.join(self.wt, ".claude"))
        os.symlink(victim, os.path.join(self.wt, ".claude", "task-card.md"))
        self.hooks.write_card(self.wt, "card")
        with open(victim) as f:
            self.assertEqual(f.read(), "keep")
        p = os.path.join(self.wt, ".claude", "task-card.md")
        self.assertFalse(os.path.islink(p))
        self.assertEqual(open(p).read(), "card")
        self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)

    def test_write_card_refuses_symlinked_claude_dir(self):
        other = os.path.join(self.fleet.home, "elsewhere")
        os.makedirs(other)
        os.symlink(other, os.path.join(self.wt, ".claude"))
        with self.assertRaises(OSError):
            self.hooks.write_card(self.wt, "card")
        self.assertEqual(os.listdir(other), [])

    def test_stop_still_blocks_when_card_write_or_remember_fails(self):
        from unittest import mock
        self.add(1)
        with mock.patch.object(self.hooks, "write_card", side_effect=OSError("x")), \
                mock.patch.object(self.hooks, "_remember", side_effect=OSError("y")):
            out = self.hooks.stop_hook(self.payload(), 1000)
        self.assertEqual(out["decision"], "block")
        self.assertIn("CLEAN4-T1", out["reason"])
        self.assertTrue(os.path.exists(os.path.join(self.queue.pool_dir(), "hooks.log")))

    def test_locked_db_returns_none_quickly(self):
        import sqlite3
        import time
        self.add(1)
        other = sqlite3.connect(os.path.join(self.queue.pool_dir(), "queue.db"), isolation_level=None)
        other.execute("BEGIN IMMEDIATE")
        try:
            t = time.time()
            self.assertIsNone(self.hooks.stop_hook(self.payload(), 1000))
            self.assertLess(time.time() - t, 10)
        finally:
            other.execute("ROLLBACK")
            other.close()

    def test_open_db_timeout_param(self):
        db = self.queue.open_db(timeout=2)
        self.assertEqual(db.execute("PRAGMA busy_timeout").fetchone()[0], 2000)

    def test_session_start_from_subdirectory(self):
        self.hooks.write_card(self.wt, "the card")
        sub = os.path.join(self.wt, "apps", "x")
        os.makedirs(sub)
        out = self.hooks.session_start_hook({"source": "resume", "cwd": sub})
        self.assertEqual(out["hookSpecificOutput"]["additionalContext"], "the card")

    def test_session_start_skips_a_card_whose_task_is_done(self):
        self.add(1)
        self.queue.claim(self.db, "ce-o7", ["wb"], 900)
        row = self.queue.get(self.db, "CLEAN4-T1")
        self.hooks.write_card(self.wt, self.hooks.card(row, {}))
        src = {"source": "clear", "cwd": self.wt}
        self.assertIsNotNone(self.hooks.session_start_hook(src))
        for state in ("pr_open", "merged", "dropped", "todo"):
            self.queue.set_state(self.db, "CLEAN4-T1", state)
            self.assertIsNone(self.hooks.session_start_hook(src), state)

    def test_defaults_name_no_repos_or_lanes(self):
        from fleetlib.pool import config
        self.assertEqual((config.DEFAULTS["repos"], config.DEFAULTS["lanes"]), ({}, {}))

    def test_session_start_blank_card(self):
        self.hooks.write_card(self.wt, "  \n")
        self.assertIsNone(self.hooks.session_start_hook({"source": "clear", "cwd": self.wt}))

    def test_null_note_renders_no_none(self):
        self.add(1)
        self.queue.claim(self.db, "ce-o7", ["wb"], 900)
        self.queue.set_state(self.db, "CLEAN4-T1", "changes", note="null")
        self.assertNotIn("None", self.hooks.card(self.queue.get(self.db, "CLEAN4-T1"), {}))

    def test_template_substitution_is_single_pass(self):
        self.add(1)
        self.queue.claim(self.db, "ce-o7", ["wb"], 900)
        self.queue.set_state(self.db, "CLEAN4-T1", "changes", title="see $FINDINGS and $REPO", note="real finding")
        text = self.hooks.card(self.queue.get(self.db, "CLEAN4-T1"), {})
        self.assertIn("see $FINDINGS and $REPO", text)
        self.assertEqual(text.count("real finding"), 1)

    def test_footer_kept_when_template_grows(self):
        from unittest import mock
        self.add(1)
        self.queue.claim(self.db, "ce-o7", ["wb"], 900)
        self.queue.set_state(self.db, "CLEAN4-T1", "changes", note="z" * 5000, title="t" * 900)
        tpl = self.hooks._template() + "Extra rule. " + "r" * 300 + "\nFOOTER-END\n"
        with mock.patch.object(self.hooks, "_template", return_value=tpl):
            text = self.hooks.card(self.queue.get(self.db, "CLEAN4-T1"), {})
        self.assertLessEqual(len(text), 1500)
        self.assertTrue(text.rstrip().endswith("FOOTER-END"))

    def test_hooks_json_written_atomically(self):
        self.add(1)
        self.add(2)
        self.queue.claim(self.db, "ce-o7", ["wb"], 900)
        self.queue.set_state(self.db, "CLEAN4-T1", "changes", note="n")
        self.hooks.stop_hook(self.payload(), 1000)
        d = self.queue.pool_dir()
        self.assertEqual([n for n in os.listdir(d) if n.startswith("hooks.json")], ["hooks.json"])
        self.assertEqual(os.stat(os.path.join(d, "hooks.json")).st_mode & 0o777, 0o600)

    def test_bogus_hook_subcommand_exits_zero(self):
        r = subprocess.run([sys.executable, os.path.join(REPO, "bin", "fleet-pool"), "hook", "bogus"],
                           input="", capture_output=True, text=True, env={**self.fleet.env, "HOME": self.fleet.home})
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_lane_for_sibling_prefix_and_subdir(self):
        from fleetlib.pool import config
        cfg = config.load()
        self.assertEqual(self.hooks.lane_for(cfg, self.wt), "ce-o7")
        self.assertEqual(self.hooks.lane_for(cfg, self.wt + "/sub/dir"), "ce-o7")
        self.assertIsNone(self.hooks.lane_for(cfg, self.wt + "-old"))

    def test_unicode_card_under_1500(self):
        self.add(1)
        self.queue.claim(self.db, "ce-o7", ["wb"], 900)
        self.queue.set_state(self.db, "CLEAN4-T1", "changes", title="é" * 400, note="日本語" * 2000)
        self.assertLessEqual(len(self.hooks.card(self.queue.get(self.db, "CLEAN4-T1"), {})), 1500)

    def test_card_file_mode_0600(self):
        self.hooks.write_card(self.wt, "c")
        self.assertEqual(os.stat(os.path.join(self.wt, ".claude", "task-card.md")).st_mode & 0o777, 0o600)

    def test_pr_open_only_lane_with_stop_hook_active_claims_different_card(self):
        self.add(1)
        self.add(2)
        self.queue.claim(self.db, "ce-o7", ["wb"], 900)
        self.queue.set_state(self.db, "CLEAN4-T1", "changes", note="n")
        first = self.hooks.stop_hook(self.payload(), 1000)
        self.queue.set_state(self.db, "CLEAN4-T1", "pr_open", pr=5)
        out = self.hooks.stop_hook(self.payload(stop_hook_active=True), 1010)
        self.assertIsNotNone(out)
        self.assertNotEqual(out["reason"], first["reason"])
        self.assertIn("CLEAN4-T2", out["reason"])

    def git(self, *args, cwd=None):
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@t"}
        return subprocess.run(["git", "-C", cwd or self.wt, *args], check=True, env=env, capture_output=True,
                              text=True).stdout.strip()

    def git_wt(self, upstream=True):
        """A worktree with one commit, pushed to a bare origin as its upstream (unless upstream=False)."""
        self.git("init", "-q", "-b", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "x")
        if upstream:
            bare = os.path.join(self.fleet.home, "origin.git")
            subprocess.run(["git", "init", "-q", "--bare", bare], check=True, capture_output=True)
            self.git("remote", "add", "origin", bare)
            self.git("push", "-q", "-u", "origin", "main")
        return self.git("rev-parse", "HEAD")

    def reviewed_changes(self, head):
        self.add(1)
        self.queue.claim(self.db, "ce-o7", ["wb"], 900)
        self.queue.set_state(self.db, "CLEAN4-T1", "changes", note=json.dumps(["fix it"]), head_sha=head)

    def test_changes_card_not_repeated_after_fixes_pushed(self):
        head = self.git_wt()
        self.reviewed_changes(head)
        out = self.hooks.stop_hook(self.payload(), 1000)  # still at the reviewed head: findings
        self.assertIn("fix it", out["reason"])
        self.git("commit", "-q", "--allow-empty", "-m", "fix")
        self.git("push", "-q")
        self.assertIsNone(self.hooks.stop_hook(self.payload(), 1010))  # fixes are pushed: let it stop

    def test_changes_card_still_given_when_new_commit_is_unpushed(self):
        head = self.git_wt()
        self.reviewed_changes(head)
        self.git("commit", "-q", "--allow-empty", "-m", "local only")
        self.assertIn("fix it", self.hooks.stop_hook(self.payload(), 1000)["reason"])

    def test_changes_card_still_given_when_worktree_is_on_another_branch(self):
        head = self.git_wt()
        self.reviewed_changes(head)
        self.git("checkout", "-q", "--orphan", "other")
        self.git("commit", "-q", "--allow-empty", "-m", "unrelated")
        self.git("push", "-q", "-u", "origin", "other")  # fully pushed, but not the reviewed branch
        self.assertIn("fix it", self.hooks.stop_hook(self.payload(), 1000)["reason"])

    def test_changes_card_still_given_without_an_upstream(self):
        head = self.git_wt(upstream=False)
        self.reviewed_changes(head)
        self.git("commit", "-q", "--allow-empty", "-m", "more")
        self.assertIn("fix it", self.hooks.stop_hook(self.payload(), 1000)["reason"])

    def test_hook_returns_none_when_the_tick_claimed_first(self):
        self.add(1)
        self.add(2)
        self.queue.claim(self.db, "ce-o7", ["wb"], 900)  # the push fallback got there first
        self.assertIsNone(self.hooks.stop_hook(self.payload(), 1000))
        self.assertEqual(self.queue.get(self.db, "CLEAN4-T2")["state"], "todo")
        self.assertEqual(self.queue.get(self.db, "CLEAN4-T1")["state"], "claimed")

    def _run_cli_hook(self, deadline, stop_hook, log_error=None):
        import io
        import signal
        from unittest import mock
        from fleetlib.pool import cli
        self.addCleanup(signal.signal, signal.SIGALRM, signal.SIG_DFL)
        patches = [mock.patch.object(self.hooks, "HOOK_DEADLINE_S", deadline),
                   mock.patch.object(self.hooks, "stop_hook", stop_hook),
                   mock.patch.object(sys, "stdin", io.StringIO("{}"))]
        if log_error is not None:
            patches.append(mock.patch.object(self.hooks, "log_error", log_error))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        t = time.time()
        rc = cli._hook("stop")
        return rc, time.time() - t, signal.getitimer(signal.ITIMER_REAL)[0]

    def test_cli_hook_alarm_interrupts_a_stuck_hook(self):
        rc, took, pending = self._run_cli_hook(1, lambda p, n: time.sleep(10))
        self.assertEqual(rc, 0)
        self.assertLess(took, 4)
        self.assertEqual(pending, 0)

    def test_cli_hook_alarm_during_error_logging_cannot_escape(self):
        import signal

        def failing(p, n):
            signal.setitimer(signal.ITIMER_REAL, 0.05)  # the deadline arrives just as the hook fails
            raise ValueError("boom")

        def slow_log(*a):
            time.sleep(0.4)  # the except path is still busy when the alarm would fire
        rc, took, pending = self._run_cli_hook(1, failing, slow_log)
        self.assertEqual(rc, 0)
        self.assertEqual(pending, 0)

    def test_changes_card_without_git_still_given(self):
        self.add(1)
        self.queue.claim(self.db, "ce-o7", ["wb"], 900)
        self.queue.set_state(self.db, "CLEAN4-T1", "changes", note=json.dumps(["fix it"]), head_sha="0" * 40)
        self.assertIn("fix it", self.hooks.stop_hook(self.payload(), 1000)["reason"])

    def test_shadow_mode_hooks_do_nothing(self):
        self.add(1)
        self.hooks.write_card(self.wt, "the card")
        with open(os.path.join(self.queue.pool_dir(), "pool.yaml"), "w") as f:
            yaml.safe_dump({"mode": "shadow", "lanes": {"ce-o7": {"repos": ["wb"], "worktree": self.wt}}}, f)
        self.assertIsNone(self.hooks.stop_hook(self.payload(), 1000))
        self.assertIsNone(self.hooks.session_start_hook({"source": "resume", "cwd": self.wt}))
        self.assertEqual(self.queue.get(self.db, "CLEAN4-T1")["state"], "todo")

    def test_hooks_do_nothing_unless_mode_is_exactly_live(self):
        lanes = {"ce-o7": {"repos": ["wb"], "worktree": self.wt}}
        cases = {"corrupt": "lanes: [unclosed\n", "not a mapping": "- a\n", "missing": None, "empty": "",
                 "mode absent": yaml.safe_dump({"lanes": lanes})}
        for label, mode in (("Shadow", "Shadow"), ("trailing space", "shadow "), ("dry", "dry"),
                            ("list", ["live"]), ("int", 1), ("Live", "Live")):
            cases["mode " + label] = yaml.safe_dump({"mode": mode, "lanes": lanes})
        self.add(1)
        self.hooks.write_card(self.wt, "the card")
        p = os.path.join(self.queue.pool_dir(), "pool.yaml")
        for label, text in cases.items():
            with self.subTest(label):
                if text is None:
                    os.unlink(p)
                else:
                    with open(p, "w") as f:
                        f.write(text)
                self.assertIsNone(self.hooks.stop_hook(self.payload(), 1000))
                self.assertIsNone(self.hooks.session_start_hook({"source": "resume", "cwd": self.wt}))
                self.assertEqual(self.queue.get(self.db, "CLEAN4-T1")["state"], "todo")

    def test_hook_returns_within_four_seconds_when_db_is_write_locked(self):
        import sqlite3
        import time
        self.add(1)
        other = sqlite3.connect(os.path.join(self.queue.pool_dir(), "queue.db"), isolation_level=None)
        other.execute("BEGIN IMMEDIATE")
        try:
            t = time.time()
            self.assertIsNone(self.hooks.stop_hook(self.payload(), 1000))
            self.assertLess(time.time() - t, 4)
        finally:
            other.execute("ROLLBACK")
            other.close()

    def test_hook_does_not_migrate_when_schema_is_current(self):
        from unittest import mock
        self.add(1)
        with mock.patch.object(self.queue, "ensure_schema", side_effect=AssertionError("migrated")):
            out = self.hooks.stop_hook(self.payload(), 1000)
        self.assertEqual(out["decision"], "block")

    def test_hook_without_a_queue_creates_nothing(self):
        os.unlink(os.path.join(self.queue.pool_dir(), "queue.db"))
        self.assertIsNone(self.hooks.stop_hook(self.payload(), 1000))
        self.assertFalse(os.path.exists(os.path.join(self.queue.pool_dir(), "queue.db")))

    def test_card_template_found_in_installed_layout(self):
        prefix = os.path.join(self.fleet.home, "pfx")
        env = dict(self.fleet.env, PREFIX=prefix, SKILLS_DIR=os.path.join(self.fleet.home, "skills"))
        env.pop("PYTHONPATH")
        r = subprocess.run([os.path.join(REPO, "install.sh")], env=env, capture_output=True, text=True,
                           cwd=self.fleet.home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        card = os.path.join(prefix, "share", "agent-fleet", "pool", "card.md")
        with open(card, "a") as f:
            f.write("INSTALLED-MARK\n")
        out = subprocess.run([sys.executable, "-c",
                              "from fleetlib.pool import hooks; print('INSTALLED-MARK' in hooks._template())"],
                             env=dict(env, PYTHONPATH=os.path.join(prefix, "lib", "agent-fleet") + os.pathsep + _YAML_DIR),
                             capture_output=True, text=True, cwd="/")
        self.assertEqual(out.stdout.strip(), "True", out.stderr)

    def test_card_template_found_in_checkout(self):
        with open(os.path.join(REPO, "share", "pool", "card.md")) as f:
            self.assertEqual(self.hooks._template(), f.read())

