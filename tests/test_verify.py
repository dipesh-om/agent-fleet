import json
import os
import time
from unittest import mock

from tests.gitrepo import IDENT, GitRepo, commit_file, git
from tests.helpers import FleetTestCase

YAML = """\
repo: {repo}
base: base
checks: {checks}
tracks:
  api: {{ branch: base-api, brief: briefs/api.md }}
  ui: {{ branch: feat/ui, brief: briefs/ui.md }}
"""
TOY = "def add(a, b):\n    return a + b\n"
TOY_TEST = ("import unittest\nfrom toy import add\n\n\nclass T(unittest.TestCase):\n"
            "    def test_add(self):\n        self.assertEqual(add(1, 2), 3)\n\n\n"
            "if __name__ == '__main__':\n    unittest.main()\n")


class VerifyTests(FleetTestCase):
    def setUp(self):
        super().setUp()
        global config, paths, project, verify, quality  # importable once the harness patched sys.path
        from fleetlib import config, paths, project, quality, verify  # noqa: F811
        os.environ.update(IDENT)
        self.fleet.env.update(IDENT)
        self.g = GitRepo(os.path.join(self.fleet.home, "src"))
        self.repo = self.g.clone
        commit_file(self.repo, "toy.py", TOY, "toy")
        commit_file(self.repo, "test_toy.py", TOY_TEST, "toy test")
        git(self.repo, "push", "-q", "origin", "base")

    def project(self, checks='["python3 -m unittest -q"]', name="myapp"):
        d = os.path.join(self.fleet.home, "fleet", name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "fleet.yaml"), "w") as f:
            f.write(YAML.format(repo=self.repo, checks=checks))
        return project.load_project(name, config.load_config())

    def pr(self, n, branch, *edits):
        git(self.repo, "checkout", "-q", "-B", branch, "base")
        for path, text in edits:
            commit_file(self.repo, path, text, f"{branch}: {path}")
        git(self.repo, "push", "-q", "origin", branch)
        git(self.repo, "checkout", "-q", "base")
        git(self.repo, "branch", "-q", "-D", branch)
        self.g.make_pr_ref(n, branch)

    def advance_base(self, path, text):
        commit_file(self.repo, path, text, "base: " + path)
        git(self.repo, "push", "-q", "origin", "base")

    def origin_refs(self):
        return git(self.g.origin, "for-each-ref").stdout

    def records(self):
        try:
            with open(os.path.join(paths.state_dir(), "verify.jsonl")) as f:
                return [json.loads(x) for x in f.read().splitlines()]
        except OSError:
            return []

    def assertNoTempLeft(self):
        self.assertEqual(len(self.g.worktrees()), 1)
        d = os.path.join(paths.state_dir(), "verify")
        self.assertEqual(os.listdir(d) if os.path.isdir(d) else [], [])

    def run_bin(self, *args):
        before = self.origin_refs()
        r = self.fleet.run(["fleet-verify", *args])
        self.assertEqual(self.origin_refs(), before, "verify must never push")
        self.assertNoTempLeft()
        return r

    def test_clean_pr_passes(self):
        self.project()
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        r = self.run_bin("7", "--project", "myapp")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for name in ("fetch", "worktree", "merge", "python3 -m unittest -q", "files", "secrets", "cleanup"):
            self.assertIn(f"✓ {name}", r.stdout)
        self.assertNotIn("✗", r.stdout)
        self.assertIn("feature.txt", r.stdout)
        rec = self.records()
        self.assertEqual([(x["project"], x["pr"], x["track"], x["ok"]) for x in rec],
                         [("myapp", 7, "api", True)])

    def test_check_runs_in_worktree_not_main_repo(self):
        self.project(checks='["test -f feature.txt"]')
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        r = self.run_bin("7", "--project", "myapp")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.repo, "feature.txt")))
        steps = verify.verify(self.project(checks='["pwd"]'), 7)
        pwd = [s for s in steps if s.name == "pwd"][0]
        self.assertIn(os.path.join(paths.state_dir(), "verify"), pwd.detail)
        self.assertNoTempLeft()

    def test_worktree_starts_from_origin_base_not_local_head(self):
        self.project(checks='["test ! -f local.txt"]')
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        commit_file(self.repo, "local.txt", "unpushed\n", "local only")
        r = self.run_bin("7", "--project", "myapp")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_failing_check_fails(self):
        self.project()
        self.pr(7, "base-api", ("toy.py", "def add(a, b):\n    return a - b\n"))
        r = self.run_bin("7", "--project", "myapp", "--track", "api")
        self.assertEqual(r.returncode, 1)
        self.assertIn("✗ python3 -m unittest -q", r.stdout)
        self.assertIn("FAILED", r.stdout)
        self.assertIn("✓ cleanup", r.stdout)
        self.assertEqual([x["ok"] for x in self.records()], [False])

    def test_env_file_fails_secrets(self):
        self.project()
        self.pr(7, "base-api", (".env", "A=1\n"))
        r = self.run_bin("7", "--project", "myapp")
        self.assertEqual(r.returncode, 1)
        self.assertIn("✗ secrets", r.stdout)
        self.assertIn(".env", r.stdout)
        self.assertEqual([x["ok"] for x in self.records()], [False])

    def test_key_in_added_line_fails_and_is_not_echoed(self):
        p = self.project()
        key = "AK" + "IA" + "ABCDEFGHIJKLMNOP"
        self.pr(7, "base-api", ("conf.txt", f"token = {key}\n"))
        r = self.run_bin("7", "--project", "myapp")
        self.assertEqual(r.returncode, 1)
        self.assertIn("✗ secrets", r.stdout)
        self.assertIn("conf.txt", r.stdout)
        self.assertIn("aws-key", r.stdout)
        self.assertNotIn(key, r.stdout + r.stderr)
        self.assertNotIn(key[4:], r.stdout + r.stderr)
        self.assertNotIn(key, repr(verify.verify(p, 7)))

    def test_conflict_fails_merge_and_skips_checks(self):
        self.pr(7, "base-api", ("toy.py", "def add(a, b):\n    return b + a\n"))
        self.advance_base("toy.py", "def add(a, b):\n    return a + b + 0\n")
        marker = os.path.join(self.fleet.home, "ran")
        self.project(checks=f'["touch {marker}"]')
        r = self.run_bin("7", "--project", "myapp")
        self.assertEqual(r.returncode, 1)
        self.assertIn("✗ merge", r.stdout)
        self.assertIn("toy.py", r.stdout)
        self.assertNotIn("touch", r.stdout)
        self.assertFalse(os.path.exists(marker))
        self.assertIn("✓ cleanup", r.stdout)
        self.assertEqual([x["ok"] for x in self.records()], [False])

    def test_timeout_is_failure(self):
        p = self.project(checks='["sleep 30"]')
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        with mock.patch.object(verify, "CHECK_TIMEOUT", 1):
            t = time.time()
            steps = verify.verify(p, 7)
        self.assertLess(time.time() - t, 15)
        step = [s for s in steps if s.name == "sleep 30"][0]
        self.assertFalse(step.ok)
        self.assertIn("timed out", step.detail)
        self.assertNoTempLeft()

    def test_cleanup_runs_when_a_check_raises(self):
        p = self.project()
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        with mock.patch.object(verify, "_run_check", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                verify.verify(p, 7)
        self.assertNoTempLeft()

    def test_cleanup_runs_on_keyboard_interrupt(self):
        p = self.project()
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        with mock.patch.object(verify, "_run_check", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                verify.verify(p, 7)
        self.assertNoTempLeft()

    def test_other_worktrees_untouched(self):
        p = self.project()
        other = os.path.join(self.fleet.home, "other-wt")
        git(self.repo, "worktree", "add", "-q", "--detach", other, "base")
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        verify.verify(p, 7)
        self.assertTrue(os.path.isdir(other))
        self.assertEqual(len(self.g.worktrees()), 2)

    def test_unknown_pr(self):
        self.project()
        r = self.run_bin("99", "--project", "myapp")
        self.assertEqual(r.returncode, 1)
        self.assertIn("PR not found", r.stderr)
        self.assertEqual(self.records(), [])

    def test_infer_project_and_track(self):
        self.project()
        self.pr(7, "feat/ui", ("feature.txt", "x\n"))
        r = self.run_bin("7")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([(x["project"], x["track"]) for x in self.records()], [("myapp", "ui")])

    def test_cannot_infer(self):
        self.project()
        self.pr(7, "other-branch", ("feature.txt", "x\n"))
        r = self.run_bin("7")
        self.assertEqual(r.returncode, 1)
        self.assertIn("--project", r.stderr)
        self.assertEqual(self.records(), [])

    def test_infer_ambiguous_between_projects(self):
        self.project()
        self.project(name="second")
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        r = self.run_bin("7")
        self.assertEqual(r.returncode, 1)
        self.assertIn("--project", r.stderr)
        self.assertEqual(self.records(), [])

    def test_fetch_failure_is_recorded_as_failure(self):
        p = self.project()
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        git(self.repo, "remote", "set-url", "origin", os.path.join(self.fleet.home, "nowhere.git"))
        steps = verify.verify(p, 7, "api")
        self.assertEqual([(s.name, s.ok) for s in steps], [("fetch", False)])
        self.assertEqual([(x["track"], x["ok"]) for x in self.records()], [("api", False)])

    def test_one_record_per_run(self):
        self.project()
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        self.run_bin("7", "--project", "myapp")
        self.run_bin("7", "--project", "myapp")
        self.assertEqual(len(self.records()), 2)

    def test_usage(self):
        self.assertEqual(self.fleet.run(["fleet-verify"]).returncode, 1)
        self.assertEqual(self.fleet.run(["fleet-verify", "abc"]).returncode, 1)
