import os
import stat
import subprocess

from tests.gitrepo import IDENT, GitRepo, commit_file, git
from tests.helpers import FleetTestCase

YAML = """\
repo: {repo}
base: base
{extra}tracks:
  api: {{ branch: base-api, brief: briefs/api.md }}
  types: {{ branch: base-types, brief: briefs/types.md }}
"""


class RebaseTests(FleetTestCase):
    def setUp(self):
        super().setUp()
        global config, gitops, paths, project, rebase, supervisor  # importable once the harness patched sys.path
        from fleetlib import config, gitops, paths, project, rebase, supervisor  # noqa: F811
        os.environ.update(IDENT)
        self.fleet.env.update(IDENT)
        self.g = GitRepo(os.path.join(self.fleet.home, "src"))
        self.repo = self.g.clone
        commit_file(self.repo, "src/a.py", "one\ntwo\nthree\n", "add a")
        commit_file(self.repo, "docs/NOTES.md", "top\nmid\nend\n", "add notes")
        git(self.repo, "push", "-q", "origin", "base")

    def project(self, extra=""):
        d = os.path.join(self.fleet.home, "fleet", "myapp")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "fleet.yaml"), "w") as f:
            f.write(YAML.format(repo=self.repo, extra=extra))
        return project.load_project("myapp", config.load_config())

    def branch(self, name, *edits, frm="base"):
        """Create origin branch `name` off local `frm` with (path, text) commits; clone ends on base."""
        git(self.repo, "checkout", "-q", "-B", name, frm)
        for path, text in edits:
            commit_file(self.repo, path, text, f"{name}: {path}")
        git(self.repo, "push", "-q", "origin", name)
        git(self.repo, "checkout", "-q", "base")
        git(self.repo, "branch", "-q", "-D", name)

    def advance_base(self, path, text):
        commit_file(self.repo, path, text, "base: " + path)
        git(self.repo, "push", "-q", "origin", "base")

    def origin(self, ref):
        return git(self.g.origin, "rev-parse", ref).stdout.strip()

    def origin_show(self, ref, path):
        return git(self.g.origin, "show", f"{ref}:{path}").stdout

    def contains(self, ref, other):
        return git(self.g.origin, "merge-base", "--is-ancestor", other, ref, check=False).returncode == 0

    def other_clone(self):
        other = os.path.join(self.fleet.home, "other")
        subprocess.run(["git", "clone", "-q", self.g.origin, other], check=True, env=dict(os.environ))
        return other

    def assertNoTempLeft(self):
        d = os.path.join(paths.state_dir(), "rebase")
        self.assertEqual(os.listdir(d) if os.path.isdir(d) else [], [])
        self.assertEqual(len(gitops.worktrees(self.repo)), 1)

    def test_clean_rebase_is_pushed(self):
        self.branch("base-api", ("feature.txt", "x\n"))
        self.advance_base("other.txt", "y\n")
        base_before = self.origin("base")
        p = self.project()
        ok, lines = rebase.rebase(p, "base-api")
        self.assertTrue(ok, lines)
        self.assertTrue(self.contains("base-api", "base"))
        self.assertEqual(self.origin_show("base-api", "feature.txt"), "x\n")
        self.assertEqual(self.origin("base"), base_before)
        self.assertNoTempLeft()

    def test_checks_run_in_worktree_before_push(self):
        self.branch("base-api", ("feature.txt", "x\n"))
        self.advance_base("other.txt", "y\n")
        p = self.project("checks: ['test -f other.txt && test -f feature.txt']\n")
        ok, lines = rebase.rebase(p, "base-api")
        self.assertTrue(ok, lines)
        self.assertTrue(self.contains("base-api", "base"))

    def test_notes_conflict_keeps_both_sides_across_stops(self):
        self.branch("base-api", ("docs/NOTES.md", "top\nmid-api\nend\n"), ("docs/NOTES.md", "top\nmid-api\nend-api\n"))
        self.advance_base("docs/NOTES.md", "top\nmid-base\nend\n")
        self.advance_base("docs/NOTES.md", "top\nmid-base\nend-base\n")
        p = self.project("notes: [docs/NOTES.md]\n")
        ok, lines = rebase.rebase(p, "base-api")
        self.assertTrue(ok, lines)
        text = self.origin_show("base-api", "docs/NOTES.md")
        for want in ("mid-api", "mid-base", "end-api", "end-base"):
            self.assertIn(want, text)
        self.assertNotIn("<<<<", text)
        self.assertTrue(self.contains("base-api", "base"))
        self.assertNoTempLeft()

    def source_conflict(self):
        self.branch("base-api", ("src/a.py", "one-api\ntwo\nthree\n"))
        self.advance_base("src/a.py", "one-base\ntwo\nthree\n")
        self.branch("base-types", ("src/a.py", "one-base\ntwo\nthree-types\n"))
        return self.project("notes: [docs/NOTES.md]\n")

    def test_source_conflict_aborts_names_owner_and_leaves_origin(self):
        p = self.source_conflict()
        before = self.origin("base-api")
        ok, lines = rebase.rebase(p, "base-api")
        self.assertFalse(ok)
        self.assertIn("conflict in src/a.py (owned by types)", "\n".join(lines))
        self.assertEqual(self.origin("base-api"), before)
        self.assertNoTempLeft()

    def test_source_conflict_owner_unknown_when_no_track_touches_it(self):
        self.branch("base-api", ("src/a.py", "one-api\ntwo\nthree\n"))
        self.advance_base("src/a.py", "one-base\ntwo\nthree\n")
        ok, lines = rebase.rebase(self.project(), "base-api")
        self.assertFalse(ok)
        self.assertIn("conflict in src/a.py (owned by unknown)", "\n".join(lines))

    def test_mixed_conflict_is_not_treated_as_notes(self):
        self.branch("base-api", ("src/a.py", "one-api\ntwo\nthree\n"), ("docs/NOTES.md", "top\nmid-api\nend\n"))
        self.advance_base("src/a.py", "one-base\ntwo\nthree\n")
        self.advance_base("docs/NOTES.md", "top\nmid-base\nend\n")
        before = self.origin("base-api")
        ok, lines = rebase.rebase(self.project("notes: [docs/NOTES.md]\n"), "base-api")
        self.assertFalse(ok)
        self.assertIn("conflict in src/a.py", "\n".join(lines))
        self.assertEqual(self.origin("base-api"), before)

    def test_abort_leaves_track_worktree_as_it_was(self):
        p = self.source_conflict()
        wt, _ = gitops.ensure_worktree(p, p.tracks["api"])
        tip = git(wt, "rev-parse", "HEAD").stdout.strip()
        ok, lines = rebase.rebase(p, "base-api")
        self.assertFalse(ok)
        self.assertTrue(os.path.isdir(wt), "the track's own worktree must never be removed")
        self.assertEqual(git(wt, "rev-parse", "HEAD").stdout.strip(), tip)
        self.assertEqual(git(wt, "symbolic-ref", "--short", "HEAD").stdout.strip(), "base-api")
        for d in ("rebase-merge", "rebase-apply"):
            gp = git(wt, "rev-parse", "--git-path", d).stdout.strip()
            self.assertFalse(os.path.exists(gp if os.path.isabs(gp) else os.path.join(wt, gp)), d)
        self.assertEqual(git(wt, "status", "--porcelain").stdout, "")

    def test_track_worktree_is_used_and_kept_on_success(self):
        self.branch("base-api", ("feature.txt", "x\n"))
        self.advance_base("other.txt", "y\n")
        p = self.project()
        wt, _ = gitops.ensure_worktree(p, p.tracks["api"])
        ok, lines = rebase.rebase(p, "base-api")
        self.assertTrue(ok, lines)
        self.assertTrue(os.path.isdir(wt))
        self.assertTrue(os.path.exists(os.path.join(wt, "other.txt")))
        self.assertTrue(self.contains("base-api", "base"))

    def test_running_session_is_refused(self):
        self.branch("base-api", ("feature.txt", "x\n"))
        self.advance_base("other.txt", "y\n")
        p = self.project()
        supervisor.register({"name": "myapp/api", "cwd": self.repo, "kind": "track", "project": "myapp", "track": "api"})
        before = self.origin("base-api")
        ok, lines = rebase.rebase(p, "base-api")
        self.assertFalse(ok)
        self.assertIn("api is running — tell it to rebase instead", "\n".join(lines))
        self.assertEqual(self.origin("base-api"), before)
        self.assertNoTempLeft()

    def test_disabled_session_does_not_block(self):
        self.branch("base-api", ("feature.txt", "x\n"))
        self.advance_base("other.txt", "y\n")
        p = self.project()
        supervisor.register({"name": "myapp/api", "cwd": self.repo, "kind": "track", "project": "myapp",
                             "track": "api", "enabled": False})
        ok, lines = rebase.rebase(p, "base-api")
        self.assertTrue(ok, lines)

    def test_base_and_main_are_refused(self):
        p = self.project()
        before = self.origin("base")
        for b in ("base", "main"):
            ok, lines = rebase.rebase(p, b)
            self.assertFalse(ok)
            self.assertIn(f"refusing to rebase {b}", "\n".join(lines))
        self.assertEqual(self.origin("base"), before)

    def test_push_helper_refuses_base_and_main(self):
        for b in ("base", "main"):
            with self.assertRaises(rebase.RebaseError):
                rebase.push_lease(self.repo, "base", b, "0" * 40)

    def test_failing_check_is_reported_and_not_pushed(self):
        self.branch("base-api", ("feature.txt", "x\n"))
        self.advance_base("other.txt", "y\n")
        before = self.origin("base-api")
        p = self.project("checks: ['echo first-ok', 'echo boom-output; exit 3']\n")
        ok, lines = rebase.rebase(p, "base-api")
        self.assertFalse(ok)
        text = "\n".join(lines)
        self.assertIn("echo boom-output; exit 3", text)
        self.assertIn("boom-output", text)
        self.assertEqual(self.origin("base-api"), before)
        self.assertNoTempLeft()

    def test_dirty_worktree_is_refused(self):
        self.branch("base-api", ("feature.txt", "x\n"))
        self.advance_base("other.txt", "y\n")
        p = self.project()
        wt, _ = gitops.ensure_worktree(p, p.tracks["api"])
        with open(os.path.join(wt, "feature.txt"), "w") as f:
            f.write("edited\n")
        before = self.origin("base-api")
        ok, lines = rebase.rebase(p, "base-api")
        self.assertFalse(ok)
        self.assertIn("uncommitted changes", "\n".join(lines))
        self.assertEqual(self.origin("base-api"), before)
        with open(os.path.join(wt, "feature.txt")) as f:
            self.assertEqual(f.read(), "edited\n")

    def test_worktree_behind_origin_is_refused(self):
        self.branch("base-api", ("feature.txt", "x\n"))
        p = self.project()
        gitops.ensure_worktree(p, p.tracks["api"])
        other = self.other_clone()
        git(other, "checkout", "-q", "base-api")
        commit_file(other, "later.txt", "z\n", "later")
        git(other, "push", "-q", "origin", "base-api")
        before = self.origin("base-api")
        ok, lines = rebase.rebase(p, "base-api")
        self.assertFalse(ok)
        self.assertIn("behind origin", "\n".join(lines))
        self.assertEqual(self.origin("base-api"), before)

    def test_origin_moved_after_fetch_is_not_overwritten(self):
        self.branch("base-api", ("feature.txt", "x\n"))
        self.advance_base("other.txt", "y\n")
        other = self.other_clone()
        git(other, "checkout", "-q", "base-api")
        theirs = commit_file(other, "theirs.txt", "z\n", "someone else pushed")
        script = os.path.join(self.fleet.home, "sneaky.sh")
        with open(script, "w") as f:
            f.write(f"git -C '{other}' push -q origin base-api && git fetch -q origin\n")
        os.chmod(script, os.stat(script).st_mode | stat.S_IXUSR)
        p = self.project(f"checks: ['{script}']\n")
        ok, lines = rebase.rebase(p, "base-api")
        self.assertFalse(ok)
        self.assertIn("moved", "\n".join(lines))
        self.assertEqual(self.origin("base-api"), theirs)
        self.assertNoTempLeft()

    def test_cli_refuses_base_and_rebases_clean(self):
        self.branch("base-api", ("feature.txt", "x\n"))
        self.advance_base("other.txt", "y\n")
        self.project()
        r = self.fleet.run(["fleet-rebase", "base", "--project", "myapp"])
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("refusing", r.stdout + r.stderr)
        r = self.fleet.run(["fleet-rebase", "base-api", "--project", "myapp"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self.contains("base-api", "base"))
        r = self.fleet.run(["fleet-rebase"])
        self.assertEqual(r.returncode, 1)
