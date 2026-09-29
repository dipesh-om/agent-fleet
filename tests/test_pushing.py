import os
import subprocess
import types
import unittest
from unittest import mock

from tests.gitrepo import IDENT, GitRepo, commit_file, git as tgit
from tests.helpers import FleetTestCase, STUBS

YAML = """\
repo: {repo}
base: base
tracks:
  api: {{ branch: {api_branch}, brief: briefs/api.md }}
  types: {{ branch: base-types, brief: briefs/types.md }}
"""

USAGE_OUT = "Current session\n  {s}% used\n  Resets 3pm\n\nCurrent week (all models)\n  {w}% used\n"


def k(*parts):
    return "".join(parts)


class PushBase(FleetTestCase):
    API_BRANCH = "base-api"

    def setUp(self):
        super().setUp()
        for key, val in IDENT.items():
            os.environ[key] = val
        self.g = GitRepo(os.path.join(self.fleet.home, "src"))
        self.repo = self.g.clone
        d = os.path.join(self.fleet.home, "fleet", "myapp")
        os.makedirs(os.path.join(d, "briefs"))
        for t in ("api", "types"):
            open(os.path.join(d, "briefs", t + ".md"), "w").close()
        with open(os.path.join(d, "fleet.yaml"), "w") as f:
            f.write(YAML.format(repo=self.repo, api_branch=self.API_BRANCH))
        from fleetlib import gitops, project, pushing, supervisor
        self.gitops, self.project, self.pushing, self.sup = gitops, project, pushing, supervisor
        self.p = project.load_project("myapp")
        self.t = self.p.tracks["api"]
        self.wt, _ = gitops.ensure_worktree(self.p, self.t)

    def origin(self, *args):
        return tgit(self.g.origin, *args, check=False)

    def origin_sha(self, ref):
        r = self.origin("rev-parse", "--verify", "-q", ref)
        return r.stdout.strip() if r.returncode == 0 else None

    def wtgit(self, *args):
        return tgit(self.wt, *args)

    def commit(self, path="work.txt", text="x\n"):
        return commit_file(self.wt, path, text, "work")

    def write(self, path, text):
        full = os.path.join(self.wt, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(text)

    def read(self, path):
        with open(os.path.join(self.wt, path)) as f:
            return f.read()

    def rewrite_origin_branch(self):
        other = os.path.join(self.fleet.home, "other")
        tgit(self.fleet.home, "clone", "-q", self.g.origin, other)
        tgit(other, "checkout", "-q", "-B", "base-api", "origin/base")
        commit_file(other, "theirs.txt", "t\n", "theirs")
        tgit(other, "push", "-q", "-f", "origin", "base-api")
        return self.origin_sha("refs/heads/base-api")


class PushTrackTests(PushBase):
    def test_clean_branch_ahead_is_pushed(self):
        sha = self.commit()
        lines = self.pushing.push_track(self.p, self.t)
        self.assertEqual(self.origin_sha("refs/heads/base-api"), sha)
        self.assertEqual(lines, ["myapp/api: pushed base-api"])
        self.assertIsNone(self.origin_sha("refs/heads/base-api-wip-snap"))

    def test_second_push_says_up_to_date(self):
        self.commit()
        self.pushing.push_track(self.p, self.t)
        self.assertEqual(self.pushing.push_track(self.p, self.t), ["myapp/api: base-api up to date"])

    def test_diverged_origin_is_rejected_and_never_forced(self):
        self.commit("a.txt")
        self.pushing.push_track(self.p, self.t)
        theirs = self.rewrite_origin_branch()
        self.commit("b.txt")
        lines = self.pushing.push_track(self.p, self.t)
        self.assertEqual(lines, ["myapp/api: rejected (not fast-forward)"])
        self.assertEqual(self.origin_sha("refs/heads/base-api"), theirs)

    def test_dirty_worktree_gets_a_wip_snapshot_without_secrets(self):
        head = self.commit()
        self.write("notes.md", "ideas\n")
        self.write(".env", "TOKEN=abc\n")
        self.write("keys/server.pem", "pem\n")
        lines = self.pushing.push_track(self.p, self.t)
        self.assertIn("myapp/api: left out: .env", lines)
        self.assertIn("myapp/api: left out: keys/server.pem", lines)
        snap = self.origin_sha("refs/heads/base-api-wip-snap")
        self.assertIsNotNone(snap)
        files = self.origin("ls-tree", "-r", "--name-only", snap).stdout.split()
        self.assertIn("notes.md", files)
        self.assertIn("work.txt", files)
        self.assertNotIn(".env", files)
        self.assertNotIn("keys/server.pem", files)
        self.assertEqual(self.origin("rev-parse", snap + "^").stdout.strip(), head)
        self.assertTrue(self.origin("log", "-1", "--format=%s", snap).stdout.startswith("wip snapshot"))
        self.assertTrue(any(l.startswith("myapp/api: wip snapshot -> base-api-wip-snap") for l in lines), lines)

    def test_snapshot_scans_content_and_names(self):
        self.commit()
        self.write("deploy.py", "aws = '" + k("AKIA", "ABCDEFGHIJKLMNOP") + "'\n")
        self.write("notes.md", "fine\n")
        for name in ("id_ed25519", "deploy/id_ecdsa", ".npmrc", ".netrc", ".pgpass", "prod.tfvars", "kubeconfig",
                     ".docker/config.json", "service-account-prod.json", ".pypirc"):
            self.write(name, "x\n")
        lines = self.pushing.push_track(self.p, self.t)
        snap = self.origin_sha("refs/heads/base-api-wip-snap")
        files = self.origin("ls-tree", "-r", "--name-only", snap).stdout.split()
        self.assertEqual(sorted(files), ["README.md", "notes.md", "work.txt"])
        self.assertIn("myapp/api: left out: deploy.py", lines)
        self.assertIn("myapp/api: left out: .docker/config.json", lines)
        self.assertNotIn("AKIA", "\n".join(lines))

    def test_modified_tracked_file_with_a_key_keeps_head_version(self):
        self.commit("conf.txt", "old\n")
        self.write("conf.txt", "old\ntoken=" + k("gh", "p_", "a" * 36) + "\n")
        self.write("other.txt", "y\n")
        lines = self.pushing.push_track(self.p, self.t)
        snap = self.origin_sha("refs/heads/base-api-wip-snap")
        self.assertEqual(self.origin("show", snap + ":conf.txt").stdout, "old\n")
        self.assertIn("myapp/api: left out: conf.txt", lines)

    def test_snapshot_leaves_index_and_worktree_untouched(self):
        self.commit()
        self.write("notes.md", "ideas\n")
        self.write(".env", "TOKEN=abc\n")
        self.write("work.txt", "changed\n")
        self.wtgit("add", "notes.md")  # one staged file, others not
        idx = self.wtgit("rev-parse", "--git-path", "index").stdout.strip()
        idx = idx if os.path.isabs(idx) else os.path.join(self.wt, idx)

        def snapshot():
            with open(idx, "rb") as f:
                raw = f.read()
            return (self.wtgit("status", "--porcelain").stdout, self.wtgit("diff", "--stat").stdout,
                    self.wtgit("diff", "--cached", "--stat").stdout, raw,
                    self.read(".env"), self.read("work.txt"))
        snapshot()  # let git settle any stat refresh first
        before = snapshot()
        self.pushing.push_track(self.p, self.t)
        self.assertEqual(snapshot(), before)

    def test_committed_secret_looking_files_stay_in_the_snapshot(self):
        self.commit(".env.example", "KEY=changeme\n")
        self.commit("docs/credentials.md", "how to get credentials\n")
        self.write("notes.md", "ideas\n")
        lines = self.pushing.push_track(self.p, self.t)
        snap = self.origin_sha("refs/heads/base-api-wip-snap")
        files = self.origin("ls-tree", "-r", "--name-only", snap).stdout.split()
        self.assertIn(".env.example", files)
        self.assertIn("docs/credentials.md", files)
        self.assertFalse(any("left out" in l for l in lines), lines)
        head = self.wtgit("rev-parse", "HEAD").stdout.strip()
        self.assertEqual(self.origin("diff", "--name-only", head, snap).stdout.split(), ["notes.md"])

    def test_modified_tracked_secret_keeps_its_head_version(self):
        self.commit(".env", "OLD=1\n")
        self.write(".env", "NEW=2\n")
        self.write("notes.md", "ideas\n")
        lines = self.pushing.push_track(self.p, self.t)
        snap = self.origin_sha("refs/heads/base-api-wip-snap")
        self.assertEqual(self.origin("show", snap + ":.env").stdout, "OLD=1\n")
        self.assertIn("myapp/api: left out: .env", lines)
        self.assertEqual(self.read(".env"), "NEW=2\n")

    def test_deleted_tracked_secret_stays_in_the_snapshot(self):
        self.commit(".env", "OLD=1\n")
        os.unlink(os.path.join(self.wt, ".env"))
        self.write("notes.md", "ideas\n")
        self.pushing.push_track(self.p, self.t)
        snap = self.origin_sha("refs/heads/base-api-wip-snap")
        self.assertEqual(self.origin("show", snap + ":.env").stdout, "OLD=1\n")

    def test_secret_file_replacing_a_committed_dir(self):
        self.commit(".env/notes.txt", "kept\n")
        os.unlink(os.path.join(self.wt, ".env", "notes.txt"))
        os.rmdir(os.path.join(self.wt, ".env"))
        self.write(".env", "TOKEN=abc\n")
        self.write("notes.md", "ideas\n")
        lines = self.pushing.push_track(self.p, self.t)
        self.assertFalse(any("failed" in l for l in lines), lines)
        snap = self.origin_sha("refs/heads/base-api-wip-snap")
        self.assertIsNotNone(snap)
        self.assertEqual(self.origin("show", snap + ":.env/notes.txt").stdout, "kept\n")
        self.assertEqual(self.origin("ls-tree", "-r", "--name-only", snap).stdout.split(),
                         [".env/notes.txt", "README.md", "notes.md"])

    def test_change_to_only_a_tracked_secret_makes_no_snapshot(self):
        self.commit(".env", "OLD=1\n")
        self.write(".env", "NEW=2\n")
        lines = self.pushing.push_track(self.p, self.t)
        self.assertIn("myapp/api: left out: .env", lines)
        self.assertIsNone(self.origin_sha("refs/heads/base-api-wip-snap"))

    def test_failed_exclusion_aborts_the_snapshot(self):
        self.commit()
        self.write("notes.md", "ideas\n")
        self.write(".env", "TOKEN=abc\n")
        real = self.pushing._git

        def flaky(cwd, *args, **kw):
            if "rm" in args or "update-index" in args:
                return subprocess.CompletedProcess(args, 1, "", "fatal: boom")
            return real(cwd, *args, **kw)
        with mock.patch.object(self.pushing, "_git", flaky):
            lines = self.pushing.push_track(self.p, self.t)
        self.assertTrue(any("wip snapshot failed" in l and "boom" in l for l in lines), lines)
        self.assertFalse(any("left out" in l for l in lines), lines)
        self.assertIsNone(self.origin_sha("refs/heads/base-api-wip-snap"))

    def test_failed_write_tree_aborts_the_snapshot(self):
        self.commit()
        self.write("notes.md", "ideas\n")
        real = self.pushing._git

        def flaky(cwd, *args, **kw):
            if "write-tree" in args:
                return subprocess.CompletedProcess(args, 1, "", "fatal: no tree")
            return real(cwd, *args, **kw)
        with mock.patch.object(self.pushing, "_git", flaky):
            lines = self.pushing.push_track(self.p, self.t)
        self.assertTrue(any("wip snapshot failed" in l for l in lines), lines)
        self.assertIsNone(self.origin_sha("refs/heads/base-api-wip-snap"))

    def test_tag_named_like_the_branch_does_not_confuse_the_push(self):
        sha = self.commit()
        tgit(self.repo, "tag", "base-api", "base")
        lines = self.pushing.push_track(self.p, self.t)
        self.assertEqual(lines, ["myapp/api: pushed base-api"])
        self.assertEqual(self.origin_sha("refs/heads/base-api"), sha)

    def test_guard_accepts_slash_branches_and_git_agrees(self):
        ok = ["refs/heads/feat/api-wip-snap", "refs/heads/a/b/c-wip-snap", "refs/heads/x-wip-snap"]
        bad = ["refs/heads/main", "refs/heads/x/../main-wip-snap", "refs/tags/x-wip-snap", "refs/heads/a//b-wip-snap",
               "refs/heads/-a-wip-snap", "refs/heads/a/.b-wip-snap", "refs/heads/a b-wip-snap",
               "refs/heads/a~b-wip-snap", "refs/heads/a^b-wip-snap", "refs/heads/a:b-wip-snap",
               "refs/heads/a?b-wip-snap", "refs/heads/a*b-wip-snap", "refs/heads/a[b-wip-snap",
               "refs/heads/a\\b-wip-snap", "refs/heads/a\x01b-wip-snap", "refs/heads/-wip-snap",
               "refs/heads/a/-wip-snap", "refs/heads/feat/api", "refs/heads/a..b-wip-snap", "refs/heads/a.lock/b-wip-snap",
               "refs/heads//x-wip-snap", "refs/heads/a/-b-wip-snap"]
        for ref in ok:
            self.assertTrue(self.pushing._valid_snap_ref(ref), ref)
            self.assertEqual(tgit(self.repo, "check-ref-format", ref, check=False).returncode, 0, ref)
        for ref in bad:
            self.assertFalse(self.pushing._valid_snap_ref(ref), ref)

    def test_only_secret_changes_make_no_snapshot(self):
        self.commit()
        self.write(".env", "TOKEN=abc\n")
        lines = self.pushing.push_track(self.p, self.t)
        self.assertIn("myapp/api: left out: .env", lines)
        self.assertIsNone(self.origin_sha("refs/heads/base-api-wip-snap"))

    def test_snapshot_replaces_the_previous_snapshot(self):
        self.commit()
        self.write("notes.md", "one\n")
        self.pushing.push_track(self.p, self.t)
        first = self.origin_sha("refs/heads/base-api-wip-snap")
        self.write("notes.md", "two\n")
        self.pushing.push_track(self.p, self.t)
        self.assertNotEqual(first, self.origin_sha("refs/heads/base-api-wip-snap"))

    def test_force_push_refuses_non_snap_refs(self):
        head = self.wtgit("rev-parse", "HEAD").stdout.strip()
        before = self.origin_sha("refs/heads/base")
        for ref in ("refs/heads/base", "refs/heads/main", "refs/heads/base-api", "refs/heads/x-wip-snap/y",
                    "refs/tags/x-wip-snap", "base-wip-snap", "refs/heads/base-wip-snap-not",
                    "refs/heads/x/../main-wip-snap", "refs/tags/main-wip-snap"):
            with self.assertRaises(ValueError, msg=ref):
                self.pushing._force_push_snap(self.wt, head, ref)
        self.assertEqual(self.origin_sha("refs/heads/base"), before)
        self.pushing._force_push_snap(self.wt, head, "refs/heads/ok-wip-snap")  # the one allowed shape
        self.assertEqual(self.origin_sha("refs/heads/ok-wip-snap"), head)

    def test_missing_branch_is_skipped(self):
        tgit(self.repo, "worktree", "remove", "--force", self.wt)
        tgit(self.repo, "branch", "-D", "base-api")
        lines = self.pushing.push_track(self.p, self.t)
        self.assertEqual(len(lines), 1)
        self.assertIn("nothing to push", lines[0])

    def test_push_all_covers_registered_tracks_only(self):
        self.commit()
        self.sup.register({"name": "myapp/api", "cwd": self.wt, "kind": "track", "project": "myapp", "track": "api"})
        self.assertEqual(self.pushing.push_all(), ["myapp/api: pushed base-api"])


class SlashBranchTests(PushBase):
    API_BRANCH = "feat/api"

    def test_dirty_slash_branch_snapshot_is_pushed(self):
        self.commit()
        self.write("notes.md", "ideas\n")
        lines = self.pushing.push_track(self.p, self.t)
        self.assertIsNotNone(self.origin_sha("refs/heads/feat/api"))
        self.assertIsNotNone(self.origin_sha("refs/heads/feat/api-wip-snap"))
        self.assertTrue(any("wip snapshot -> feat/api-wip-snap" in l for l in lines), lines)


class PushCommandTests(PushBase):
    def test_command_prints_and_exits_0_or_1(self):
        self.commit()
        self.sup.register({"name": "myapp/api", "cwd": self.wt, "kind": "track", "project": "myapp", "track": "api"})
        r = self.fleet.run(["fleet", "push"])
        self.assertEqual((r.returncode, r.stdout), (0, "myapp/api: pushed base-api\n"), r.stderr)
        self.rewrite_origin_branch()
        self.commit("more.txt")
        r = self.fleet.run(["fleet", "push"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("rejected (not fast-forward)", r.stdout)

    def test_exit_1_on_failures(self):
        from fleetlib.commands import push
        for line in ("myapp/api: push failed: x", "myapp/api: wip snapshot failed: y"):
            with mock.patch.object(push.pushing, "push_all", return_value=[line]), \
                    mock.patch("builtins.print"):
                self.assertEqual(push.run([]), 1)

    def test_push_one_track_by_name(self):
        self.commit()
        r = self.fleet.run(["fleet", "push", "api"])
        self.assertEqual((r.returncode, r.stdout), (0, "myapp/api: pushed base-api\n"), r.stderr)


class PauseResumeTests(PushBase):
    def setUp(self):
        super().setUp()
        from fleetlib import tmux
        from fleetlib.commands import launch
        self.tmux = tmux
        self.gitops.ensure_worktree(self.p, self.p.tracks["types"])
        for t in self.p.tracks.values():
            self.sup.register(launch.track_record(self.p, t, {}))
        gov = os.path.join(self.fleet.home, "gov")
        os.makedirs(gov)
        self.sup.register({"name": "governor", "cwd": gov, "kind": "governor"})
        self.sup.sync()

    def test_pause_stops_tracks_marks_and_pushes_not_governor(self):
        self.commit()
        lines = self.pushing.pause_all("usage")
        live = self.tmux.windows()
        self.assertNotIn("myapp/api", live)
        self.assertNotIn("myapp/types", live)
        self.assertIn("governor", live)
        for n in ("myapp/api", "myapp/types"):
            rec = self.sup.get(n)
            self.assertEqual((rec["enabled"], rec["paused_by"]), (False, "usage"))
        gov = self.sup.get("governor")
        self.assertTrue(gov["enabled"])
        self.assertNotIn("paused_by", gov)
        self.assertIn("myapp/api: paused", lines)
        self.assertIn("myapp/api: pushed base-api", lines)
        self.assertIsNotNone(self.origin_sha("refs/heads/base-api"))

    def test_pause_twice_is_idempotent_and_keeps_first_reason(self):
        self.pushing.pause_all("usage")
        self.assertEqual(self.pushing.pause_all("manual"), ["no running tracks to pause"])
        self.assertEqual(self.sup.get("myapp/api")["paused_by"], "usage")

    def test_one_failing_track_does_not_stop_the_pause(self):
        self.commit()
        wt2 = self.project.worktree_path(self.p, self.p.tracks["types"])
        commit_file(wt2, "t.txt", "t\n", "types work")
        real = self.pushing._snapshot

        def boom(wt, branch, name, lines):
            raise ValueError("kaboom")
        real_push = self.pushing._push_track_inner

        def inner(p, t):
            if t.name == "api":
                raise RuntimeError("kaboom")
            return real_push(p, t)
        with mock.patch.object(self.pushing, "_push_track_inner", inner):
            lines = self.pushing.pause_all("usage")
        self.assertTrue(any(l.startswith("myapp/api: push failed:") and "kaboom" in l for l in lines), lines)
        self.assertIn("myapp/types: pushed base-types", lines)
        self.assertNotIn("myapp/types", self.tmux.windows())
        self.assertIsNotNone(self.origin_sha("refs/heads/base-types"))

    def test_resume_restarts_only_paused(self):
        self.sup.set_enabled("myapp/types", False)  # stopped by the human, not by a pause
        self.sup.stop("myapp/types")
        self.pushing.pause_all("usage")
        lines = self.pushing.resume_all()
        live = self.tmux.windows()
        self.assertIn("myapp/api", live)
        self.assertNotIn("myapp/types", live)
        self.assertNotIn("paused_by", self.sup.get("myapp/api"))
        self.assertTrue(self.sup.get("myapp/api")["enabled"])
        self.assertFalse(self.sup.get("myapp/types")["enabled"])
        self.assertIn("myapp/api: resumed", lines)
        self.assertFalse(any("types" in l for l in lines), lines)

    def test_resume_with_nothing_paused(self):
        self.assertEqual(self.pushing.resume_all(), ["nothing to resume"])

    def test_commands(self):
        r = self.fleet.run(["fleet", "pause"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("myapp/api: paused", r.stdout)
        self.assertNotIn("myapp/api", self.tmux.windows())
        r = self.fleet.run(["fleet", "resume"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("myapp/api: resumed", r.stdout)
        self.assertIn("myapp/api", self.tmux.windows())


class UsageGuardTests(PauseResumeTests):
    CFG = {"usage": {"warn": 80, "pause": 95}}

    def claude_calls(self):
        return [c for c in self.fleet.stub_log("claude") if c[:2] == ["-p", "/usage"]]

    def reply(self, out, code=0):
        path = os.path.join(self.fleet._stub_dir(), "claude.replies")
        if os.path.exists(path):
            os.unlink(path)
        self.fleet.set_stub("claude", out, code=code, when="/usage")

    def usage(self, s, w=10):
        self.reply(USAGE_OUT.format(s=s, w=w))

    def test_usage_finds_claude_in_local_bin_off_path(self):
        d = os.path.join(self.fleet.home, ".local", "bin")
        os.makedirs(d)
        path = os.path.join(d, "claude")
        with open(path, "w") as f:
            f.write('#!/bin/bash\nexec "%s" "$@"\n' % os.path.join(STUBS, "claude"))
        os.chmod(path, 0o755)
        self.usage(50)
        with mock.patch.dict(os.environ, {"HOME": self.fleet.home, "PATH": "/usr/bin:/bin"}):
            self.assertEqual(self.pushing._claude_usage(), 50)
        self.assertEqual(len(self.claude_calls()), 1)

    def test_parse_usage(self):
        p = self.pushing._parse_usage
        self.assertEqual(p(USAGE_OUT.format(s=41, w=83)), 83)
        self.assertEqual(p("Current session: 7% used\nCurrent week: 12% used"), 12)
        self.assertIsNone(p("nothing here"))
        self.assertEqual(p("Extra usage\n99% used\nCurrent session\n5% used"), 5)

    def test_warn_fires_once_per_crossing(self):
        self.usage(83)
        st = {}
        self.assertEqual(self.pushing.usage_guard(self.CFG, st, 1000), ["usage: 83% (warn at 80)"])
        self.assertEqual(self.pushing.usage_guard(self.CFG, st, 1700), [])
        self.assertIn("usage:warn", st["active"])
        self.usage(50)
        self.assertEqual(self.pushing.usage_guard(self.CFG, st, 2400), [])
        self.assertNotIn("usage:warn", st["active"])
        self.usage(84)
        self.assertEqual(self.pushing.usage_guard(self.CFG, st, 3100), ["usage: 84% (warn at 80)"])

    def test_pause_threshold_pauses_and_pushes(self):
        self.commit()
        self.usage(96)
        st = {}
        lines = self.pushing.usage_guard(self.CFG, st, 1000)
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("usage: 96% — paused 2 tracks, pushed "), lines)
        self.assertTrue(lines[0].endswith("resume: fleet resume"), lines)
        self.assertNotIn("myapp/api", self.tmux.windows())
        self.assertIn("governor", self.tmux.windows())
        self.assertEqual(self.sup.get("myapp/api")["paused_by"], "usage")
        self.assertIn("usage:pause", st["active"])
        self.assertIsNotNone(self.origin_sha("refs/heads/base-api"))

    def test_usage_guard_survives_a_failing_track_and_marks_pause(self):
        real_push = self.pushing._push_track_inner

        def inner(p, t):
            raise RuntimeError("kaboom")
        self.usage(97)
        st = {}
        with mock.patch.object(self.pushing, "_push_track_inner", inner):
            lines = self.pushing.usage_guard(self.CFG, st, 1000)
        self.assertEqual(len(lines), 1)
        self.assertIn("usage:pause", st["active"])
        self.assertNotIn("myapp/api", self.tmux.windows())

    def test_throttled_to_every_600_seconds(self):
        self.usage(10)
        st = {}
        self.pushing.usage_guard(self.CFG, st, 1000)
        self.assertEqual(len(self.claude_calls()), 1)
        self.assertEqual(st["last_usage_check"], 1000)
        self.pushing.usage_guard(self.CFG, st, 1599)
        self.assertEqual(len(self.claude_calls()), 1)
        self.pushing.usage_guard(self.CFG, st, 1600)
        self.assertEqual(len(self.claude_calls()), 2)

    def test_force_ignores_the_throttle(self):
        self.usage(10)
        st = {"last_usage_check": 1000}
        self.pushing.usage_guard(self.CFG, st, 1001, force=True)
        self.assertEqual(len(self.claude_calls()), 1)

    def test_claude_failure_or_garbage_invents_nothing(self):
        for code, out in ((1, "boom"), (0, "garbage")):
            self.reply(out, code)
            st = {}
            self.assertEqual(self.pushing.usage_guard(self.CFG, st, 1000), [])
            self.assertEqual(set(st.get("active", [])), set())
        self.assertIn("myapp/api", self.tmux.windows())

    def test_missing_claude_is_logged_not_raised(self):
        with mock.patch.object(self.pushing.subprocess, "run", side_effect=FileNotFoundError("claude")):
            self.assertEqual(self.pushing.usage_guard(self.CFG, {}, 1000), [])
        from fleetlib import paths
        with open(os.path.join(paths.state_dir(), "tick.log")) as f:
            self.assertIn("claude not found", f.read())

    def test_claude_timeout_is_60s_and_harmless(self):
        with mock.patch.object(self.pushing.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("claude", 60)) as m:
            self.assertEqual(self.pushing.usage_guard(self.CFG, {}, 1000), [])
        self.assertEqual(m.call_args.kwargs["timeout"], 60)
        self.assertEqual(m.call_args.args[0], ["claude", "-p", "/usage"])


class SecretsTests(unittest.TestCase):
    def setUp(self):
        import sys
        lib = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib")
        if lib not in sys.path:
            sys.path.insert(0, lib)

    def test_secret_paths(self):
        from fleetlib.secrets import is_secret_path
        for p in (".env", ".env.local", "a/.env.production", "x.pem", "a/b/server.key", "id_rsa", "id_rsa.pub",
                  "aws-credentials.json", "credentials", "cert.p12", "my_secret.txt", "secrets/db.txt"):
            self.assertTrue(is_secret_path(p), p)
        for p in ("notes.md", "src/environment.py", "keyboard.txt", "README.md", "monkey.py"):
            self.assertFalse(is_secret_path(p), p)

    def test_scan_added_lines(self):
        from fleetlib.secrets import scan_added_lines
        diff = "\n".join([
            "+++ b/x", "+ok line", "-" + k("AKIA", "ABCDEFGHIJKLMNOP"),
            "+aws=" + k("AKIA", "ABCDEFGHIJKLMNOP"), "+t=" + k("ghp_", "a" * 36),
            "+k=" + k("sk-ant-", "x" * 30), "+" + k("-----BEGIN ", "RSA PRIVATE KEY-----"),
            "+password = hunter22", "+password = abc", " context " + k("AKIA", "ABCDEFGHIJKLMNOP")])
        found = scan_added_lines(diff)
        self.assertEqual(len(found), 5, found)
        self.assertEqual(scan_added_lines("+nothing\n+to see"), [])

    def test_leak_check_uses_the_same_patterns(self):
        from fleetlib import secrets
        from tests import leak_check
        self.assertIs(leak_check.KEY_PATTERNS, secrets.KEY_PATTERNS)


class ErrLineTests(unittest.TestCase):
    def test_err_is_one_clean_line_without_credentials(self):
        import sys
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib"))
        from fleetlib import pushing
        r = types.SimpleNamespace(returncode=1, stdout="", stderr="x\nfatal: bad\x15!id / - p/t: PR #9 "
                                  "draft\u202e https://user:pw" + "@" + "host.test/r.git")
        out = pushing._err(r)
        self.assertNotIn("\x15", out)
        self.assertNotIn("pw" + "@", out)
        self.assertNotIn(" / ", out)
        self.assertNotIn("\u202e", out)
        self.assertEqual(pushing._err(types.SimpleNamespace(returncode=3, stdout="", stderr="")), "exit 3")


if __name__ == "__main__":
    unittest.main()