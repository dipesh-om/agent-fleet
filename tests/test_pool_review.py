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

    def wt(self):
        return os.path.join(self.queue.pool_dir(), "review", "wb-7")

    def argv(self):
        with open(os.path.join(self.fleet.home, ".stub", "claude.argv.wb-7")) as f:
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
        out = os.path.join(self.queue.pool_dir(), "review", "wb-7.json")
        # still young and the process gone: no output is an escalation, not a wait
        r = self.wait_done(rid)
        self.assertEqual(r["verdict"], "ESCALATE")
        # a process that is still alive and past 30 min escalates, and is stopped
        proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(proc.kill)
        meta = os.path.join(self.queue.pool_dir(), "review", "wb-7.meta.json")
        with open(meta) as f:
            m = json.load(f)
        m["pid"] = proc.pid
        with open(meta, "w") as f:
            json.dump(m, f)
        old = os.stat(out).st_mtime - 1900
        os.utime(out, (old, old))
        r = self.review.collect(self.cfg, rid, int(time.time()))
        self.assertEqual(r["verdict"], "ESCALATE")
        self.assertIn("timed out", " ".join(r["findings"]))
        self.assertEqual(r["head_sha"], self.sha)

    def test_running_returns_none(self):
        os.environ.pop("STUB_REVIEW", None)
        rid = self.review.start(self.cfg, "wb", 7, self.sha)
        proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(proc.kill)
        meta = os.path.join(self.queue.pool_dir(), "review", "wb-7.meta.json")
        with open(meta) as f:
            m = json.load(f)
        m["pid"] = proc.pid
        with open(meta, "w") as f:
            json.dump(m, f)
        self.assertIsNone(self.review.collect(self.cfg, rid, int(time.time())))
        self.assertTrue(os.path.isdir(self.wt()))

    def test_collect_removes_worktree(self):
        os.environ["STUB_REVIEW"] = "ok"
        rid = self.review.start(self.cfg, "wb", 7, self.sha)
        self.assertTrue(os.path.isdir(self.wt()))
        self.wait_done(rid)
        self.assertFalse(os.path.exists(self.wt()))
        self.assertNotIn("review", self.git("-C", self.repo, "worktree", "list"))

    def test_unknown_run_escalates(self):
        r = self.review.collect(self.cfg, "wb-9-deadbeef", int(time.time()))
        self.assertEqual(r["verdict"], "ESCALATE")
        r = self.review.collect(self.cfg, "garbage", int(time.time()))
        self.assertEqual(r["verdict"], "ESCALATE")

    def test_start_fails_on_unknown_commit(self):
        with self.assertRaises(self.review.ReviewError):
            self.review.start(self.cfg, "wb", 7, "f" * 40)
        with self.assertRaises(self.review.ReviewError):
            self.review.start(self.cfg, "nope", 7, self.sha)
