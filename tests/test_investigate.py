import json
import os
import re
import time

from tests.gitrepo import GitRepo
from tests.helpers import FleetTestCase
from tests.test_supervisor import wait_for

YAML = """\
repo: {repo}
base: base
checks: [make test]
forbidden: [secrets/]
tracks:
  api: {{ branch: base-api, brief: briefs/api.md }}
  ui: {{ branch: base-ui, brief: briefs/ui.md }}
"""
Q = "why does the cache return stale rows for tenant b?"


class InvBase(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import config, events, investigator, paths, supervisor, tmux
        self.config, self.events, self.inv, self.paths = config, events, investigator, paths
        self.sup, self.tmux = supervisor, tmux
        self.git = GitRepo(os.path.join(self.fleet.home, "src"))
        self.repo = self.git.clone
        with open(os.path.join(self.fleet.home, ".claude.json"), "w") as f:
            json.dump({"projects": {self.repo: {"hasTrustDialogAccepted": True}}}, f)
        self.pdir = os.path.join(self.fleet.home, "fleet", "myapp")
        os.makedirs(os.path.join(self.pdir, "briefs"))
        with open(os.path.join(self.pdir, "fleet.yaml"), "w") as f:
            f.write(YAML.format(repo=self.repo))
        self.wt = os.path.join(self.repo, ".claude", "worktrees", "investigate")

    def go(self, *args):
        return self.fleet.run(["fleet", "investigate", *args])

    def rec(self):
        return self.sup.get("myapp/investigate")

    def check(self, now=None):
        return self.inv.check(self.config.load_config(), now or time.time())

    def backdate(self, secs):
        self.sup.update("myapp/investigate", {"started": time.time() - secs})


class StartTests(InvBase):
    def test_start(self):
        r = self.go("myapp", Q)
        self.assertEqual(r.returncode, 0, r.stderr)
        rec = self.rec()
        self.assertEqual((rec["kind"], rec["project"], rec["model"], rec["mode"]),
                         ("investigator", "myapp", "opus", "auto"))
        self.assertEqual(rec["cwd"], self.wt)
        self.assertIsNone(rec["effort"])
        self.assertRegex(rec["report"], r"/fleet/governor/reports/\d{4}-\d\d-\d\d-why-does-the-cache")
        self.assertIn("myapp/investigate", r.stdout)
        self.assertIn(rec["report"], r.stdout)
        self.assertTrue(os.path.isdir(self.wt))
        head = self.git.git("-C", self.wt, "rev-parse", "HEAD").stdout.strip()
        self.assertEqual(head, self.git.git("rev-parse", "origin/base").stdout.strip())
        self.assertEqual(self.git.git("-C", self.wt, "symbolic-ref", "-q", "HEAD", check=False).returncode, 1)
        self.assertTrue(wait_for(lambda: self.tmux.windows().get("myapp/investigate")))
        self.assertNotIn("investigate", self.git.git("status", "--porcelain").stdout)

    def test_brief(self):
        self.go("myapp", Q)
        rec = self.rec()
        self.assertTrue(rec["prompt"].startswith("Read and follow your brief: "))
        with open(rec["prompt"].split("brief: ", 1)[1]) as f:
            text = f.read()
        for want in (Q, rec["report"], self.wt, "myapp", "make test", "secrets/",
                     os.path.join(self.repo, ".claude", "worktrees", "api"),
                     os.path.join(self.repo, ".claude", "worktrees", "ui"),
                     "## Summary", "AT MOST 5", "DONE", "Never push"):
            self.assertIn(want, text)
        self.assertNotIn("{{", text)

    def test_model_config(self):
        os.makedirs(os.path.dirname(self.paths.config_path()))
        with open(self.paths.config_path(), "w") as f:
            f.write("models: {investigator: sonnet}\neffort: {investigator: high}\n")
        self.go("myapp", Q)
        self.assertEqual((self.rec()["model"], self.rec()["effort"]), ("sonnet", "high"))

    def test_one_at_a_time(self):
        self.go("myapp", Q)
        r = self.go("myapp", "another question")
        self.assertEqual(r.returncode, 1)
        self.assertIn("an investigation is already running: " + Q, r.stderr)
        self.assertEqual(self.rec()["question"], Q)

    def test_bad_args(self):
        for args, want in (((), "usage"), (("myapp",), "usage"), (("myapp", "  "), "question"),
                           (("nope", Q), "no such project"), (("myapp", "x" * 2001), "2000"),
                           (("--bogus",), "usage")):
            r = self.go(*args)
            self.assertEqual(r.returncode, 1, args)
            self.assertIn(want, r.stderr, args)
        self.assertIsNone(self.rec())
        self.assertFalse(os.path.exists(self.wt))

    def test_sanitised(self):
        self.go("myapp", "line one\nline two\t\x1b[31mred end")
        self.assertEqual(self.rec()["question"], "line one line two [31mred end")
        with open(self.rec()["prompt"].split("brief: ", 1)[1]) as f:
            self.assertNotRegex(f.read(), "\x1b")
        from fleetlib import investigator as inv
        self.assertEqual(inv.clean_question("a\x00b\x07 \u2028c\r\nd"), "ab c d")

    def test_untrusted(self):
        os.unlink(os.path.join(self.fleet.home, ".claude.json"))
        r = self.go("myapp", Q)
        self.assertEqual(r.returncode, 1)
        self.assertIn("fleet-trust", r.stderr)
        self.assertIsNone(self.rec())

    def test_track_clash(self):
        with open(os.path.join(self.pdir, "fleet.yaml"), "a") as f:
            f.write("  investigate: { branch: base-inv, brief: briefs/i.md }\n")
        r = self.go("myapp", Q)
        self.assertEqual(r.returncode, 1)
        self.assertIn("track named investigate", r.stderr)

    def test_slug_unique(self):
        from fleetlib import investigator as inv
        d = self.paths.governor_dir()
        a = inv.report_path("Why? It's odd / weird!! " + "z" * 100, "2026-01-02")
        self.assertEqual(os.path.dirname(a), os.path.join(d, "reports"))
        self.assertRegex(os.path.basename(a), r"^2026-01-02-why-it-s-odd-weird-z+\.md$")
        self.assertLessEqual(len(os.path.basename(a)), 60)
        os.makedirs(os.path.dirname(a))
        open(a, "w").close()
        b = inv.report_path("Why? It's odd / weird!! " + "z" * 100, "2026-01-02")
        self.assertNotEqual(a, b)
        self.assertTrue(b.endswith("-2.md"))
        self.assertRegex(os.path.basename(inv.report_path("???", "2026-01-02")), r"^2026-01-02-investigation\.md$")

    def test_stale_worktree(self):
        self.git.git("worktree", "add", "--detach", self.wt, "origin/base")
        r = self.go("myapp", Q)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_status_stop(self):
        self.assertIn("no investigation running", self.go("--status").stdout)
        self.assertIn("nothing to stop", self.go("--stop").stdout)
        self.go("myapp", Q)
        s = self.go("--status")
        self.assertEqual(s.returncode, 0)
        self.assertIn("myapp/investigate", s.stdout)
        self.assertIn(Q, s.stdout)
        self.assertIn(self.rec()["report"], s.stdout)
        wait_for(lambda: self.tmux.windows().get("myapp/investigate"))
        r = self.go("--stop")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("myapp/investigate: stopped", r.stdout)
        self.assertIsNone(self.rec())
        self.assertNotIn("myapp/investigate", self.tmux.windows())
        self.assertFalse(os.path.exists(self.wt))
        self.assertNotIn(self.wt, self.git.git("worktree", "list").stdout)
        self.assertEqual(self.go("myapp", "next one").returncode, 0)


class CheckTests(InvBase):
    def start(self, mode="1"):
        self.fleet.env["STUB_INVESTIGATE"] = mode
        r = self.go("myapp", Q)
        self.assertEqual(r.returncode, 0, r.stderr)
        return self.rec()

    def gone(self):
        self.assertIsNone(self.rec())
        self.assertNotIn("myapp/investigate", self.tmux.windows())
        self.assertFalse(os.path.exists(self.wt))

    def test_done(self):
        rec = self.start()
        wait_for(lambda: os.path.exists(rec["report"]))
        lines = self.check()
        self.assertEqual(lines, [f"myapp: investigation done: {rec['report']} — "
                                 "The cache key ignores the tenant. / Fix: add it to the key."])
        self.gone()
        self.assertTrue(os.path.exists(rec["report"]))
        self.assertEqual(self.check(), [])

    def test_running(self):
        self.start("die")
        self.backdate(10)
        self.assertEqual(self.check(), [])
        self.assertIsNotNone(self.rec())

    def test_empty_report(self):
        rec = self.start("die")
        self.backdate(10)
        os.makedirs(os.path.dirname(rec["report"]), exist_ok=True)
        open(rec["report"], "w").close()
        self.assertEqual(self.check(), [])
        self.assertIsNotNone(self.rec())
        self.gone_after_empty_done()

    def gone_after_empty_done(self):
        self.tmux.kill_window("myapp/investigate")
        self.backdate(200)
        self.assertEqual(self.check(), ["myapp: investigation ended without a report"])

    def test_no_report(self):
        self.start("die")
        wait_for(lambda: self.tmux.windows().get("myapp/investigate") is False)
        self.backdate(200)
        self.assertEqual(self.check(), ["myapp: investigation ended without a report"])
        self.gone()
        self.assertEqual(self.check(), [])

    def test_done_no_file(self):
        self.start("nofile")
        wait_for(lambda: self.inv.transcript.read(self.rec()["cwd"], self.rec()["session_id"]).last_is_final)
        self.assertEqual(self.check(), ["myapp: investigation ended without a report"])
        self.gone()

    def test_timeout(self):
        self.start("die")
        self.backdate(3601)
        self.assertEqual(self.check(), ["myapp: investigation timed out after 60 min without a report"])
        self.gone()

    def test_timeout_live(self):
        self.fleet.env.pop("STUB_INVESTIGATE", None)
        self.start("")
        wait_for(lambda: self.tmux.windows().get("myapp/investigate"))
        self.backdate(3601)
        self.assertEqual(self.check(), ["myapp: investigation timed out after 60 min without a report"])
        self.gone()

    def test_summary(self):
        s = self.inv.summary_of
        text = ("# T\n## Summary\n- one\n* two\n\n1. three\n  four  \n/five\n- six\n## Findings\nx\n")
        self.assertEqual(s(text), ["one", "two", "three", "four", "/five"])
        self.assertEqual(s("## summary\n" + "y" * 500 + "\n"), ["y" * 159 + "…"])
        self.assertEqual(s("## Summary\n\x1b[31mred\x00 ok\n"), ["[31mred ok"])
        self.assertEqual(s("no headings"), [])
        self.assertEqual(s("## Summary\nlast line no next heading"), ["last line no next heading"])

    def test_no_summary(self):
        rec = self.start("die")
        os.makedirs(os.path.dirname(rec["report"]), exist_ok=True)
        with open(rec["report"], "w") as f:
            f.write("just prose\n")
        self.assertEqual(self.check(), [f"myapp: investigation done: {rec['report']} — (no summary section)"])
        self.gone()

    def test_no_restart(self):
        self.start("die")
        wait_for(lambda: self.tmux.windows().get("myapp/investigate") is False)
        self.assertEqual(self.sup.sync(), [])
        self.tmux.kill_window("myapp/investigate")
        self.assertEqual(self.sup.sync(), [])
        self.assertNotIn("myapp/investigate", self.tmux.windows())
        self.assertIsNotNone(self.rec())

    def test_tick_event(self):
        from fleetlib import tick
        rec = self.start()
        wait_for(lambda: os.path.exists(rec["report"]))
        self.fleet.set_stub("gh", "[]")
        self.assertEqual(tick.main([]), 0)
        pending = self.events.load_state()["pending"]
        self.assertEqual(len([x for x in pending if "investigation done" in x]), 1, pending)
        self.assertIn(rec["report"], "".join(pending))
        self.gone()
        tick.main([])
        self.assertEqual(len([x for x in self.events.load_state()["pending"] if "investigation" in x]), 1)

    def test_dry_run_untouched(self):
        from fleetlib import tick
        rec = self.start()
        wait_for(lambda: os.path.exists(rec["report"]))
        tick.main(["--dry-run"])
        self.assertIsNotNone(self.rec())
        self.assertTrue(os.path.isdir(self.wt))

    def test_pause(self):
        from fleetlib import pushing
        self.start("die")
        lines = pushing.pause_all("manual")
        self.assertIn("myapp/investigate: investigation stopped (paused)", lines)
        self.gone()

    def test_status_line(self):
        self.start("die")
        r = self.fleet.run(["fleet", "status"])
        self.assertIn("investigator", r.stdout)
        self.assertIn(Q, r.stdout)
