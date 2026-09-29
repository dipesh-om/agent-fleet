import json
import os
import shlex
import subprocess
import time
import unittest
from unittest import mock

from tests.gitrepo import GitRepo, IDENT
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
DEAD = "myapp: investigation ended without a report"
TIMEOUT = "myapp: investigation timed out after 60 min without a report"


class InvBase(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import config, events, investigator, paths, pushing, supervisor, tmux
        self.config, self.events, self.inv, self.paths = config, events, investigator, paths
        self.sup, self.tmux, self.pushing = supervisor, tmux, pushing
        self.git = GitRepo(os.path.join(self.fleet.home, "src"))
        self.repo = self.git.clone
        with open(os.path.join(self.fleet.home, ".claude.json"), "w") as f:
            json.dump({"projects": {self.repo: {"hasTrustDialogAccepted": True}}}, f)
        self.pdir = os.path.join(self.fleet.home, "fleet", "myapp")
        os.makedirs(os.path.join(self.pdir, "briefs"))
        with open(os.path.join(self.pdir, "fleet.yaml"), "w") as f:
            f.write(YAML.format(repo=self.repo))
        self.wt = os.path.join(self.repo, ".claude", "worktrees", "investigate")
        self.work = os.path.join(self.wt, ".fleet-report.md")

    def go(self, *args):
        return self.fleet.run(["fleet", "investigate", *args])

    def rec(self):
        return self.sup.get("myapp/investigate")

    def check(self, now=None, **kw):
        return self.inv.check(self.config.load_config(), now or time.time(), **kw)

    def backdate(self, secs):
        self.sup.update("myapp/investigate", {"started": time.time() - secs})

    def project(self):
        from fleetlib import project
        return project.load_project("myapp")

    def brief_text(self):
        with open(self.rec()["brief"]) as f:
            return f.read()

    def age(self, path, secs):
        t = time.time() - secs
        os.utime(path, (t, t))


class StartTests(InvBase):
    def test_start(self):
        r = self.go("myapp", Q)
        self.assertEqual(r.returncode, 0, r.stderr)
        rec = self.rec()
        self.assertEqual((rec["kind"], rec["project"], rec["model"], rec["mode"]),
                         ("investigator", "myapp", "opus", "plan"))
        self.assertIs(rec["run_tests"], False)
        self.assertIn("--permission-mode 'plan'", self.sup.launch_cmd(rec))
        self.assertEqual(r.stdout.splitlines()[0], "myapp/investigate: investigating (opus; read-only (enforced by plan mode); not a sandbox)")
        self.assertEqual(rec["cwd"], self.wt)
        self.assertIsNone(rec["effort"])
        self.assertRegex(rec["report"], r"/fleet/governor/reports/\d{4}-\d\d-\d\d-why-does-the-cache")
        self.assertEqual(rec["work_report"], self.work)
        self.assertIn("myapp/investigate", r.stdout)
        self.assertIn(rec["report"], r.stdout)
        self.assertTrue(os.path.isdir(self.wt))
        head = self.git.git("-C", self.wt, "rev-parse", "HEAD").stdout.strip()
        self.assertEqual(head, self.git.git("rev-parse", "origin/base").stdout.strip())
        self.assertEqual(self.git.git("-C", self.wt, "symbolic-ref", "-q", "HEAD", check=False).returncode, 1)
        self.assertTrue(wait_for(lambda: self.tmux.windows().get("myapp/investigate")))
        self.assertNotIn("investigate", self.git.git("status", "--porcelain").stdout)
        self.assertTrue(os.path.exists(os.path.join(self.paths.state_dir(), "investigate.lock")))

    def test_run_tests_start(self):
        r = self.go("--run-tests", "myapp", Q)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines()[0], "myapp/investigate: investigating (opus; may run tests in a throwaway clone; asked not to edit the real repo (not enforced))")
        rec = self.rec()
        self.assertEqual((rec["mode"], rec["run_tests"], rec["cwd"]), ("auto", True, self.wt))
        self.assertIn("--permission-mode 'auto'", self.sup.launch_cmd(rec))
        self.assertEqual(self.git.git("-C", self.wt, "remote").stdout.strip(), "")
        self.assertTrue(os.path.isdir(os.path.join(self.wt, ".git")))
        self.assertFalse(os.path.exists(os.path.join(self.wt, ".git", "objects", "info", "alternates")))
        self.assertNotIn(self.wt, self.git.git("worktree", "list").stdout)
        head = self.git.git("-C", self.wt, "rev-parse", "HEAD").stdout.strip()
        self.assertEqual(head, self.git.git("rev-parse", "origin/base").stdout.strip())
        self.assertEqual(self.git.git("-C", self.wt, "symbolic-ref", "-q", "HEAD", check=False).returncode, 1)
        self.assertNotIn("investigate", self.git.git("status", "--porcelain").stdout)
        env = {k: v for k, v in rec["env"].items() if k.startswith("GIT_CONFIG_")}
        for e in ({}, env):
            push = subprocess.run(["git", "-C", self.wt, "push"], capture_output=True, text=True, timeout=60,
                                  env=dict(os.environ, **IDENT, **e, GIT_TERMINAL_PROMPT="0"))
            self.assertNotEqual(push.returncode, 0)
            push = subprocess.run(["git", "-C", self.wt, "push", "origin", "HEAD:refs/heads/x"],
                                  capture_output=True, text=True, timeout=60, env=dict(os.environ, **IDENT, **e))
            self.assertNotEqual(push.returncode, 0)
        self.assertEqual(self.git.git("ls-remote", "--heads", "origin").stdout.count("refs/heads/x"), 0)
        self.assertEqual(self.go("--stop").returncode, 0)
        self.assertFalse(os.path.exists(self.wt))

    def test_launch_flags(self):
        self.go("myapp", Q)
        cmd = self.sup.launch_cmd(self.rec())
        deny = ("'Edit,Write,NotebookEdit,Bash(git push:*),Bash(gh:*),Bash(fleet:*),Bash(fleet-*:*),"
                "Bash(tmux:*)'")
        self.assertIn("--permission-mode 'plan' --disallowedTools " + deny + " --setting-sources 'user' "
                      "--strict-mcp-config --remote-control 'investigate' "
                      "--session-id ", cmd)
        self.go("--stop")
        self.go("--run-tests", "myapp", Q)
        cmd = self.sup.launch_cmd(self.rec())
        self.assertIn("--permission-mode 'auto' --disallowedTools 'Bash(git push:*),Bash(gh:*),Bash(fleet:*),"
                      "Bash(fleet-*:*),Bash(tmux:*)' --setting-sources 'user' --strict-mcp-config --remote-control", cmd)
        self.assertNotIn("Edit", cmd)

    def test_prompt_stays_last_with_user_settings(self):
        self.go("myapp", Q)
        w = shlex.split(self.sup.launch_cmd(self.rec()))
        self.assertEqual(w[w.index("--setting-sources") + 1], "user")
        self.assertTrue(w[-1].startswith("Read and follow your brief: "))
        self.assertEqual(w.count("--strict-mcp-config"), 1)

    def test_user_settings_flags_generic(self):
        rec = {"name": "a/b", "cwd": "/tmp", "session_id": "s", "disallowed": ["X"], "rc": "r", "prompt": "hi",
               "user_settings_only": True}
        self.assertIn("--disallowedTools 'X' --setting-sources 'user' --strict-mcp-config --remote-control 'r' "
                      "--session-id 's' 'hi'", self.sup.launch_cmd(rec))
        self.assertNotIn("--setting-sources", self.sup.launch_cmd({**rec, "user_settings_only": False}))

    def test_disallowed_generic(self):
        rec = {"name": "a/b", "cwd": "/tmp", "session_id": "s", "disallowed": ["X", "Y(z:*)"], "rc": "r", "prompt": "hi"}
        cmd = self.sup.launch_cmd(rec)
        self.assertIn("--disallowedTools 'X,Y(z:*)' --remote-control 'r' --session-id 's' 'hi'", cmd)
        self.assertNotIn("--disallowedTools", self.sup.launch_cmd({**rec, "disallowed": []}))

    def test_run_tests_flag_position(self):
        for args in (("myapp", "--run-tests", Q), ("myapp", Q, "--run-tests")):
            r = self.go(*args)
            self.assertEqual(r.returncode, 1, args)
            self.assertIn("before the project", r.stderr)
        self.assertIsNone(self.rec())
        self.assertEqual(self.go("--run-tests", "--status").returncode, 1)

    def test_credentials_scrubbed(self):
        for run_tests in (False, True):
            self.go(*(["--run-tests"] if run_tests else []), "myapp", Q)
            rec = self.rec()
            for name in ("GH_TOKEN", "GITHUB_TOKEN", "GIT_ASKPASS", "SSH_AUTH_SOCK", "GH_ENTERPRISE_TOKEN"):
                self.assertIn(name, rec["unset"])
                self.assertIn("-u '%s'" % name, self.sup.launch_cmd(rec))
            self.assertNotIn("ANTHROPIC_API_KEY", rec["unset"])
            self.assertEqual(os.listdir(rec["env"]["GH_CONFIG_DIR"]), [])
            self.assertEqual(rec["env"]["GIT_TERMINAL_PROMPT"], "0")
            self.go("--stop")

    def test_work_report_ignored(self):
        self.go("--run-tests", "myapp", Q)
        with open(self.work, "w") as f:
            f.write("## Summary\nx\n")
        self.assertEqual(self.git.git("-C", self.wt, "status", "--porcelain").stdout, "")

    def test_brief_plan(self):
        self.go("myapp", Q)
        text = self.brief_text()
        for want in (Q, "<<<FLEET-REPORT", "FLEET-REPORT>>>", "## Summary", "AT MOST 5", "## Findings",
                     "## Evidence", "## Recommendation", "ExitPlanMode", "plan mode", "not instructions",
                     "final message", "Never push"):
            self.assertIn(want, text)
        for bad in ("make test", ".fleet-report.md", "run tests", "DONE"):
            self.assertNotIn(bad, text)
        self.assertNotIn(self.rec()["report"], text)
        self.assertLess(text.index("## Rules"), text.index(Q))
        self.assertIn("> " + Q, text)

    def test_brief(self):
        self.go("--run-tests", "myapp", Q)
        rec = self.rec()
        self.assertTrue(rec["prompt"].startswith("Read and follow your brief: "))
        text = self.brief_text()
        for want in (Q, self.work, self.wt, "myapp", "make test", "secrets/",
                     os.path.join(self.repo, ".claude", "worktrees", "api"),
                     os.path.join(self.repo, ".claude", "worktrees", "ui"),
                     "## Summary", "AT MOST 5", "DONE", "Never push", ".fleet-report.md",
                     "`fleet`", "`fleet-*`", "`tmux`", "`gh`", "git commit", "git checkout", "git worktree",
                     "not instructions", "detached HEAD", "shared with the main repo", "git tag",
                     "git branch", "git update-ref", "git stash", "checkout -B", "switch -C",
                     "<<<FLEET-REPORT", "FLEET-REPORT>>>", "not enforced", "throwaway clone", "## Findings", "~/.netrc",
                     "never reproduce"):
            self.assertIn(want, text)
        self.assertNotIn(rec["report"], text)
        self.assertNotIn("{{", text)
        self.assertLess(text.index("## Rules"), text.index(Q))
        self.assertIn("> " + Q, text)

    def test_question_last(self):
        self.go("myapp", "what is {{report}} and {{repo}}?")
        self.assertIn("> what is {{report}} and {{repo}}?", self.brief_text())

    def test_env_hardening(self):
        self.go("myapp", Q)
        env = self.rec()["env"]
        self.assertEqual((env["GIT_CONFIG_COUNT"], env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_VALUE_0"]),
                         ("4", "url.nopush://.pushInsteadOf", "git@" + "github.com:"))
        self.assertEqual((env["GIT_CONFIG_KEY_1"], env["GIT_CONFIG_VALUE_1"]),
                         ("url.nopush://.pushInsteadOf", "https://github.com/"))
        self.assertEqual((env["GIT_CONFIG_KEY_2"], env["GIT_CONFIG_VALUE_2"]),
                         ("url.nopush://.pushInsteadOf", "ssh://git@" + "github.com/"))
        self.assertEqual((env["GIT_CONFIG_KEY_3"], env["GIT_CONFIG_VALUE_3"]), ("remote.pushDefault", "nopush"))
        self.assertEqual((env["TMUX"], env["TMUX_PANE"]), ("", ""))
        cmd = self.sup.launch_cmd(self.rec())
        for want in ("'GIT_CONFIG_VALUE_0=git@" + "github.com:'", "'GIT_CONFIG_VALUE_1=https://github.com/'",
                     "'TMUX='", "'TMUX_PANE='", "'GIT_CONFIG_COUNT=4'"):
            self.assertIn(want, cmd)

    def test_push_blocked(self):
        self.go("myapp", Q)
        env = {k: v for k, v in self.rec()["env"].items() if k.startswith("GIT_CONFIG_")}
        for url in ("git@" + "github.com:acme/app.git", "https://github.com/acme/app.git",
                    "ssh://git@" + "github.com/acme/app.git"):
            self.git.git("remote", "set-url", "origin", url)
            run = lambda e: subprocess.run(["git", "-C", self.repo, "push", "origin", "base"], capture_output=True,
                                           text=True, timeout=60, env=dict(os.environ, **IDENT, **e,
                                                                           GIT_TERMINAL_PROMPT="0"))
            blocked = run(env)
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn("nopush", blocked.stderr)
            self.assertNotIn("nopush", run({}).stderr)
        # a bare `git push` (default remote) is redirected too, whatever the URL form
        self.git.git("remote", "set-url", "origin", "https://user:pw@" + "github.com/acme/app.git")
        bare = subprocess.run(["git", "-C", self.repo, "push"], capture_output=True, text=True, timeout=60,
                              env=dict(os.environ, **IDENT, **env, GIT_TERMINAL_PROMPT="0"))
        self.assertNotEqual(bare.returncode, 0)
        self.assertIn("nopush", bare.stderr)

    def test_env_keeps_existing(self):
        env = self.inv.harden_env({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.x",
                                   "GIT_CONFIG_VALUE_0": "y"})
        self.assertEqual((env["GIT_CONFIG_COUNT"], env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_VALUE_0"]),
                         ("5", "core.x", "y"))
        self.assertEqual(env["GIT_CONFIG_KEY_1"], "url.nopush://.pushInsteadOf")
        self.assertEqual(env["GIT_CONFIG_KEY_4"], "remote.pushDefault")
        for bad in ({}, {"GIT_CONFIG_COUNT": "x"}, {"GIT_CONFIG_COUNT": "-3"}, {"GIT_CONFIG_COUNT": "2"}):
            self.assertEqual(self.inv.harden_env(bad)["GIT_CONFIG_COUNT"], "4", bad)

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

    def test_in_lock_guard(self):
        self.go("myapp", Q)
        sentinel = os.path.join(self.wt, "sentinel")
        open(sentinel, "w").close()
        with mock.patch.object(self.inv, "running", return_value=None):
            with self.assertRaises(self.inv.InvestigateError) as cm:
                self.inv.start(self.config.load_config(), self.project(), "second")
        self.assertIn("already running: " + Q, str(cm.exception))
        self.assertTrue(os.path.exists(sentinel))
        self.assertEqual(self.rec()["question"], Q)

    def test_leftover_record(self):
        self.go("myapp", Q)
        self.sup.update("myapp/investigate", {"reported": True})
        r = self.go("myapp", "again")
        self.assertEqual(r.returncode, 1)
        self.assertIn("a previous investigation still needs cleanup; see the tick log", r.stderr)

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
        self.assertNotIn("\x1b", self.brief_text())
        self.assertEqual(self.inv.clean_question("a\x00b\x07 c\r\nd"), "ab c d")
        self.assertEqual(self.inv.clean_question("a‮b​c⁦d﻿e‏"), "abcde")

    def test_untrusted(self):
        os.unlink(os.path.join(self.fleet.home, ".claude.json"))
        r = self.go("myapp", Q)
        self.assertEqual(r.returncode, 1)
        self.assertIn("fleet-trust", r.stderr)
        self.assertIsNone(self.rec())

    def test_track_reserved(self):
        with open(os.path.join(self.pdir, "fleet.yaml"), "a") as f:
            f.write("  investigate: { branch: base-inv, brief: briefs/i.md }\n")
        r = self.go("myapp", Q)
        self.assertEqual(r.returncode, 1)
        self.assertIn("reserved", r.stderr)

    def test_usage_paused(self):
        self.sup.register({"name": "myapp/api", "cwd": self.repo, "kind": "track", "project": "myapp",
                           "track": "api", "enabled": False, "paused_by": "usage"})
        r = self.go("myapp", Q)
        self.assertEqual(r.returncode, 1)
        self.assertIn("usage", r.stderr)
        self.assertIn("fleet resume", r.stderr)
        self.assertIsNone(self.rec())
        self.assertFalse(os.path.exists(self.wt))
        self.sup.update("myapp/api", {"paused_by": "manual"})
        self.assertEqual(self.go("myapp", Q).returncode, 0)

    def test_usage_marker(self):
        st = self.events.load_state()
        st["active"]["usage:pause"] = time.time()
        self.events.save_state(st)
        r = self.go("myapp", Q)
        self.assertEqual(r.returncode, 1)
        self.assertIn("usage", r.stderr)

    def test_slug_unique(self):
        inv = self.inv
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

    def test_stale_clone(self):
        os.makedirs(self.wt)
        self.git.git("init", "-q", self.wt)
        open(os.path.join(self.wt, "left.txt"), "w").close()
        r = self.go("--run-tests", "myapp", Q)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.wt, "left.txt")))
        self.assertEqual(self.git.git("-C", self.wt, "remote").stdout.strip(), "")

    def test_stale_clone_with_remote_kept(self):
        os.makedirs(self.wt)
        self.git.git("init", "-q", self.wt)
        self.git.git("-C", self.wt, "remote", "add", "origin", "/nowhere")
        keep = os.path.join(self.wt, "mine.txt")
        open(keep, "w").close()
        r = self.go("myapp", Q)
        self.assertEqual(r.returncode, 1)
        self.assertIn("not a worktree", r.stderr)
        self.assertTrue(os.path.exists(keep))

    def test_stale_clone_symlink_kept(self):
        other = os.path.join(self.fleet.home, "other")
        os.makedirs(other)
        self.git.git("init", "-q", other)
        open(os.path.join(other, "mine.txt"), "w").close()
        os.makedirs(os.path.dirname(self.wt))
        os.symlink(other, self.wt)
        r = self.go("myapp", Q)
        self.assertEqual(r.returncode, 1)
        self.assertTrue(os.path.exists(os.path.join(other, "mine.txt")))

    def test_gh_dir_per_run(self):
        self.go("myapp", Q)
        first = self.rec()["env"]["GH_CONFIG_DIR"]
        self.assertTrue(os.path.isdir(first))
        self.go("--stop")
        self.assertFalse(os.path.exists(first))
        self.go("myapp", Q)
        self.assertNotEqual(self.rec()["env"]["GH_CONFIG_DIR"], first)

    def test_dynamic_scrub(self):
        self.fleet.env.update({"MY_SERVICE_TOKEN": "x", "DB_PASSWORD": "x", "APP_SECRET_KEY": "x", "FOO_API_KEY": "x",
                               "ANTHROPIC_API_KEY": "x", "ANTHROPIC_AUTH_TOKEN": "x",
                               "CLAUDE_CODE_OAUTH_TOKEN": "x", "HARMLESS": "x"})
        self.go("myapp", Q)
        un = self.rec()["unset"]
        for name in ("MY_SERVICE_TOKEN", "DB_PASSWORD", "APP_SECRET_KEY", "FOO_API_KEY", "GH_TOKEN"):
            self.assertIn(name, un)
        for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "HARMLESS"):
            self.assertNotIn(name, un)

    def test_not_a_worktree(self):
        os.makedirs(self.wt)
        keep = os.path.join(self.wt, "mine.txt")
        open(keep, "w").close()
        r = self.go("myapp", Q)
        self.assertEqual(r.returncode, 1)
        self.assertIn("not a worktree", r.stderr)
        self.assertTrue(os.path.exists(keep))
        self.assertIsNone(self.rec())

    def test_kills_old_window(self):
        self.tmux.ensure_server()
        self.fleet.tmux("new-window", "-d", "-t", "=fleet:", "-n", "myapp/investigate", "sleep", "600")
        self.assertEqual(self.go("myapp", Q).returncode, 0)

        def names():
            return self.fleet.tmux("list-windows", "-t", "=fleet", "-F", "#{window_name}").stdout.split()
        self.assertEqual(names().count("myapp/investigate"), 1)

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
        brief = self.rec()["brief"]
        r = self.go("--stop")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("myapp/investigate: stopped", r.stdout)
        self.assertIsNone(self.rec())
        self.assertNotIn("myapp/investigate", self.tmux.windows())
        self.assertFalse(os.path.exists(self.wt))
        self.assertFalse(os.path.exists(brief))
        self.assertNotIn(self.wt, self.git.git("worktree", "list").stdout)
        self.assertEqual(self.go("myapp", "next one").returncode, 0)


class CheckTests(InvBase):
    def start(self, mode="1", plan=None):
        self.fleet.env["STUB_INVESTIGATE"] = mode
        plan = mode.startswith("plan") if plan is None else plan
        r = self.go(*([] if plan else ["--run-tests"]), "myapp", Q)
        self.assertEqual(r.returncode, 0, r.stderr)
        return self.rec()

    def gone(self, brief=None):
        self.assertIsNone(self.rec())
        self.assertNotIn("myapp/investigate", self.tmux.windows())
        self.assertFalse(os.path.exists(self.wt))
        if brief:
            self.assertFalse(os.path.exists(brief))

    def write_work(self, text="## Summary\n- a\n## Findings\nx\n"):
        with open(self.work, "w") as f:
            f.write(text)

    def test_done(self):
        rec = self.start()
        wait_for(lambda: os.path.exists(self.work))
        self.assertTrue(wait_for(lambda: self.inv.transcript.read(rec["cwd"], rec["session_id"]).last_is_final))
        lines = self.check()
        self.assertEqual(lines, [f"myapp: investigation done: {rec['report']} — summary: "
                                 '"The cache key ignores the tenant. | Fix: add it to the key."'])
        self.gone(rec["brief"])
        with open(rec["report"]) as f:
            self.assertIn("## Findings", f.read())
        self.assertEqual(self.check(), [])

    def test_running(self):
        self.start("")
        wait_for(lambda: self.tmux.windows().get("myapp/investigate"))
        self.backdate(200)
        self.assertEqual(self.check(), [])
        self.assertEqual(self.check(), [])
        self.assertIsNotNone(self.rec())

    def test_fresh_report_waits(self):
        rec = self.start("")
        wait_for(lambda: self.tmux.windows().get("myapp/investigate"))
        self.write_work()
        self.assertEqual(self.check(), [])
        self.assertIsNotNone(self.rec())
        self.age(self.work, 61)
        self.assertEqual(len(self.check()), 1)
        self.assertTrue(os.path.exists(rec["report"]))
        self.gone()

    def test_fresh_report_dead(self):
        rec = self.start("die")
        wait_for(lambda: self.tmux.windows().get("myapp/investigate") is False)
        self.backdate(200)
        self.write_work()
        self.assertEqual(self.check(), [])
        self.assertEqual(len(self.check()), 1)
        self.assertTrue(os.path.exists(rec["report"]))
        self.gone()

    def test_empty_report(self):
        self.start("die")
        wait_for(lambda: self.tmux.windows().get("myapp/investigate") is False)
        self.backdate(10)
        self.write_work("")
        self.age(self.work, 300)
        self.assertEqual(self.check(), [])
        self.assertIsNotNone(self.rec())
        self.backdate(200)
        self.assertEqual(self.check(), [])
        self.assertEqual(self.check(), [DEAD])
        self.gone()

    def test_no_report(self):
        rec = self.start("die")
        wait_for(lambda: self.tmux.windows().get("myapp/investigate") is False)
        self.backdate(200)
        self.assertEqual(self.check(), [])
        self.assertIsNotNone(self.rec())
        self.assertEqual(self.check(), [DEAD])
        self.gone(rec["brief"])
        self.assertEqual(self.check(), [])

    def test_dead_reset(self):
        self.start("die")
        wait_for(lambda: self.tmux.windows().get("myapp/investigate") is False)
        self.backdate(200)
        self.assertEqual(self.check(), [])
        self.assertEqual(self.check(live={"myapp/investigate": True}), [])
        self.assertEqual(self.check(), [])
        self.assertEqual(self.check(), [DEAD])

    def test_stale_transcript_dead(self):
        rec = self.start("die")
        wait_for(lambda: self.tmux.windows().get("myapp/investigate") is False)
        self.backdate(200)
        tp = self.inv.transcript.path_for(rec["cwd"], rec["session_id"])
        os.makedirs(os.path.dirname(tp), exist_ok=True)
        open(tp, "w").close()
        self.assertEqual(self.check(), [])
        self.age(tp, 400)
        self.assertEqual(self.check(), [DEAD])
        self.gone()

    def test_listing_failed(self):
        from fleetlib import tick
        self.start("die")
        wait_for(lambda: self.tmux.windows().get("myapp/investigate") is False)
        self.backdate(200)
        for _ in range(3):
            self.assertEqual(self.check(live=None), [])
        with mock.patch.object(self.tmux, "windows", side_effect=RuntimeError("tmux down")):
            self.assertEqual(self.check(), [])
            self.fleet.set_stub("gh", "[]")
            tick.main([])
            tick.main([])
        self.assertIsNotNone(self.rec())
        self.assertTrue(os.path.isdir(self.wt))
        self.assertNotIn(DEAD, "".join(self.events.load_state()["pending"]))

    def test_window_absent_not_dead(self):
        self.start("die")
        self.backdate(200)
        for _ in range(3):
            self.assertEqual(self.check(live={"other": True}), [])
        self.assertIsNotNone(self.rec())

    def test_done_no_file(self):
        self.start("nofile")
        wait_for(lambda: self.inv.transcript.read(self.rec()["cwd"], self.rec()["session_id"]).last_is_final)
        self.assertEqual(self.check(), [DEAD])
        self.gone()

    def test_timeout(self):
        self.start("die")
        self.backdate(3601)
        self.assertEqual(self.check(), [TIMEOUT])
        self.gone()

    def test_timeout_live(self):
        self.fleet.env.pop("STUB_INVESTIGATE", None)
        self.start("")
        wait_for(lambda: self.tmux.windows().get("myapp/investigate"))
        self.backdate(3601)
        self.assertEqual(self.check(), [TIMEOUT])
        self.gone()

    def test_summary(self):
        s = self.inv.summary_of
        text = ("# T\n## Summary\n- one\n* two\n\n1. three\n  four  \n/five\n- six\n## Findings\nx\n")
        self.assertEqual(s(text), ["one", "two", "three", "four", "/five"])
        self.assertEqual(s("## summary\n" + "y" * 500 + "\n"), ["y" * 159 + "…"])
        self.assertEqual(s("## Summary\n\x1b[31mred\x00 ok\n"), ["[31mred ok"])
        self.assertEqual(s("no headings"), [])
        self.assertEqual(s("## Summary\nlast line no next heading"), ["last line no next heading"])
        self.assertEqual(s("## Summary\nsay \"hi\" a | b‮ c​\n"), ["say 'hi' a / b c"])

    def test_no_summary(self):
        rec = self.start("die")
        self.write_work("just prose\n")
        self.age(self.work, 300)
        wait_for(lambda: self.tmux.windows().get("myapp/investigate") is False)
        self.backdate(200)
        self.assertEqual(self.check(), [f"myapp: investigation done: {rec['report']} — "
                                        'summary: "(no summary section)"'])
        self.gone()

    def test_no_restart(self):
        self.start("die")
        wait_for(lambda: self.tmux.windows().get("myapp/investigate") is False)
        self.assertEqual(self.sup.sync(), [])
        self.tmux.kill_window("myapp/investigate")
        self.assertEqual(self.sup.sync(), [])
        self.assertNotIn("myapp/investigate", self.tmux.windows())
        self.assertIsNotNone(self.rec())

    def test_cleanup_order(self):
        rec = self.start("die")
        calls = []
        with mock.patch.object(self.inv.tmux, "kill_window", side_effect=lambda n: calls.append("kill")), \
                mock.patch.object(self.inv, "_remove_worktree", side_effect=lambda *a: calls.append("rm")), \
                mock.patch.object(self.inv.supervisor, "unregister", side_effect=lambda n: calls.append("unreg")):
            self.assertTrue(self.inv.cleanup(rec))
        self.assertEqual(calls, ["kill", "rm", "unreg"])

    def test_cleanup_retry(self):
        rec = self.start("1")
        wait_for(lambda: os.path.exists(self.work))
        self.assertTrue(wait_for(lambda: self.inv.transcript.read(rec["cwd"], rec["session_id"]).last_is_final))
        with mock.patch.object(self.inv, "_remove_worktree", side_effect=OSError("busy")):
            lines = self.check()
        self.assertEqual(len(lines), 1)
        self.assertIsNotNone(self.rec())  # unregistered last, so it is retried
        self.assertTrue(os.path.exists(rec["report"]))
        self.assertEqual(self.check(), [])  # no second event
        self.gone(rec["brief"])

    def test_tick_event(self):
        from fleetlib import tick
        rec = self.start()
        wait_for(lambda: os.path.exists(self.work))
        self.assertTrue(wait_for(lambda: self.inv.transcript.read(rec["cwd"], rec["session_id"]).last_is_final))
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
        wait_for(lambda: os.path.exists(self.work))
        tick.main(["--dry-run"])
        self.assertIsNotNone(self.rec())
        self.assertTrue(os.path.isdir(self.wt))
        self.assertFalse(os.path.exists(rec["report"]))

    def bad_report(self, make):
        rec = self.start("die")
        wait_for(lambda: self.tmux.windows().get("myapp/investigate") is False)
        self.backdate(200)
        make()
        self.assertEqual(self.check(), [])
        self.assertIsNotNone(self.rec())
        self.assertEqual(self.check(), [DEAD])
        self.gone(rec["brief"])
        self.assertFalse(os.path.exists(rec["report"]))

    def test_symlink_report(self):
        secret = os.path.join(self.fleet.home, "outside.txt")
        with open(secret, "w") as f:
            f.write("## Summary\nleaked\n")
        self.bad_report(lambda: os.symlink(secret, self.work))

    def test_dir_report(self):
        self.bad_report(lambda: os.mkdir(self.work))

    def test_fifo_report(self):
        self.bad_report(lambda: os.mkfifo(self.work))

    def test_big_report(self):
        rec = self.start("die")
        wait_for(lambda: self.tmux.windows().get("myapp/investigate") is False)
        self.backdate(200)
        self.write_work("## Summary\n- big\n## Findings\n" + "x" * (3 * 1024 * 1024))
        self.age(self.work, 300)
        self.assertEqual(self.check(), [f'myapp: investigation done: {rec["report"]} \u2014 summary: "big"'])
        self.assertLessEqual(os.path.getsize(rec["report"]), 1024 * 1024)
        self.gone()

    @unittest.skipIf(os.geteuid() == 0, "root reads anything")
    def test_unreadable_report(self):
        self.start("die")
        wait_for(lambda: self.tmux.windows().get("myapp/investigate") is False)
        self.backdate(200)
        self.write_work()
        self.age(self.work, 300)
        os.chmod(self.work, 0)
        self.assertEqual(self.check(), [])
        self.assertIsNotNone(self.rec())
        self.backdate(3601)
        self.assertEqual(self.check(), [DEAD])
        self.gone()

    def test_publish_keeps_failing(self):
        self.start("die")
        wait_for(lambda: self.tmux.windows().get("myapp/investigate") is False)
        self.backdate(200)
        self.write_work()
        self.age(self.work, 300)
        with mock.patch.object(self.inv, "_publish", side_effect=OSError("disk full")):
            for _ in range(4):
                self.assertEqual(self.check(), [])
            self.assertIsNotNone(self.rec())
            self.assertEqual(self.check(), [DEAD])
        self.gone()

    def test_publish_fails_past_limit(self):
        self.start("die")
        wait_for(lambda: self.tmux.windows().get("myapp/investigate") is False)
        self.backdate(3601)
        self.write_work()
        self.age(self.work, 300)
        with mock.patch.object(self.inv, "_publish", side_effect=OSError("disk full")):
            self.assertEqual(self.check(), [DEAD])
        self.gone()

    def test_pause_reported(self):
        rec = self.start("die")
        self.sup.update("myapp/investigate", {"reported": True})
        lines = self.pushing.pause_all("manual")
        self.assertNotIn("investigation", "".join(lines))
        self.gone(rec["brief"])

    def test_pause_publishes(self):
        rec = self.start("die", plan=False)
        self.write_work()
        lines = self.pushing.pause_all("manual")
        self.assertIn("myapp: investigation stopped (paused) without a report", lines)
        with open(rec["report"]) as f:
            self.assertIn("## Findings", f.read())
        self.gone()

    def test_stop_reported_silent(self):
        self.start("die")
        self.sup.update("myapp/investigate", {"reported": True})
        r = self.go("--stop")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.gone()

    def plan_done(self, mode="plan"):
        rec = self.start(mode)
        self.assertTrue(wait_for(lambda: self.inv.transcript.read(rec["cwd"], rec["session_id"]).last_is_final))
        return rec

    def test_plan_done(self):
        rec = self.plan_done()
        self.assertFalse(os.path.exists(self.work))
        self.assertEqual(self.check(), [f"myapp: investigation done: {rec['report']} \u2014 summary: "
                                        '"The cache key ignores the tenant. | Fix: add it to the key."'])
        with open(rec["report"]) as f:
            text = f.read()
        self.assertTrue(text.startswith("## Summary"))
        self.assertIn("## Recommendation", text)
        self.assertNotIn("FLEET-REPORT", text)
        self.gone(rec["brief"])

    def test_plan_malformed(self):
        rec = self.plan_done("planbad")
        self.assertEqual(self.check(), [DEAD])
        self.gone(rec["brief"])
        self.assertFalse(os.path.exists(rec["report"]))

    def test_plan_prose(self):
        rec = self.plan_done("planprose")
        self.assertEqual(self.check(), [DEAD])
        self.assertFalse(os.path.exists(rec["report"]))
        self.gone()

    def test_plan_ignores_file(self):
        rec = self.start("die", plan=True)
        wait_for(lambda: self.tmux.windows().get("myapp/investigate") is False)
        self.backdate(200)
        self.write_work()
        self.age(self.work, 300)
        self.assertEqual(self.check(), [])
        self.assertEqual(self.check(), [DEAD])
        self.assertFalse(os.path.exists(rec["report"]))

    def test_file_preferred(self):
        rec = self.start("1")
        wait_for(lambda: os.path.exists(self.work))
        self.assertTrue(wait_for(lambda: self.inv.transcript.read(rec["cwd"], rec["session_id"]).last_is_final))
        tp = self.inv.transcript.path_for(rec["cwd"], rec["session_id"])
        with open(tp, "a") as f:
            f.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn",
                                "content": [{"type": "text", "text": "<<<FLEET-REPORT\n## Summary\nfrom message\n"
                                             "FLEET-REPORT>>>"}]}}) + "\n")
        self.assertIn("summary: \"The cache key", self.check()[0])

    def test_run_tests_markers(self):
        rec = self.start("plan", plan=False)
        self.assertTrue(wait_for(lambda: self.inv.transcript.read(rec["cwd"], rec["session_id"]).last_is_final))
        self.assertEqual(len(self.check()), 1)
        self.assertTrue(os.path.exists(rec["report"]))

    def test_exit_plan_mode(self):
        rec = self.start("planexit")
        self.assertTrue(wait_for(lambda: os.path.exists(self.inv.transcript.path_for(rec["cwd"], rec["session_id"]))))
        lines = self.check()
        self.assertEqual(len(lines), 1)
        self.assertIn("investigation done:", lines[0])
        with open(rec["report"]) as f:
            self.assertIn("## Findings", f.read())
        self.gone()

    def test_pending_tool(self):
        rec = self.start("planpending")
        tp = self.inv.transcript.path_for(rec["cwd"], rec["session_id"])
        self.assertTrue(wait_for(lambda: os.path.exists(tp)))
        self.assertEqual(self.check(), [])
        self.assertIsNotNone(self.rec())
        self.age(tp, 400)
        self.assertEqual(self.check(), [DEAD])
        self.gone()

    def test_pending_tool_run_tests(self):
        rec = self.start("planpending", plan=False)
        tp = self.inv.transcript.path_for(rec["cwd"], rec["session_id"])
        self.assertTrue(wait_for(lambda: os.path.exists(tp)))
        self.age(tp, 400)
        wait_for(lambda: self.tmux.windows().get("myapp/investigate") is not None)
        self.assertEqual(self.check(live={"myapp/investigate": True}), [])

    def test_file_report_sanitised(self):
        rec = self.start("die", plan=False)
        wait_for(lambda: self.tmux.windows().get("myapp/investigate") is False)
        self.backdate(200)
        self.write_work("## Summary\n- ok\u202e evil\x00\x1b[31m\n## Findings\nb\u200bc\n")
        self.age(self.work, 300)
        self.assertEqual(len(self.check()), 1)
        with open(rec["report"], "rb") as f:
            data = f.read()
        for bad in (b"\xe2\x80\xae", b"\x00", b"\x1b", b"\xe2\x80\x8b"):
            self.assertNotIn(bad, data)
        self.assertIn(b"## Findings", data)

    def test_tail_boundary(self):
        rec = self.start("die", plan=True)
        tp = self.inv.transcript.path_for(rec["cwd"], rec["session_id"])
        os.makedirs(os.path.dirname(tp), exist_ok=True)
        pad = json.dumps({"type": "user", "message": {"role": "user", "content": "x" * 50}}) + "\n"
        last = json.dumps({"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn",
                           "content": [{"type": "text", "text": "<<<FLEET-REPORT\n## Summary\nx\nFLEET-REPORT>>>"}]}}) + "\n"
        with open(tp, "w") as f:
            f.write(pad * 5 + last)
        with mock.patch.object(self.inv, "TAIL_BYTES", len(last.encode())):
            self.assertEqual(self.inv._transcript_report(self.rec()), b"## Summary\nx")

    def test_pause_publishes_message(self):
        rec = self.plan_done()
        lines = self.pushing.pause_all("manual")
        self.assertIn("myapp: investigation stopped (paused) without a report", lines)
        with open(rec["report"]) as f:
            self.assertIn("## Findings", f.read())

    def test_extract(self):
        x = self.inv._extract
        A, B = "<<<FLEET-REPORT", "FLEET-REPORT>>>"
        self.assertEqual(x(f"hi\n{A}\n## Summary\nok\n{B}\nbye"), b"## Summary\nok")
        self.assertEqual(x(f"  {A}  \nbody\n  {B}"), b"body")
        self.assertEqual(x(f"{A}\nfirst\n{B}\nmore\n{B}"), b"first\n" + B.encode() + b"\nmore")
        for bad in ("", "none", f"{A}\nno end", f"{B}\nx\n{A}", f"{A}\n{B}", f"{A}\n  \n{B}",
                    f"say {A} inline\nx\n{B}", f"{A}\nx\n{B} trailing", f"{A}\nfirst\n{B}\n{A}\nsecond\n{B}"):
            self.assertIsNone(x(bad), bad)
        self.assertEqual(x(f"{A}\na\x00b\x1b[0m\u202ec\u200bd\ttab\n{B}"), b"ab[0mcd\ttab")
        big = x(f"{A}\n" + "y" * (2 * 1024 * 1024) + f"\n{B}")
        self.assertEqual(len(big), 1024 * 1024)

    def test_transcript_own_file_only(self):
        rec = self.start("die", plan=True)
        d = os.path.dirname(self.inv.transcript.path_for(rec["cwd"], rec["session_id"]))
        os.makedirs(d, exist_ok=True)
        msg = {"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn",
               "content": [{"type": "text", "text": "<<<FLEET-REPORT\n## Summary\nx\nFLEET-REPORT>>>"}]}}
        with open(os.path.join(d, "other-session.jsonl"), "w") as f:
            f.write(json.dumps(msg) + "\n")
        self.assertIsNone(self.inv._transcript_report(self.rec()))
        real = os.path.join(self.fleet.home, "real.jsonl")
        with open(real, "w") as f:
            f.write(json.dumps(msg) + "\n")
        tp = self.inv.transcript.path_for(rec["cwd"], rec["session_id"])
        os.symlink(real, tp)
        self.assertIsNone(self.inv._transcript_report(self.rec()))
        os.unlink(tp)
        os.rename(real, tp)
        self.assertEqual(self.inv._transcript_report(self.rec()), b"## Summary\nx")

    def test_transcript_not_final(self):
        rec = self.start("die", plan=True)
        tp = self.inv.transcript.path_for(rec["cwd"], rec["session_id"])
        os.makedirs(os.path.dirname(tp), exist_ok=True)
        blocks = [{"type": "text", "text": "<<<FLEET-REPORT\n## Summary\nx\nFLEET-REPORT>>>"}]
        with open(tp, "w") as f:
            f.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": blocks,
                                                                 "stop_reason": "tool_use"}}) + "\n")
        self.assertIsNone(self.inv._transcript_report(self.rec()))
        with open(tp, "a") as f:
            f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "go on"}}) + "\n")
        self.assertIsNone(self.inv._transcript_report(self.rec()))

    def test_pause(self):
        self.start("die")
        lines = self.pushing.pause_all("manual")
        self.assertIn("myapp: investigation stopped (paused) without a report", lines)
        self.gone()

    def test_usage_pause_event(self):
        self.start("die")
        st = {"active": {}, "last_usage_check": 0}
        with mock.patch.object(self.pushing, "_claude_usage", return_value=99):
            lines = self.pushing.usage_guard(self.config.load_config(), st, time.time(), force=True)
        self.assertIn("myapp: investigation stopped (paused) without a report", lines)
        self.gone()

    def test_startup_text_documented(self):
        for mode in (False, True):
            text = self.inv.startup_text({"model": "opus", "run_tests": mode})
            for path in ("docs/concepts.md", "README.md"):
                with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), path)) as f:
                    self.assertIn(text, f.read(), (path, text))

    def test_status_line(self):
        self.start("die")
        r = self.fleet.run(["fleet", "status"])
        self.assertIn("investigator", r.stdout)
        self.assertIn(Q, r.stdout)
