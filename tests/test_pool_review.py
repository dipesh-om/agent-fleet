"""Pool reviewers: read-only claude -p per PR, schema output, anything doubtful becomes ESCALATE."""
import json
import os
import subprocess
import time
from unittest import mock

from tests.helpers import FleetTestCase


class PoolReviewTest(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import investigator
        from fleetlib.pool import config, queue, review
        self.review, self.queue, self.deny = review, queue, investigator.DENY_PLAN
        self.repo = os.path.join(self.fleet.home, "wbrepo")
        self.git("init", "-q", self.repo)
        self.git("-C", self.repo, "config", "user.email", "t@example.com")
        self.git("-C", self.repo, "config", "user.name", "T")
        with open(os.path.join(self.repo, "a.txt"), "w") as f:
            f.write("one\n")
        self.git("-C", self.repo, "add", "-A")
        self.git("-C", self.repo, "commit", "-qm", "init")
        self.sha = self.git("-C", self.repo, "rev-parse", "HEAD").strip()
        self.cfg = config.load()
        self.cfg["repos"] = {"wb": {"gh": "o/wb", "path": self.repo}}

    def git(self, *a):
        return subprocess.run(["git", *a], capture_output=True, text=True, check=True).stdout

    def wait_done(self, run_id, now=None, tries=100):
        for _ in range(tries):
            r = self.review.collect(self.cfg, run_id, now or int(time.time()))
            if r is not None:
                return r
            time.sleep(0.05)
        self.fail("reviewer did not finish")

    def p(self, suffix="", sha=None):
        return os.path.join(self.queue.pool_dir(), "review", "wb-7-" + (sha or self.sha)[:8] + suffix)

    def wt(self, sha=None):
        return self.p("", sha)

    def commit2(self):
        with open(os.path.join(self.repo, "a.txt"), "a") as f:
            f.write("two\n")
        self.git("-C", self.repo, "commit", "-qam", "two")
        return self.git("-C", self.repo, "rev-parse", "HEAD").strip()

    def fake_running(self, rid, cwd, **over):
        """Make the run's meta point at a live `sleep` started in `cwd`."""
        proc = subprocess.Popen(["sleep", "30"], cwd=cwd, start_new_session=True)
        self.addCleanup(lambda: (proc.poll() is None) and proc.kill())
        self.addCleanup(proc.wait)
        meta = os.path.join(self.queue.pool_dir(), "review", rid + ".meta.json")
        with open(meta) as f:
            m = json.load(f)
        m.update(pid=proc.pid, start=self.review._proc_start(proc.pid))
        m.update(over)
        with open(meta, "w") as f:
            json.dump(m, f)
        return proc

    def argv(self):
        with open(os.path.join(self.fleet.home, ".stub", "claude.argv.wb-7-" + self.sha[:8])) as f:
            return f.read().split("\n")

    def test_sensitive_paths(self):
        s = self.review.is_sensitive
        self.assertTrue(s(["db/migrations/0001_init.sql"], [], self.cfg))
        self.assertFalse(s(["docs/x.md"], [], self.cfg))
        self.assertTrue(s(["docs/x.md"], ["security"], self.cfg))
        self.assertTrue(s(["docs/x.md"], [{"name": "Security"}], self.cfg))
        self.assertTrue(s(["docs/x.md", "apps/server/src/modules/platform/keys.ts"], [], self.cfg))
        self.assertTrue(s(["ledger/post.py"], [], self.cfg))
        self.assertTrue(s(["apps/x/payments/pay.ts"], [], self.cfg))
        self.assertTrue(s(["deploy/prod.yml"], [], self.cfg))
        self.assertTrue(s(["scripts/seed/live-load.ts"], [], self.cfg))
        self.assertFalse(s([], [], self.cfg))

    def test_start_and_collect_merge_ok(self):
        os.environ["STUB_REVIEW"] = "ok"
        rid = self.review.start(self.cfg, "wb", 7, self.sha)
        self.assertEqual(rid, "wb-7-" + self.sha[:8])
        wt = self.wt()
        self.assertTrue(os.path.isdir(wt))
        self.assertEqual(self.git("-C", wt, "rev-parse", "HEAD").strip(), self.sha)
        r = self.wait_done(rid)
        self.assertEqual(r, {"verdict": "MERGE-OK", "findings": [], "head_sha": self.sha})

    def test_worktree_is_detached(self):
        os.environ["STUB_REVIEW"] = "ok"
        rid = self.review.start(self.cfg, "wb", 7, self.sha)
        p = subprocess.run(["git", "-C", self.wt(), "symbolic-ref", "-q", "HEAD"], capture_output=True)
        self.assertNotEqual(p.returncode, 0)
        self.wait_done(rid)

    def test_reviewer_is_read_only(self):
        os.environ["STUB_REVIEW"] = "ok"
        rid = self.review.start(self.cfg, "wb", 7, self.sha)
        self.wait_done(rid)
        argv = self.argv()
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "plan")
        denied = argv[argv.index("--disallowedTools") + 1].split(",")
        for entry in self.deny:
            self.assertIn(entry, denied)
        for flag in ("-p", "--output-format", "--json-schema", "--setting-sources", "--strict-mcp-config"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--model") + 1], "opus")
        self.assertEqual(argv[argv.index("--output-format") + 1], "json")
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "user")

    def test_bad_reviewer_output_escalates(self):
        out = os.path.join(self.fleet.home, "reply.json")

        def run(text, now_offset=0, expect="ESCALATE"):
            with open(out, "w") as f:
                f.write(text)
            os.environ["STUB_REVIEW"] = out
            rid = self.review.start(self.cfg, "wb", 7, self.sha)
            r = self.wait_done(rid)
            self.assertEqual(r["verdict"], expect, r)
            self.assertNotEqual(r["verdict"], "MERGE-OK")
            self.assertEqual(r["head_sha"], self.sha)
            self.assertTrue(r["findings"] and all(isinstance(x, str) for x in r["findings"]))
            return r

        def ok(**over):
            d = {"verdict": "MERGE-OK", "findings": [], "head_sha": self.sha}
            d.update(over)
            return json.dumps({"type": "result", "structured_output": d})

        run("this is not json")
        run("")
        run(ok(head_sha="0" * 40))                      # a review of a different head
        run(ok(head_sha=self.sha[:8]))                  # a prefix is not the head
        run(ok(verdict="APPROVE"))                      # outside the enum
        run(ok(findings="fine"))                        # findings not a list
        run(ok(findings=[1]))
        run(ok(extra="x"))                              # outside the schema
        run(json.dumps({"verdict": "MERGE-OK", "findings": []}))      # head_sha missing
        run(json.dumps({"type": "result", "result": json.dumps({"verdict": "MERGE-OK", "findings": [], "head_sha": self.sha})}))
        run(json.dumps([1, 2]))
        # a CHANGES verdict for the right head passes through
        with open(out, "w") as f:
            f.write(ok(verdict="CHANGES", findings=["fix a.txt:1"]))
        rid = self.review.start(self.cfg, "wb", 7, self.sha)
        self.assertEqual(self.wait_done(rid), {"verdict": "CHANGES", "findings": ["fix a.txt:1"], "head_sha": self.sha})

    def test_timeout_by_mtime_escalates(self):
        os.environ.pop("STUB_REVIEW", None)  # the stub prints nothing
        rid = self.review.start(self.cfg, "wb", 7, self.sha)
        # still young and the process gone: no output is an escalation, not a wait
        self.assertEqual(self.wait_done(rid)["verdict"], "ESCALATE")

    def test_timeout_kills_the_live_reviewer(self):
        os.environ.pop("STUB_REVIEW", None)
        rid = self.review.start(self.cfg, "wb", 7, self.sha)
        proc = self.fake_running(rid, self.wt())
        out = self.p(".json")
        old = os.stat(out).st_mtime - 1900
        os.utime(out, (old, old))
        r = self.review.collect(self.cfg, rid, int(time.time()))
        self.assertEqual(r["verdict"], "ESCALATE")
        self.assertIn("timed out", " ".join(r["findings"]))
        self.assertEqual(r["head_sha"], self.sha)
        proc.wait(timeout=5)  # it was stopped

    def test_reused_pid_is_not_killed(self):
        os.environ.pop("STUB_REVIEW", None)
        rid = self.review.start(self.cfg, "wb", 7, self.sha)
        proc = self.fake_running(rid, self.wt(), start=1)  # a different process start time
        out = self.p(".json")
        old = os.stat(out).st_mtime - 1900
        os.utime(out, (old, old))
        r = self.review.collect(self.cfg, rid, int(time.time()))
        self.assertEqual(r["verdict"], "ESCALATE")
        time.sleep(0.2)
        self.assertIsNone(proc.poll())

    def test_process_in_another_directory_is_not_killed(self):
        os.environ.pop("STUB_REVIEW", None)
        rid = self.review.start(self.cfg, "wb", 7, self.sha)
        proc = self.fake_running(rid, self.fleet.home)  # right start time, wrong cwd
        old = os.stat(self.p(".json")).st_mtime - 1900
        os.utime(self.p(".json"), (old, old))
        self.review.collect(self.cfg, rid, int(time.time()))
        time.sleep(0.2)
        self.assertIsNone(proc.poll())

    def test_running_returns_none(self):
        os.environ.pop("STUB_REVIEW", None)
        rid = self.review.start(self.cfg, "wb", 7, self.sha)
        self.fake_running(rid, self.wt())
        self.assertIsNone(self.review.collect(self.cfg, rid, int(time.time())))
        self.assertTrue(os.path.isdir(self.wt()))

    def test_second_start_stops_the_superseded_reviewer(self):
        os.environ.pop("STUB_REVIEW", None)
        rid1 = self.review.start(self.cfg, "wb", 7, self.sha)
        old = self.fake_running(rid1, self.wt())
        sha2 = self.commit2()
        os.environ["STUB_REVIEW"] = "ok"
        rid2 = self.review.start(self.cfg, "wb", 7, sha2)
        old.wait(timeout=5)  # stopped
        self.assertNotEqual(rid1, rid2)
        self.assertFalse(os.path.exists(self.wt()))
        self.assertFalse(os.path.exists(self.p(".json")))
        self.assertTrue(os.path.isdir(self.wt(sha2)))
        # a late write by the old run goes nowhere that counts
        with open(self.p(".json"), "w") as f:
            f.write(json.dumps({"verdict": "MERGE-OK", "findings": [], "head_sha": self.sha}))
        r = self.review.collect(self.cfg, rid1, int(time.time()))
        self.assertEqual(r["verdict"], "ESCALATE")
        r2 = self.wait_done(rid2)
        self.assertEqual(r2, {"verdict": "MERGE-OK", "findings": [], "head_sha": sha2})

    def test_reviewer_clone_shares_no_refs_with_the_repo(self):
        os.environ["STUB_REVIEW"] = "ok"
        rid = self.review.start(self.cfg, "wb", 7, self.sha)
        wt = self.wt()
        self.assertTrue(os.path.isdir(os.path.join(wt, ".git")))  # a clone, not a linked worktree
        self.git("-C", wt, "update-ref", "refs/heads/evil", "HEAD")
        self.git("-C", wt, "tag", "evil-tag")
        refs = self.git("-C", self.repo, "for-each-ref")
        self.assertNotIn("evil", refs)
        self.assertEqual(self.git("-C", self.repo, "worktree", "list").count("\n"), 1)
        self.wait_done(rid)

    def test_clone_has_the_base_ref_and_a_diff_against_it(self):
        bare = os.path.join(self.fleet.home, "origin.git")
        self.git("init", "-q", "--bare", "-b", "main", bare)
        self.git("-C", self.repo, "branch", "-M", "main")
        self.git("-C", self.repo, "remote", "add", "origin", bare)
        self.git("-C", self.repo, "push", "-q", "origin", "main")
        self.git("-C", self.repo, "fetch", "-q", "origin")
        self.git("-C", self.repo, "checkout", "-q", "-b", "feat")
        sha2 = self.commit2()
        run = self.review.start(self.cfg, "wb", 7, sha2)
        wt = os.path.join(self.queue.pool_dir(), "review", run)
        self.addCleanup(lambda: self.wait_done(run))
        self.git("-C", wt, "rev-parse", "--verify", "refs/remotes/origin/main")
        self.assertIn("a.txt", self.git("-C", wt, "diff", "--name-only", "origin/main...HEAD"))
        self.assertEqual(self.git("-C", wt, "remote").strip(), "")

    def _origin(self):
        bare = os.path.join(self.fleet.home, "origin.git")
        self.git("init", "-q", "--bare", "-b", "main", bare)
        self.git("-C", self.repo, "branch", "-M", "main")
        self.git("-C", self.repo, "remote", "add", "origin", bare)
        self.git("-C", self.repo, "push", "-q", "origin", "main")
        self.git("-C", self.repo, "fetch", "-q", "origin")
        return bare

    def test_stale_local_base_is_refreshed_before_the_clone(self):
        bare = self._origin()
        # origin/main moves on (another clone pushes), the source repo's remote-tracking ref is now stale
        other = os.path.join(self.fleet.home, "other")
        self.git("clone", "-q", bare, other)
        self.git("-C", other, "config", "user.email", "t@example.com")
        self.git("-C", other, "config", "user.name", "T")
        with open(os.path.join(other, "b.txt"), "w") as f:
            f.write("b\n")
        self.git("-C", other, "add", "-A")
        self.git("-C", other, "commit", "-qm", "main moved")
        self.git("-C", other, "push", "-q", "origin", "main")
        new_main = self.git("-C", other, "rev-parse", "HEAD").strip()
        self.git("-C", self.repo, "checkout", "-q", "-b", "feat")
        sha2 = self.commit2()
        run = self.review.start(self.cfg, "wb", 7, sha2, "main")
        wt = os.path.join(self.queue.pool_dir(), "review", run)
        self.addCleanup(lambda: self.wait_done(run))
        self.assertEqual(self.git("-C", wt, "rev-parse", "refs/remotes/origin/main").strip(), new_main)

    def test_stacked_base_is_fetched_and_in_the_brief(self):
        bare = self._origin()
        self.git("-C", self.repo, "checkout", "-q", "-b", "stack-1")
        self.commit2()
        self.git("-C", self.repo, "push", "-q", "origin", "stack-1")
        self.git("-C", self.repo, "checkout", "-q", "-b", "stack-2")
        with open(os.path.join(self.repo, "c.txt"), "w") as f:
            f.write("c\n")
        self.git("-C", self.repo, "add", "-A")
        self.git("-C", self.repo, "commit", "-qm", "top")
        sha3 = self.git("-C", self.repo, "rev-parse", "HEAD").strip()
        self.git("-C", self.repo, "update-ref", "-d", "refs/remotes/origin/stack-1")  # not known locally
        run = self.review.start(self.cfg, "wb", 7, sha3, "stack-1")
        wt = os.path.join(self.queue.pool_dir(), "review", run)
        self.addCleanup(lambda: self.wait_done(run))
        names = self.git("-C", wt, "diff", "--name-only", "origin/stack-1...HEAD").split()
        self.assertEqual(names, ["c.txt"])  # only the top PR's change, not the whole stack
        os.environ["STUB_REVIEW"] = "ok"
        self.wait_done(run)
        with open(os.path.join(self.fleet.home, ".stub", "claude.argv." + run)) as f:
            argv = f.read()
        self.assertIn("origin/stack-1...HEAD", argv)
        self.assertNotIn("origin/main", argv)

    def test_reviewer_env_has_an_empty_private_gh_config_dir(self):
        seen = []
        real = subprocess.Popen

        def spy(*a, **k):
            if a[0][0] != "git":
                gh = k["env"].get("GH_CONFIG_DIR")
                seen.append((gh, os.path.isdir(gh or ""), os.listdir(gh) if gh and os.path.isdir(gh) else None))
            return real(*a, **k)
        os.environ["STUB_REVIEW"] = "ok"
        os.environ["GH_CONFIG_DIR"] = "/real/gh/login"
        self.addCleanup(os.environ.pop, "GH_CONFIG_DIR", None)
        with mock.patch("fleetlib.pool.review.subprocess.Popen", spy):
            run = self.review.start(self.cfg, "wb", 7, self.sha)
        gh = seen[0][0]
        self.assertNotEqual(gh, "/real/gh/login")
        self.assertEqual(seen[0][1:], (True, []))
        self.assertTrue(gh.startswith(os.path.join(self.queue.pool_dir(), "review")))
        self.wait_done(run)
        self.assertFalse(os.path.exists(gh))  # cleaned up with the run

    def test_dotfile_patterns_match_and_dot_slash_is_stripped(self):
        cfg = {"sensitive_paths": [".github/**", "db/migrations/**"]}
        self.assertTrue(self.review.is_sensitive([".github/workflows/x.yml"], [], cfg))
        self.assertTrue(self.review.is_sensitive(["./db/migrations/x.sql"], [], cfg))
        self.assertFalse(self.review.is_sensitive(["github/workflows/x.yml"], [], cfg))

    def test_bad_base_ref_is_refused(self):
        for bad in ("", "--upload-pack=x", "a..b", "x y", "-x"):
            with self.assertRaises(self.review.ReviewError):
                self.review.start(self.cfg, "wb", 7, self.sha, bad)

    def test_unfetchable_base_is_an_error_not_a_stale_diff(self):
        self._origin()
        with self.assertRaises(self.review.ReviewError):
            self.review.start(self.cfg, "wb", 7, self.sha, "no-such-branch")

    def test_meta_write_failure_kills_the_reviewer(self):
        procs = []
        real = subprocess.Popen

        def spy(*a, **k):
            p = real(*a, **k)
            if a[0][0] != "git":
                procs.append(p)
            return p
        with mock.patch("fleetlib.pool.review.subprocess.Popen", spy), \
                mock.patch("fleetlib.pool.review.json.dump", side_effect=OSError("disk full")):
            with self.assertRaises(self.review.ReviewError):
                self.review.start(self.cfg, "wb", 7, self.sha)
        self.assertEqual(len(procs), 1)
        self.assertIsNotNone(procs[0].poll())
        self.assertFalse(os.path.exists(self.wt()))

    def test_bad_ids_and_repo_keys(self):
        for rid in ("wb/../x-7-deadbeef", "../wb-7-deadbeef", "wb-7-DEADBEEF", "wb-7-deadbee", "wb 7-deadbeef"):
            self.assertEqual(self.review.collect(self.cfg, rid, int(time.time()))["verdict"], "ESCALATE", rid)
        for key in ("../x", "a/b", "..", ".hidden", ""):
            self.cfg["repos"][key] = {"path": self.repo}
            with self.assertRaises(self.review.ReviewError):
                self.review.start(self.cfg, key, 7, self.sha)

    def test_collect_removes_worktree(self):
        os.environ["STUB_REVIEW"] = "ok"
        rid = self.review.start(self.cfg, "wb", 7, self.sha)
        self.assertTrue(os.path.isdir(self.wt()))
        self.wait_done(rid)
        self.assertFalse(os.path.exists(self.wt()))

    def test_unknown_run_escalates(self):
        r = self.review.collect(self.cfg, "wb-9-deadbeef", int(time.time()))
        self.assertEqual(r["verdict"], "ESCALATE")
        self.assertEqual(r["head_sha"], "deadbeef")
        r = self.review.collect(self.cfg, "garbage", int(time.time()))
        self.assertEqual(r["verdict"], "ESCALATE")

    def test_start_fails_on_unknown_commit(self):
        with self.assertRaises(self.review.ReviewError):
            self.review.start(self.cfg, "wb", 7, "f" * 40)
        with self.assertRaises(self.review.ReviewError):
            self.review.start(self.cfg, "nope", 7, self.sha)
