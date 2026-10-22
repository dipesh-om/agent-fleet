import json
import os
import subprocess
import sys

import yaml

from tests.helpers import REPO, FleetTestCase


class PoolHooksTest(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib.pool import hooks, queue
        self.hooks, self.queue = hooks, queue
        self.wt = os.path.join(self.fleet.home, "wt", "ce-o7")
        os.makedirs(self.wt)
        with open(os.path.join(queue.pool_dir(), "pool.yaml"), "w") as f:
            yaml.safe_dump({"lanes": {"ce-o7": {"repos": ["wb"], "worktree": self.wt}}}, f)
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
