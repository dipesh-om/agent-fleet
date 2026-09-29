import json
import os
import subprocess
import sys
import time
from unittest import mock

from tests.gitrepo import IDENT, GitRepo, commit_file, git
from tests.helpers import REPO, FleetTestCase

sys.path[:0] = [os.path.join(REPO, "lib")]
from fleetlib import config, paths, project, verify  # noqa: E402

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
KEY = "AK" + "IA" + "ABCDEFGHIJKLMNOP"
DASH = "-" * 5


class VerifyBase(FleetTestCase):
    def setUp(self):
        super().setUp()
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
        """Branch off base with (path, text) commits (text None deletes); pushed, with refs/pull/<n>/head."""
        git(self.repo, "checkout", "-q", "-B", branch, "base")
        for path, text in edits:
            if text is None:
                git(self.repo, "rm", "-q", path)
                git(self.repo, "commit", "-q", "-m", f"{branch}: rm {path}")
            else:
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

    def private_refs(self):
        return git(self.repo, "for-each-ref", "refs/fleet-verify").stdout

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
        self.assertEqual(self.private_refs(), "")

    def run_bin(self, *args):
        before = self.origin_refs()
        r = self.fleet.run(["fleet-verify", *args])
        self.assertEqual(self.origin_refs(), before, "verify must never push")
        self.assertNoTempLeft()
        return r


class VerifyTests(VerifyBase):
    def test_clean_pr_passes(self):
        self.project()
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        r = self.run_bin("7", "--project", "myapp")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for name in ("fetch", "worktree", "merge", "python3 -m unittest -q", "files", "secrets", "cleanup"):
            self.assertIn(f"✓ {name}", r.stdout)
        self.assertNotIn("✗", r.stdout)
        lines = r.stdout.splitlines()
        self.assertEqual(lines[-1].strip(), "feature.txt", "the file list comes last")
        self.assertLess(lines.index("✓ cleanup"), len(lines) - 2)
        self.assertEqual([(x["project"], x["pr"], x["track"], x["ok"]) for x in self.records()],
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
        self.pr(7, "base-api", ("conf.txt", f"token = {KEY}\n"))
        r = self.run_bin("7", "--project", "myapp")
        self.assertEqual(r.returncode, 1)
        self.assertIn("✗ secrets", r.stdout)
        self.assertIn("conf.txt", r.stdout)
        self.assertIn("aws-key", r.stdout)
        self.assertNotIn(KEY, r.stdout + r.stderr)
        self.assertNotIn(KEY[4:], r.stdout + r.stderr)
        self.assertNotIn(KEY, repr(verify.verify(p, 7)))

    def test_secret_scan_survives_hostile_diff_config(self):
        self.project()
        for k, v in (("diff.noprefix", "true"), ("diff.external", "/bin/true"),
                     ("diff.mnemonicPrefix", "true"), ("core.quotePath", "true")):
            git(self.repo, "config", k, v)
        self.pr(7, "base-api", ("c.txt", f"token = {KEY}\n"))
        r = self.run_bin("7", "--project", "myapp")
        self.assertEqual(r.returncode, 1)
        self.assertIn("✗ secrets", r.stdout)
        self.assertIn("c.txt: aws-key", r.stdout)
        self.assertNotIn(KEY, r.stdout + r.stderr)

    def test_secret_scan_sees_quoted_and_hidden_paths(self):
        self.project()
        self.pr(7, "base-api", ('q"a.txt', f"token = {KEY}\n"), ("café x.txt", f"{KEY}\n"),
                (".gitattributes", "hidden.dat -diff\n"), ("hidden.dat", f"{KEY}\n"))
        r = self.run_bin("7", "--project", "myapp")
        self.assertEqual(r.returncode, 1)
        self.assertIn('q"a.txt: aws-key', r.stdout)
        self.assertIn("café x.txt: aws-key", r.stdout)
        self.assertIn("hidden.dat: aws-key", r.stdout)
        self.assertNotIn(KEY, r.stdout + r.stderr)

    def test_failing_git_diff_is_not_a_pass(self):
        p = self.project()
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        real = verify._git

        def flaky(cwd, *args, **kw):
            if "--no-ext-diff" in args:
                return subprocess.CompletedProcess(args, 128, "", "fatal: boom")
            return real(cwd, *args, **kw)
        with mock.patch.object(verify, "_git", flaky):
            steps = verify.verify(p, 7)
        sec = [s for s in steps if s.name == "secrets"][0]
        self.assertFalse(sec.ok)
        self.assertIn("could not scan", sec.detail)
        self.assertEqual([x["ok"] for x in self.records()], [False])

    def test_deleting_a_committed_secret_file_is_fine(self):
        self.advance_base(".env", "A=1\n")
        self.project()
        self.pr(7, "base-api", (".env", None), ("feature.txt", "x\n"))
        r = self.run_bin("7", "--project", "myapp")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_no_checks_configured_fails(self):
        self.project(checks="[]")
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        r = self.run_bin("7", "--project", "myapp")
        self.assertEqual(r.returncode, 1)
        self.assertIn("✗ checks — none configured", r.stdout)
        self.assertEqual([x["ok"] for x in self.records()], [False])

    def test_failing_check_output_is_redacted(self):
        cmd = "printf '%s%s\\n' AK" + "IA ABCDEFGHIJKLMNOP; exit 1"
        self.project(checks=json.dumps([cmd]))
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        r = self.run_bin("7", "--project", "myapp")
        self.assertEqual(r.returncode, 1)
        self.assertIn("[redacted]", r.stdout)
        self.assertNotIn(KEY, r.stdout + r.stderr)

    def test_pem_block_and_assignments_are_redacted(self):
        pem = "\n".join([DASH + "BEGIN RSA PRIVATE KEY-----", "MIIEowIBAAKCAQEA", "zzzzTOPSECRETBODY",
                         DASH + "END RSA PRIVATE KEY-----"])
        for text, leak in ((pem, "TOPSECRETBODY"), (DASH + "BEGIN PRIVATE KEY-----\nTOPSECRETBODY\nmore", "TOPSECRETBODY"),
                           ("password: hunter2", "hunter2"), ("password = 'two words here'", "words"),
                           ('token = "a b c"', "a b c"), ("passwd=abc", "abc"), ("secret: xyzzy", "xyzzy")):
            out = verify._tail("before\n" + text + "\nafter")
            self.assertNotIn(leak, out, text)
            self.assertIn("[redacted]", out)
        self.assertIn("before", verify._tail("before\npassword: x\nafter"))
        for text, leak in (("GITHUB_TOKEN=ghx_notreal123", "ghx_notreal123"), ("client_secret: abc", "abc"),
                           ("AWS_SECRET_ACCESS_KEY=abcd", "abcd"), ("secret-key=foo", "foo"),
                           ("db_password=abc", "abc"), ("api-key = 'two words'", "words")):
            out = verify._tail("before\n" + text + "\nafter")
            self.assertNotIn(leak, out, text)
            self.assertIn("[redacted]", out)
        self.assertIn("token counted: 5 tokens", verify._tail("token counted: 5 tokens"))
        # the value stays on its own line
        self.assertIn("next line", verify._tail("password:\nnext line"))
        pgp = DASH + "BEGIN PGP PRIVATE KEY BLOCK" + DASH
        out = verify._tail(pgp + "\nTOPSECRETBODY\n" + DASH + "END PGP PRIVATE KEY BLOCK" + DASH + "\nafter")
        self.assertNotIn("TOPSECRETBODY", out)
        self.assertIn("after", out)
        self.assertTrue(any(rx.search(pgp) for _, rx in verify.secrets.KEY_PATTERNS))
        # a PEM body whose header fell outside the last 20 lines is still redacted
        long_out = pem.splitlines()[0] + "\n" + "\n".join(f"TOPSECRETBODY{i}" for i in range(30))
        self.assertNotIn("TOPSECRETBODY", verify._tail(long_out))

    def test_blank_check_command_is_a_config_error(self):
        self.project(checks=json.dumps(["true", "   "]))
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        r = self.run_bin("7", "--project", "myapp")
        self.assertEqual(r.returncode, 1)
        self.assertIn("✗ checks — empty check command", r.stdout)
        self.assertEqual([x["ok"] for x in self.records()], [False])

    def test_per_path_diff_timeout_is_not_a_pass(self):
        p = self.project()
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        real = verify._git
        seen = []

        def slow(cwd, *args, **kw):
            if ":(literal)feature.txt" in args:
                seen.append(kw.get("timeout"))
                raise subprocess.TimeoutExpired(args, 60)
            return real(cwd, *args, **kw)
        with mock.patch.object(verify, "_git", slow):
            steps = verify.verify(p, 7)
        sec = [s for s in steps if s.name == "secrets"][0]
        self.assertFalse(sec.ok)
        self.assertIn("could not scan (timed out)", sec.detail)
        self.assertEqual(seen, [60])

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

    def test_grandchild_holding_the_pipe_does_not_hang(self):
        p = self.project(checks='["setsid sleep 9 & sleep 30"]')
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        with mock.patch.object(verify, "CHECK_TIMEOUT", 1):
            t = time.time()
            steps = verify.verify(p, 7)
        self.assertLess(time.time() - t, 8)
        self.assertIn("timed out", [s for s in steps if s.name.startswith("setsid")][0].detail)

    def test_check_error_becomes_failed_step_and_is_recorded(self):
        p = self.project()
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        with mock.patch.object(verify, "_run_check", side_effect=OSError("no bash")):
            steps = verify.verify(p, 7)
        step = [s for s in steps if s.name == "python3 -m unittest -q"][0]
        self.assertFalse(step.ok)
        self.assertIn("error: ", step.detail)
        self.assertIn("no bash", step.detail)
        self.assertEqual([x["ok"] for x in self.records()], [False])
        self.assertNoTempLeft()

    def test_cleanup_runs_on_keyboard_interrupt(self):
        p = self.project()
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        with mock.patch.object(verify, "_run_check", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                verify.verify(p, 7)
        self.assertNoTempLeft()
        self.assertEqual(self.records(), [])

    def test_other_worktrees_untouched(self):
        p = self.project()
        other = os.path.join(self.fleet.home, "other-wt")
        git(self.repo, "worktree", "add", "-q", "--detach", other, "base")
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        verify.verify(p, 7)
        self.assertTrue(os.path.isdir(other))
        self.assertEqual(len(self.g.worktrees()), 2)

    def advance_origin_base(self, path="adv.txt", text="adv\n"):
        """Move base on origin from a second clone, so the main repo's own refs stay stale."""
        other = os.path.join(self.fleet.home, "other")
        if not os.path.isdir(other):
            subprocess.run(["git", "clone", "-q", self.g.origin, other], check=True, env=dict(os.environ),
                           capture_output=True)
            git(other, "checkout", "-q", "base")
        commit_file(other, path, text, "base moves on")
        git(other, "push", "-q", "origin", "base")

    def main_repo_ref_state(self):
        fh = os.path.join(self.repo, ".git", "FETCH_HEAD")
        data = open(fh, "rb").read() if os.path.exists(fh) else None
        return git(self.repo, "for-each-ref", "refs/remotes", "refs/heads").stdout, data

    def test_main_repo_refs_and_fetch_head_untouched_while_base_moves(self):
        p = self.project(checks='["test -f adv.txt"]')
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        git(self.repo, "fetch", "origin")
        self.advance_origin_base()
        before = self.main_repo_ref_state()
        self.assertIsNotNone(before[1])
        steps = verify.verify(p, 7)
        self.assertTrue(all(s.ok for s in steps), steps)  # merged onto the advanced base
        self.assertEqual(self.main_repo_ref_state(), before)
        self.assertEqual(self.private_refs(), "")
        r = self.run_bin("7", "--project", "myapp")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.main_repo_ref_state(), before)

    def test_head_moved_during_fetch_fails_fetch(self):
        p = self.project()
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        with mock.patch.object(verify, "pr_head", return_value="0" * 40):
            steps = verify.verify(p, 7)
        self.assertEqual([(s.name, s.ok) for s in steps], [("fetch", False)])
        self.assertEqual(self.private_refs(), "")
        self.assertEqual([x["ok"] for x in self.records()], [False])

    def test_concurrent_runs_merge_their_own_pr(self):
        out = {n: os.path.join(self.fleet.home, f"out{n}") for n in (7, 8)}
        self.project(checks=json.dumps(['sleep 1; git ls-files > "$OUT"']))
        self.pr(7, "base-api", ("a.txt", "a\n"))
        self.pr(8, "feat/ui", ("b.txt", "b\n"))
        self.advance_origin_base()
        state = self.main_repo_ref_state()
        procs = {n: subprocess.Popen([os.path.join(REPO, "bin", "fleet-verify"), str(n), "--project", "myapp"],
                                     env=dict(self.fleet.env, OUT=out[n]), stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True) for n in (7, 8)}
        res = {n: pr.communicate()[0] for n, pr in procs.items()}
        for n in (7, 8):
            self.assertEqual(procs[n].returncode, 0, res[n])
        self.assertIn("a.txt", open(out[7]).read())
        self.assertNotIn("b.txt", open(out[7]).read())
        self.assertIn("b.txt", open(out[8]).read())
        self.assertNotIn("a.txt", open(out[8]).read())
        self.assertIn("adv.txt", open(out[7]).read())
        self.assertIn("adv.txt", open(out[8]).read())
        self.assertEqual(self.main_repo_ref_state(), state)
        self.assertNoTempLeft()
        self.assertEqual(len(self.records()), 2)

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

    def test_same_head_on_two_tracks_is_refused(self):
        self.project()
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        sha = git(self.g.origin, "rev-parse", "base-api").stdout.strip()
        git(self.g.origin, "update-ref", "refs/heads/feat/ui", sha)
        r = self.run_bin("7")
        self.assertEqual(r.returncode, 1)
        self.assertIn("--track", r.stderr)
        self.assertEqual(self.records(), [])
        r = self.run_bin("7", "--track", "ui")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([x["track"] for x in self.records()], ["ui"])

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

    def refused(self, *args):
        marker = os.path.join(self.fleet.home, "ran")
        r = self.run_bin("7", *args)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("not a track", r.stderr)
        self.assertFalse(os.path.exists(marker), "checks must not run")
        self.assertEqual(self.records(), [])

    def test_fork_pr_refused_with_project(self):
        marker = os.path.join(self.fleet.home, "ran")
        self.project(checks=f'["touch {marker}"]')
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        git(self.g.origin, "branch", "-q", "-D", "base-api")  # only refs/pull/7/head is left, as for a fork
        self.refused("--project", "myapp", "--track", "api")

    def test_non_track_head_refused_with_project(self):
        marker = os.path.join(self.fleet.home, "ran")
        self.project(checks=f'["touch {marker}"]')
        self.pr(7, "stranger", ("feature.txt", "x\n"))
        self.refused("--project", "myapp")

    def test_track_flag_must_match_the_head(self):
        marker = os.path.join(self.fleet.home, "ran")
        self.project(checks=f'["touch {marker}"]')
        self.pr(7, "base-api", ("feature.txt", "x\n"))
        self.refused("--project", "myapp", "--track", "ui")

    def test_library_refuses_too(self):
        p = self.project()
        self.pr(7, "stranger", ("feature.txt", "x\n"))
        with self.assertRaises(verify.NotTrackPR):
            verify.verify(p, 7)
        self.assertNoTempLeft()

    def test_usage(self):
        self.assertEqual(self.fleet.run(["fleet-verify"]).returncode, 1)
        self.assertEqual(self.fleet.run(["fleet-verify", "abc"]).returncode, 1)
