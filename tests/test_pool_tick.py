"""Pool dispatcher tick: end to end with the gh stub, a patched lane-state source and fake deliver/review modules."""
import json
import os
import sys
import time
import types
from unittest import mock

from tests.helpers import FleetTestCase

NOW = int(time.time())


class FakeDeliver(types.ModuleType):
    def __init__(self, result=(True, "sent")):
        super().__init__("fleetlib.pool.deliver")
        self.calls, self.result = [], result

    def send(self, db, lane, text, now, kind):
        self.calls.append({"lane": lane, "text": text, "kind": kind})
        return self.result

    def of(self, kind):
        return [c for c in self.calls if c["kind"] == kind]


class FakeReview(types.ModuleType):
    def __init__(self):
        super().__init__("fleetlib.pool.review")
        from fleetlib.pool.review import ReviewError
        self.started, self.results, self.ReviewError = [], {}, ReviewError

    def is_sensitive(self, files, labels, cfg):
        return "security" in labels or any(f.startswith("db/migrations/") for f in files)

    def start(self, cfg, repo_key, pr, head_sha, base_ref="main"):
        self.bases = getattr(self, "bases", []) + [base_ref]
        run = "%s-%d-%s" % (repo_key, pr, head_sha[:8])
        self.started.append((repo_key, pr, head_sha))
        return run

    def collect(self, cfg, run_id, now):
        return self.results.get(run_id)


class FakeReasons(types.ModuleType):

    class Reason:
        def __init__(self, code, detail, action, owner, escalate_after_min):
            self.code, self.detail, self.action = code, detail, action
            self.owner, self.escalate_after_min = owner, escalate_after_min

    def __init__(self):
        super().__init__("fleetlib.reasons")
        from fleetlib.reasons import Facts   # the real dataclass: an unknown keyword must fail here as it does in production
        self.Facts = Facts
        self.seen = []

    def classify(self, f):
        self.seen.append(f)
        return self.Reason("no_work", "nothing ready", "claim", "wb-watch", 0)

    def track(self, state, lane, reason, now):
        return state.setdefault(lane, {"code": reason.code, "since": now - 100})


class FakeMetrics(types.ModuleType):
    def __init__(self, fail=False):
        super().__init__("fleetlib.pool.metrics")
        self.days, self.fail = [], fail

    def record_idle(self, *a):
        pass

    def record_stall(self, *a):
        pass

    def daily(self, db, day, cfg=None):
        self.days.append(day)
        if self.fail:
            raise RuntimeError("metrics boom")
        return {"day": day}


class PoolTickTest(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib.pool import config, lanes, queue, tick
        self.tick, self.queue, self.lanes, self.config = tick, queue, lanes, config
        h = self.fleet.home
        self.wt = {n: os.path.join(h, "wt", n) for n in ("a", "b")}
        for p in self.wt.values():
            os.makedirs(p)
        self.alerts = os.path.join(h, "coord", "inbox")
        self.capfile = os.path.join(h, "coord", "cap.json")
        os.makedirs(os.path.dirname(self.capfile))
        os.makedirs(queue.pool_dir(), exist_ok=True)
        with open(os.path.join(queue.pool_dir(), "pool.yaml"), "w") as f:
            json.dump({"mode": "live", "repos": {"wb": {"gh": "o/wb", "path": "~"}},
                       "lanes": {n: {"repos": ["wb"], "worktree": self.wt[n]} for n in self.wt},
                       "cap_file": self.capfile, "alerts_dir": self.alerts, "max_reviewers": 3}, f)
        self.cfg = config.load()
        self.db = queue.open_db()
        self.deliver, self.review = FakeDeliver(), FakeReview()
        self.states = {}
        self.write_cap(16)
        self.fleet.set_stub("gh", stdout="[]", when="pr list")

    # -- helpers
    def write_cap(self, cap, since=None):
        with open(self.capfile, "w") as f:
            json.dump({"cap": cap, "load": 1.0, "since": NOW if since is None else since}, f)

    def lane(self, name, status="idle", idle_s=600, grew=False):
        self.states[name] = self.lanes.LaneState(name, status, "sid-" + name, self.wt[name], grew, idle_s)

    def add(self, n, state="todo", **fields):
        tid = "T%d" % n
        self.queue.upsert_task(self.db, tid, "p", "wb", "Task %d" % n, "p.md", "### x", [])
        if state != "todo" or fields:
            self.queue.set_state(self.db, tid, state, **fields)
        return tid

    def pr_green(self, n=7, files=(), labels=(), head="abc12345def", checks="green", api=None):
        """Rewrite the gh stub replies. First match wins, so the specific ones come first."""
        self.gh = {"files": list(files), "labels": list(labels), "head": head, "checks": checks, "api": api}
        self.gh_flush()

    def gh_flush(self):
        g = self.gh
        rows = [("pr list", "[]", 0)]
        if g.get("base"):
            rows.append(("baseRefName", json.dumps({"baseRefName": g["base"]}), 0))
        rows += [("headRefOid", json.dumps({"headRefOid": g["head"]}), 0)]
        if g["api"] is not None:
            rows.append(("pr diff", "\n".join(g["api"]) + "\n", 0))
        state = "SUCCESS" if g["checks"] == "green" else "FAILURE"
        rows.append(("pr checks", json.dumps([{"state": state}, {"state": "SKIPPED"}]), 0))
        rows.append(("pr view", json.dumps({"files": [{"path": f} for f in g["files"]],
                                            "labels": [{"name": x} for x in g["labels"]]}), 0))
        with open(os.path.join(self.fleet.home, ".stub", "gh.replies"), "w") as f:
            for when, out, code in rows:
                f.write(json.dumps({"when": when, "stdout": out, "code": code}) + "\n")

    def run_tick(self, mode="live", now=NOW, fake=True, **extra):
        mods = {"fleetlib.pool.deliver": self.deliver, "fleetlib.pool.review": self.review,
                "fleetlib.pool.metrics": None, "fleetlib.reasons": None} if fake else {}
        mods.update(extra)
        with mock.patch.dict(sys.modules, mods), \
                mock.patch.object(self.lanes, "states", lambda cfg, now, **kw: dict(self.states)):
            return self.tick.run(now, mode)

    def gh_argv(self):
        return [" ".join(a) for a in self.fleet.stub_log("gh")]

    def log_text(self):
        try:
            with open(os.path.join(self.queue.pool_dir(), "tick.log")) as f:
                return f.read()
        except OSError:
            return ""

    # -- the ten named tests
    def test_idle_lane_gets_claim_and_card(self):
        self.lane("a")
        tid = self.add(1)
        self.run_tick()
        row = self.queue.get(self.db, tid)
        self.assertEqual((row["state"], row["owner"]), ("claimed", "a"))
        self.assertGreater(row["lease_until"], NOW)
        cards = self.deliver.of("card")
        self.assertEqual([c["lane"] for c in cards], ["a"])
        self.assertIn("T1", cards[0]["text"])
        with open(os.path.join(self.wt["a"], ".claude", "task-card.md")) as f:
            self.assertIn("T1", f.read())

    def test_busy_lane_not_pushed(self):
        self.lane("a", "busy", 0, grew=True)
        self.lane("b", "idle", 100)  # idle, but under 5 minutes
        tid = self.add(1)
        self.run_tick()
        self.assertEqual(self.queue.get(self.db, tid)["state"], "todo")
        self.assertEqual(self.deliver.of("card"), [])

    def test_cap_blocks_push(self):
        self.write_cap(1)
        self.lane("a", "busy", 0, grew=True)
        self.lane("b")
        tid = self.add(1)
        self.run_tick()
        self.assertEqual(self.queue.get(self.db, tid)["state"], "todo")
        self.assertEqual(self.deliver.of("card"), [])

    def test_down_lane_is_not_pushed_and_claim_expires(self):
        self.lane("a", "down", 0)
        held = self.add(1, "claimed", owner="a", lease_until=NOW - 5)
        spare = self.add(2)
        self.run_tick()
        row = self.queue.get(self.db, held)
        self.assertEqual((row["state"], row["owner"], row["attempts"]), ("todo", None, 1))
        self.assertEqual(self.queue.get(self.db, spare)["state"], "todo")
        self.assertEqual(self.deliver.of("card"), [])
        self.assertEqual(self.deliver.of("fixes"), [])

    def test_down_lane_holding_changes_emits_event_and_keeps_task(self):
        self.lane("a", "down", 0)
        tid = self.add(1, "changes", owner="a", lease_until=NOW - 5)
        self.run_tick()
        self.assertEqual(self.queue.get(self.db, tid)["state"], "changes")
        msgs = [c["text"] for c in self.deliver.of("coordinator")]
        self.assertEqual(len(msgs), 1)
        self.assertIn("lane a down holding changes task T1", msgs[0])
        self.run_tick(now=NOW + 60)  # not repeated every minute
        self.assertEqual(len(self.deliver.of("coordinator")), 1)

    def test_changes_routed_to_owner(self):
        self.lane("a", "busy", 0, grew=True)
        tid = self.add(1, "pr_open", owner="a", pr=7, head_sha="abc12345def")
        self.pr_green()
        self.run_tick()
        self.assertEqual(self.review.started, [("wb", 7, "abc12345def")])
        self.review.results["wb-7-abc12345"] = {"verdict": "CHANGES", "findings": ["fix the x", "add test"],
                                                "head_sha": "abc12345def"}
        self.run_tick(now=NOW + 60)
        row = self.queue.get(self.db, tid)
        self.assertEqual(row["state"], "changes")
        self.assertEqual(json.loads(row["note"]), ["fix the x", "add test"])
        fixes = self.deliver.of("fixes")
        self.assertEqual([c["lane"] for c in fixes], ["a"])
        self.assertIn("fix the x", fixes[0]["text"])
        comments = [a for a in self.gh_argv() if a.startswith("pr comment 7")]
        self.assertEqual(len(comments), 1)
        self.assertIn("CHANGES", comments[0])

    def test_ready_to_merge_event_never_merges(self):
        self.lane("a", "busy", 0, grew=True)
        self.add(1, "pr_open", owner="a", pr=7, head_sha="abc12345def")
        self.pr_green()
        self.run_tick()
        self.review.results["wb-7-abc12345"] = {"verdict": "MERGE-OK", "findings": [], "head_sha": "abc12345def"}
        self.run_tick(now=NOW + 60)
        msgs = [c["text"] for c in self.deliver.of("coordinator")]
        self.assertEqual(len(msgs), 1)
        self.assertIn("ready to merge: #7 T1", msgs[0])
        argv = self.gh_argv()
        subcmds = [a.split()[:2] for a in argv]
        self.assertFalse([c for c in subcmds if c[1:] and c[1] in ("merge", "review")] or
                         [a for a in argv if " --approve" in a or a.startswith("pr merge")], argv)
        self.assertEqual(len([a for a in argv if a.startswith("pr comment 7")]), 1)

    def test_head_moved_discards_review(self):
        self.lane("a", "busy", 0, grew=True)
        tid = self.add(1, "pr_open", owner="a", pr=7, head_sha="abc12345def")
        self.pr_green()
        self.run_tick()
        self.queue.set_state(self.db, tid, "pr_open", head_sha="ffff0000aaa")
        self.review.results["wb-7-abc12345"] = {"verdict": "MERGE-OK", "findings": [], "head_sha": "abc12345def"}
        self.run_tick(now=NOW + 60)
        self.assertEqual(self.deliver.of("coordinator"), [])
        self.assertEqual([a for a in self.gh_argv() if a.startswith("pr comment")], [])

    def test_escalate_event(self):
        self.lane("a", "busy", 0, grew=True)
        self.add(1, "pr_open", owner="a", pr=7, head_sha="abc12345def")
        self.pr_green()
        self.run_tick()
        self.review.results["wb-7-abc12345"] = {"verdict": "ESCALATE", "findings": ["bad json"], "head_sha": "abc12345def"}
        self.run_tick(now=NOW + 60)
        self.assertIn("review escalated: #7 T1: bad json", self.deliver.of("coordinator")[0]["text"])

    def test_sensitive_pr_not_reviewed(self):
        self.lane("a", "busy", 0, grew=True)
        self.add(1, "pr_open", owner="a", pr=7, head_sha="abc12345def")
        self.pr_green(files=["db/migrations/0001_init.sql"])
        self.run_tick()
        self.assertEqual(self.review.started, [])
        self.assertIn("review needed (sensitive): #7 T1", self.deliver.of("coordinator")[0]["text"])

    def test_shadow_mode_acts_on_nothing(self):
        self.lane("a")
        self.lane("b", "busy", 0, grew=True)
        tid = self.add(1)
        self.add(2, "pr_open", owner="b", pr=7, head_sha="abc12345def")
        self.pr_green()
        self.review.results["wb-7-abc12345"] = {"verdict": "CHANGES", "findings": ["x"], "head_sha": "abc12345def"}
        self.run_tick("shadow")
        self.assertEqual(self.queue.get(self.db, "T2")["state"], "pr_open")
        for f in ("reviews.json", "hooks.json"):
            self.assertFalse(os.path.exists(os.path.join(self.queue.pool_dir(), f)), f)
        self.assertEqual(self.queue.get(self.db, tid)["state"], "todo")
        self.assertEqual(self.deliver.calls, [])
        self.assertEqual(self.review.started, [])
        self.assertEqual([a for a in self.gh_argv() if a.startswith("pr comment")], [])
        self.assertFalse(os.path.exists(os.path.join(self.wt["a"], ".claude")))
        log = self.log_text()
        self.assertIn("would claim T1 for a", log)
        self.assertIn("would start review #7", log)

    def test_pause_stops_claims_pushes_reviews(self):
        self.lane("a")
        self.lane("b", "busy", 0, grew=True)
        tid = self.add(1)
        self.add(2, "pr_open", owner="b", pr=7, head_sha="abc12345def")
        self.add(3, "claimed", owner="b", lease_until=NOW - 5)
        self.pr_green()
        open(os.path.join(self.queue.pool_dir(), "paused"), "w").close()
        self.run_tick()
        self.assertEqual(self.queue.get(self.db, tid)["state"], "todo")
        self.assertEqual(self.queue.get(self.db, "T3")["state"], "claimed")  # no expiry while paused
        self.assertEqual((self.deliver.calls, self.review.started), ([], []))
        self.assertIn("paused", self.log_text())
        os.unlink(os.path.join(self.queue.pool_dir(), "paused"))
        self.run_tick(now=NOW + 60)
        self.assertEqual(self.queue.get(self.db, tid)["state"], "claimed")

    def test_one_coordinator_message_per_tick(self):
        self.lane("a", "down", 0)
        self.add(1, "changes", owner="a")
        self.add(2, "claimed", owner="a", lease_until=NOW - 5)
        self.queue.set_state(self.db, "T2", "claimed", attempts=1)
        self.add(3, "pr_open", owner="a", pr=7, head_sha="abc12345def")
        self.pr_green(files=["db/migrations/x.sql"])
        self.run_tick()
        msgs = self.deliver.of("coordinator")
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["lane"], "coordinator")
        self.assertGreaterEqual(msgs[0]["text"].count(" / "), 2)
        self.assertIn("blocked: T2 after 2 expired leases", msgs[0]["text"])

    # -- further behaviour
    def test_coordinator_delivery_failure_writes_alert_file(self):
        self.deliver.result = (False, "down")
        self.lane("a", "down", 0)
        self.add(1, "changes", owner="a")
        self.run_tick()
        files = os.listdir(self.alerts)
        self.assertEqual(len(files), 1)
        self.assertRegex(files[0], r"^\d{4}-pool\.md$")
        with open(os.path.join(self.alerts, files[0])) as f:
            self.assertIn("lane a down holding changes task T1", f.read())

    def test_lease_renewed_when_transcript_grew(self):
        self.lane("a", "busy", 0, grew=True)
        self.lane("b", "busy", 0, grew=False)
        self.add(1, "claimed", owner="a", lease_until=NOW + 10)
        self.add(2, "claimed", owner="b", lease_until=NOW + 10)
        self.run_tick()
        self.assertEqual(self.queue.get(self.db, "T1")["lease_until"], NOW + self.queue.LEASE_S)
        self.assertEqual(self.queue.get(self.db, "T2")["lease_until"], NOW + 10)

    def test_step_failure_is_isolated(self):
        self.lane("a")
        tid = self.add(1)
        with mock.patch("fleetlib.pool.ghsync.sync", side_effect=RuntimeError("boom")):
            self.run_tick()
        self.assertEqual(self.queue.get(self.db, tid)["state"], "claimed")
        self.assertIn("ghsync failed", self.log_text())
        self.assertIn("boom", self.log_text())

    def test_missing_modules_are_skipped_not_fatal(self):
        self.lane("a")
        tid = self.add(1)
        with mock.patch.object(self.tick, "_mod", lambda name: None):
            self.run_tick(fake=False)
        self.assertEqual(self.queue.get(self.db, tid)["state"], "todo")
        self.assertIn("skipped: deliver not installed", self.log_text())

    def test_stale_cap_file_falls_back_to_loadavg(self):
        self.write_cap(16, since=NOW - 3600)
        with mock.patch("os.getloadavg", return_value=(30.0, 0, 0)):
            self.assertEqual(self.tick.read_cap(self.cfg, NOW), 3)
        with mock.patch("os.getloadavg", return_value=(41.0, 0, 0)):
            self.assertEqual(self.tick.read_cap(self.cfg, NOW), 1)
        with mock.patch("os.getloadavg", return_value=(10.0, 0, 0)):
            self.assertEqual(self.tick.read_cap(self.cfg, NOW), 16)
        with mock.patch("os.getloadavg", return_value=(20.0, 0, 0)):
            self.assertEqual(self.tick.read_cap(self.cfg, NOW), 8)
        self.write_cap(5)
        self.assertEqual(self.tick.read_cap(self.cfg, NOW), 5)
        os.unlink(self.capfile)
        with mock.patch("os.getloadavg", return_value=(30.0, 0, 0)):
            self.assertEqual(self.tick.read_cap(self.cfg, NOW), 3)

    def test_busy_but_quiet_event_without_reasons_module(self):
        self.lane("a", "busy", 0, grew=False)
        self.run_tick(now=NOW)
        self.assertEqual(self.deliver.of("coordinator"), [])
        self.run_tick(now=NOW + 15 * 60)
        self.assertEqual(self.deliver.of("coordinator"), [])
        self.run_tick(now=NOW + 25 * 60)
        msgs = self.deliver.of("coordinator")
        self.assertEqual(len(msgs), 1)
        self.assertIn("lane a: busy but quiet", msgs[0]["text"])

    def test_dry_mode_writes_nothing(self):
        home = self.fleet.home
        import shutil
        shutil.rmtree(os.path.join(home, "fleet"))
        self.lane("a")
        before = sorted(os.path.join(d, f) for d, _, fs in os.walk(home) for f in fs + [""])
        out = []
        with mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))):
            self.run_tick("dry")
        after = sorted(os.path.join(d, f) for d, _, fs in os.walk(home) for f in fs + [""])
        self.assertEqual(before, after)
        self.assertFalse(os.path.exists(os.path.join(home, "fleet")))
        self.assertEqual(self.deliver.calls, [])

    def test_dry_mode_prints_plan_with_existing_queue(self):
        self.lane("a")
        self.add(1)
        db_before = self.queue.get(self.db, "T1")["state"]
        out = []
        with mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))):
            self.run_tick("dry")
        self.assertTrue(any("would claim T1 for a" in x for x in out), out)
        self.assertEqual(self.queue.get(self.db, "T1")["state"], db_before)
        self.assertEqual(self.log_text(), "")

    # -- review round 2
    def start_review(self, n=1, **gh):
        self.lane("a", "busy", 0, grew=True)
        self.add(n, "pr_open", owner="a", pr=7, head_sha="abc12345def")
        self.pr_green(**gh)
        self.run_tick()
        self.assertEqual(len(self.review.started), 1)

    def finish(self, verdict="MERGE-OK", findings=(), head="abc12345def", now=NOW + 60):
        res = {"verdict": verdict, "findings": list(findings)}
        if head is not None:
            res["head_sha"] = head
        self.review.results["wb-7-abc12345"] = res
        self.run_tick(now=now)

    def comments(self):
        return [a for a in self.gh_argv() if a.startswith("pr comment")]

    def test_done_is_persisted_so_no_second_review(self):
        self.start_review()
        self.finish()
        self.assertEqual(len(self.comments()), 1)
        self.run_tick(now=NOW + 120)
        self.run_tick(now=NOW + 180)
        self.assertEqual(len(self.review.started), 1)
        self.assertEqual(len(self.comments()), 1)
        with open(os.path.join(self.queue.pool_dir(), "reviews.json")) as f:
            self.assertIn("T1@abc12345def", json.load(f)["done"])

    def test_push_delivery_failure_releases_claim_without_attempt(self):
        self.deliver.result = (False, "down")
        self.lane("a")
        tid = self.add(1)
        self.run_tick()
        row = self.queue.get(self.db, tid)
        self.assertEqual((row["state"], row["owner"], row["lease_until"], row["attempts"]), ("todo", None, None, 0))
        self.assertIn("released", self.log_text())

    def test_fixes_delivery_failure_event_and_retry(self):
        self.start_review()
        self.deliver.result = (False, "busy")
        self.finish("CHANGES", ["fix x"])
        self.assertEqual(self.queue.get(self.db, "T1")["state"], "changes")
        self.assertIn("could not deliver fixes to a for #7 T1", self.deliver.of("coordinator")[0]["text"])
        n_fix = len(self.deliver.of("fixes"))
        self.lane("a", "idle", 900, grew=False)
        self.deliver.result = (True, "sent")
        self.run_tick(now=NOW + 120)
        self.assertEqual(len(self.deliver.of("fixes")), n_fix + 1)
        self.run_tick(now=NOW + 180)  # delivered: no more retries
        self.assertEqual(len(self.deliver.of("fixes")), n_fix + 1)

    def test_head_moved_on_github_at_finish_discards(self):
        self.start_review()
        self.gh["head"] = "moved000000"
        self.gh_flush()
        self.finish()
        self.assertEqual(self.deliver.of("coordinator"), [])
        self.assertEqual(self.comments(), [])

    def test_missing_head_sha_in_result_escalates(self):
        self.start_review()
        self.finish("MERGE-OK", head=None)
        text = self.deliver.of("coordinator")[0]["text"]
        self.assertIn("review escalated: #7 T1", text)
        self.assertNotIn("ready to merge", text)

    def test_red_checks_at_finish_no_ready_event(self):
        self.start_review()
        self.gh["checks"] = "red"
        self.gh_flush()
        self.finish()
        self.assertEqual(self.deliver.of("coordinator"), [])

    def test_hundred_file_pr_is_sensitive_without_api(self):
        self.lane("a", "busy", 0, grew=True)
        self.add(1, "pr_open", owner="a", pr=7, head_sha="abc12345def")
        self.pr_green(files=["src/f%d.py" % i for i in range(100)])
        self.run_tick()
        self.assertEqual(self.review.started, [])
        self.assertIn("review needed (sensitive): #7 T1", self.deliver.of("coordinator")[0]["text"])

    def test_paginated_file_list_finds_migration(self):
        self.lane("a", "busy", 0, grew=True)
        self.add(1, "pr_open", owner="a", pr=7, head_sha="abc12345def")
        files = ["src/f%d.py" % i for i in range(100)] + ["db/migrations/x.sql"]
        self.pr_green(files=files[:100], api=files)
        self.run_tick()
        self.assertEqual(self.review.started, [])
        self.assertIn("review needed (sensitive)", self.deliver.of("coordinator")[0]["text"])
        self.assertTrue([a for a in self.gh_argv() if a.startswith("pr diff 7 -R o/wb --name-only")])

    def test_sensitive_verdict_cached_and_deadline(self):
        self.lane("a", "busy", 0, grew=True)
        self.add(1, "pr_open", owner="a", pr=7, head_sha="abc12345def")
        self.pr_green(files=["db/migrations/x.sql"])
        self.run_tick()
        calls = len(self.gh_argv())
        self.run_tick(now=NOW + 60)
        views = [a for a in self.gh_argv() if a.startswith("pr view")]
        self.assertEqual(len(views), 1)
        self.assertEqual(len([a for a in self.gh_argv() if a.startswith("pr checks")]), 1)
        self.add(2, "pr_open", owner="a", pr=8, head_sha="ddd")
        with mock.patch.object(self.tick, "REVIEW_DEADLINE_S", -1):
            self.run_tick(now=NOW + 120)
        self.assertEqual(self.review.started, [])
        self.assertIn("deadline", self.log_text())

    def test_state_saved_when_a_step_raises(self):
        self.lane("a", "down", 0)
        self.add(1, "changes", owner="a")
        self.run_tick(**{"fleetlib.pool.metrics": FakeMetrics(fail=True)})
        self.assertIn("metrics boom", self.log_text())
        with open(os.path.join(self.queue.pool_dir(), "tick-state.json")) as f:
            self.assertTrue(any(k.startswith("down-changes") for k in json.load(f)["seen"]))

    def test_send_exception_lands_in_alert_file(self):
        self.lane("a", "down", 0)
        self.add(1, "changes", owner="a")
        with mock.patch.object(self.deliver, "send", side_effect=RuntimeError("socket")):
            self.run_tick()
        files = os.listdir(self.alerts)
        self.assertEqual(len(files), 1)

    def test_missing_deliver_lands_in_alert_file(self):
        self.lane("a", "down", 0)
        self.add(1, "changes", owner="a")
        self.run_tick(**{"fleetlib.pool.deliver": None})
        self.assertEqual(len(os.listdir(self.alerts)), 1)

    def test_events_not_marked_seen_when_no_route_worked(self):
        self.deliver.result = (False, "down")
        os.makedirs(os.path.dirname(self.alerts), exist_ok=True)
        with open(self.alerts, "w") as f:  # alerts_dir is a file: the fallback write fails too
            f.write("x")
        self.lane("a", "down", 0)
        self.add(1, "changes", owner="a")
        self.run_tick()
        self.deliver.result = (True, "sent")
        self.run_tick(now=NOW + 60)
        self.assertIn("down holding changes task T1", self.deliver.of("coordinator")[-1]["text"])

    def test_non_dict_collect_result_escalates(self):
        self.start_review()
        self.review.results["wb-7-abc12345"] = "garbage"
        self.run_tick(now=NOW + 60)
        self.assertIn("review escalated: #7 T1", self.deliver.of("coordinator")[0]["text"])
        with open(os.path.join(self.queue.pool_dir(), "reviews.json")) as f:
            self.assertEqual(json.load(f)["running"], {})

    def test_changes_without_owner_emits_event(self):
        self.lane("a", "busy", 0, grew=True)
        self.add(1, "pr_open", owner=None, pr=7, head_sha="abc12345def")
        self.pr_green()
        self.run_tick()
        self.finish("CHANGES", ["x"])
        self.assertIn("no owner", self.deliver.of("coordinator")[0]["text"])
        self.assertEqual(self.deliver.of("fixes"), [])

    def test_card_written_to_worktree_root_for_subdir_cwd(self):
        sub = os.path.join(self.wt["a"], "apps", "web")
        os.makedirs(sub)
        self.lane("a")
        self.states["a"].cwd = sub
        self.add(1)
        self.run_tick()
        self.assertTrue(os.path.exists(os.path.join(self.wt["a"], ".claude", "task-card.md")))
        self.assertFalse(os.path.exists(os.path.join(sub, ".claude")))

    def test_event_truncated_and_done_pruned(self):
        self.lane("a", "down", 0)
        self.add(1, "changes", owner="a")
        self.queue.upsert_task(self.db, "T" + "9" * 300, "p", "wb", "t", "p.md", "x", [])
        self.queue.set_state(self.db, "T" + "9" * 300, "changes", owner="a")
        self.run_tick()
        for part in self.deliver.of("coordinator")[0]["text"].split(" / "):
            self.assertLessEqual(len(part), 200)
        with open(os.path.join(self.queue.pool_dir(), "reviews.json"), "w") as f:
            json.dump({"running": {}, "done": {"M1@s": "MERGE-OK", "T1@s": "CHANGES"}}, f)
        self.add(50, "merged")
        self.queue.set_state(self.db, "T50", "merged")
        with open(os.path.join(self.queue.pool_dir(), "reviews.json"), "w") as f:
            json.dump({"running": {}, "done": {"T50@s": "MERGE-OK", "T1@s": "CHANGES"}}, f)
        self.add(1, "changes")
        self.run_tick(now=NOW + 60)
        with open(os.path.join(self.queue.pool_dir(), "reviews.json")) as f:
            self.assertEqual(sorted(json.load(f)["done"]), ["T1@s"])

    def test_reasons_module_path(self):
        fake = FakeReasons()
        self.lane("a", "idle", 900)
        self.run_tick(**{"fleetlib.reasons": fake})
        self.assertEqual([f.lane for f in fake.seen], ["a"])
        self.assertIn("lane a: no_work nothing ready", self.deliver.of("coordinator")[0]["text"])
        self.assertTrue(all(isinstance(f, fake.Facts) for f in fake.seen))

    def test_metrics_module_path_writes_yesterday_once(self):
        fake = FakeMetrics()
        self.lane("a")
        self.run_tick(**{"fleetlib.pool.metrics": fake})
        import datetime
        from fleetlib import clock
        from fleetlib.pool import config
        tz = clock.zone(config.load().get("timezone") or "UTC")  # the tick's own day source, not the box's TZ
        day = datetime.datetime.fromtimestamp(NOW - 86400, tz).strftime("%Y-%m-%d")
        p = os.path.join(self.queue.pool_dir(), "metrics", day + ".json")
        with open(p) as f:
            self.assertEqual(json.load(f), {"day": day})
        self.run_tick(now=NOW + 60, **{"fleetlib.pool.metrics": fake})
        self.assertEqual(fake.days, [day])
        self.assertEqual([x for x in os.listdir(os.path.dirname(p)) if x.endswith(".tmp")], [])

    # -- FLEET-POOL PR B: pilot samples and the board
    def real_metrics(self):
        from fleetlib.pool import metrics
        return {"fleetlib.pool.metrics": metrics}

    def kinds(self, kind):
        return [tuple(r) for r in self.db.execute("SELECT lane, detail FROM events WHERE kind=? ORDER BY rowid", (kind,))]

    def test_idle_lanes_are_sampled_each_tick(self):
        self.lane("a", "idle", 30)   # idle, work ready (T1 for repo wb)
        self.lane("b", "busy", 0, grew=True)
        self.add(1)
        self.run_tick(**self.real_metrics())
        self.assertEqual(self.kinds("lane_idle"), [("a", "ready")])
        self.queue.set_state(self.db, "T1", "merged")
        self.run_tick(now=NOW + 60, **self.real_metrics())
        self.assertEqual(self.kinds("lane_idle"), [("a", "ready"), ("a", "none")])

    def test_shadow_samples_nothing_in_the_real_queue(self):
        self.lane("a", "idle", 30)
        self.add(1)
        self.run_tick("shadow", **self.real_metrics())
        self.assertEqual(self.kinds("lane_idle"), [])

    def test_a_review_that_cannot_start_does_not_stop_the_next_pr(self):
        from fleetlib.pool.review import ReviewError
        self.lane("a", "busy", 0, grew=True)
        self.add(1, "pr_open", owner="a", pr=7, head_sha="abc12345def")
        self.add(2, "pr_open", owner="a", pr=8, head_sha="def67890abc")
        self.pr_green()
        real = self.review.start

        def start(cfg, repo_key, pr, head_sha, base_ref="main"):
            if pr == 7:
                raise ReviewError("cannot fetch base main")
            return real(cfg, repo_key, pr, head_sha, base_ref)
        self.review.start = start
        self.run_tick()
        self.run_tick(now=NOW + 60)
        self.assertEqual([x[1] for x in self.review.started], [8])
        n = self.db.execute("SELECT COUNT(*) FROM events WHERE detail LIKE 'review could not start%'").fetchone()[0]
        self.assertEqual(n, 1)  # once, not every tick
        self.assertIn("review start failed for #7", self.log_text())

    def test_undelivered_card_keeps_the_claim_and_no_second_lane_takes_it(self):
        self.lane("a")
        self.lane("b")
        self.add(1)
        self.deliver.result = (False, "undelivered")
        self.run_tick()
        row = self.queue.get(self.db, "T1")
        self.assertEqual(row["state"], "claimed")
        self.assertIn(row["owner"], ("a", "b"))
        first = row["owner"]
        self.run_tick(now=NOW + 60)
        self.run_tick(now=NOW + 120)
        row = self.queue.get(self.db, "T1")
        self.assertEqual((row["state"], row["owner"]), ("claimed", first))
        n = self.db.execute("SELECT COUNT(*) FROM events WHERE detail LIKE '%undelivered); claim kept%'").fetchone()[0]
        self.assertEqual(n, 1)

    def test_review_gets_the_prs_base_branch(self):
        self.lane("a", "busy", 0, grew=True)
        self.add(1, "pr_open", owner="a", pr=7, head_sha="abc12345def")
        self.pr_green()
        self.gh["base"] = "stack-1"
        self.gh_flush()
        self.run_tick()
        self.assertEqual(self.review.bases, ["stack-1"])

    def test_review_waits_when_the_base_is_unknown(self):
        self.lane("a", "busy", 0, grew=True)
        self.add(1, "pr_open", owner="a", pr=7, head_sha="abc12345def")
        self.pr_green()
        with mock.patch("fleetlib.pool.tick.base_ref", return_value=None):
            self.run_tick()
        self.assertEqual(self.review.started, [])

    def test_a_failing_stall_sample_does_not_stop_the_watchdog(self):
        class Boom(FakeMetrics):
            def record_stall(self, *a):
                raise RuntimeError("db locked")
        self.lane("a", "busy", 0, grew=False)
        for m in (0, 15, 25):
            self.run_tick(now=NOW + m * 60, **{"fleetlib.pool.metrics": Boom()})
        self.assertIn("stall sample failed", self.log_text())
        self.assertTrue([r for r in self.db.execute("SELECT 1 FROM events WHERE detail LIKE '%busy but quiet%'")])

    def test_stall_is_recorded_when_the_quiet_event_fires(self):
        self.lane("a", "busy", 0, grew=False)
        for m in (0, 15, 25):
            self.run_tick(now=NOW + m * 60, **self.real_metrics())
        self.assertEqual(self.kinds("stall_detected"), [("a", "25")])

    def test_yesterday_uses_the_configured_timezone(self):
        import datetime
        import yaml
        p = os.path.join(self.queue.pool_dir(), "pool.yaml")
        with open(p) as f:
            data = json.load(f)
        data["timezone"] = "Pacific/Kiritimati"  # UTC+14
        with open(p, "w") as f:
            json.dump(data, f)
        now = int(datetime.datetime(2026, 10, 20, 12, 0, tzinfo=datetime.timezone.utc).timestamp())
        fake = FakeMetrics()
        self.lane("a")
        self.run_tick(now=now, **{"fleetlib.pool.metrics": fake})
        self.assertEqual(fake.days, ["2026-10-20"])  # it is already the 21st there

    def test_board_runs_in_live_and_not_in_shadow_state_files(self):
        self.lane("a")
        self.run_tick()
        pd = self.queue.pool_dir()
        self.assertTrue(os.path.exists(os.path.join(pd, "series.csv")))
        os.unlink(os.path.join(pd, "series.csv"))
        os.unlink(os.path.join(pd, "board-tick.json"))
        self.run_tick("shadow")
        for f in ("series.csv", "board-tick.json"):
            self.assertFalse(os.path.exists(os.path.join(pd, f)), f)

    # -- round 3
    def test_deliver_failure_keeps_a_claim_the_hook_made_earlier(self):
        self.deliver.result = (False, "down")
        self.lane("a")
        self.lane("b")
        self.add(1, "claimed", owner="a", lease_until=NOW + 1000)
        # the Stop hook claims between the dispatcher's held_by check and its claim: simulate with a stale held_by
        with mock.patch.object(self.queue, "held_by", return_value=[]):
            self.run_tick()
        row = self.queue.get(self.db, "T1")
        self.assertEqual((row["state"], row["owner"], row["lease_until"]), ("claimed", "a", NOW + 1000))
        self.assertIsNone(self.queue.claim(self.db, "b", ["wb"], NOW))

    def test_release_is_guarded_by_owner(self):
        self.lane("a")
        self.add(1)

        def steal(db, lane, text, now, kind):  # the task changes hands while the card is being sent
            db.execute("UPDATE tasks SET owner='b' WHERE id='T1'")
            return False, "down"
        with mock.patch.object(self.deliver, "send", steal):
            self.run_tick()
        self.assertEqual(self.queue.get(self.db, "T1")["owner"], "b")
        self.assertEqual(self.queue.get(self.db, "T1")["state"], "claimed")

    def test_unknown_lane_state_never_expires_leases(self):
        self.lane("a", "unknown", 0)
        self.lane("b", "unknown", 0)
        self.add(1, "claimed", owner="a", lease_until=NOW - 3000)
        for i in range(50):  # 50 minutes of ticks with `claude agents` failing
            self.run_tick(now=NOW + 60 * i)
        row = self.queue.get(self.db, "T1")
        self.assertEqual((row["state"], row["owner"], row["attempts"]), ("claimed", "a", 0))
        self.assertIn("unknown", self.log_text())
        self.assertEqual(self.deliver.of("card"), [])

    def test_busy_owner_without_growth_is_not_requeued(self):
        self.lane("a", "busy", 0, grew=False)
        self.add(1, "claimed", owner="a", lease_until=NOW - 3000)
        self.run_tick()
        self.assertEqual(self.queue.get(self.db, "T1")["state"], "claimed")

    def test_idle_owner_without_growth_is_requeued(self):
        self.lane("a", "idle", 50, grew=False)
        self.add(1, "claimed", owner="a", lease_until=NOW - 3000)
        self.run_tick()
        self.assertEqual(self.queue.get(self.db, "T1")["state"], "todo")

    def test_shadow_leaves_queue_and_state_files_untouched(self):
        import hashlib
        self.lane("a")
        self.lane("b", "busy", 0, grew=True)
        self.add(1)
        self.add(2, "claimed", owner="b", lease_until=NOW - 5)  # would expire (b busy: protected, so use idle c)
        self.add(3, "pr_open", owner="b", pr=7, head_sha="abc12345def")
        self.pr_green()
        self.db.close()
        dbp = os.path.join(self.queue.pool_dir(), "queue.db")

        def fp():
            with open(dbp, "rb") as f:
                return hashlib.sha256(f.read()).hexdigest(), os.stat(dbp).st_mtime_ns
        before, files = fp(), sorted(os.listdir(self.queue.pool_dir()))
        seen = []

        def states(cfg, now, **kw):
            seen.append(kw)
            return dict(self.states)
        with mock.patch.dict(sys.modules, {"fleetlib.pool.deliver": self.deliver, "fleetlib.pool.review": self.review,
                                           "fleetlib.pool.metrics": None, "fleetlib.reasons": None}), \
                mock.patch.object(self.lanes, "states", states):
            self.tick.run(NOW, "shadow")
        self.assertEqual(fp(), before)
        self.assertEqual(seen, [{"save": False}])
        new = set(os.listdir(self.queue.pool_dir())) - set(files)
        self.assertLessEqual(new, {"tick.log", "queue.db-wal", "queue.db-shm"})
        self.assertIn("would claim T1 for a", self.log_text())

    def test_shadow_runs_steps_against_a_snapshot(self):
        self.lane("a", "idle", 50, grew=False)
        self.add(1, "claimed", owner="a", lease_until=NOW - 3000)
        self.run_tick("shadow")
        self.assertEqual(self.queue.get(self.db, "T1")["state"], "claimed")  # real queue untouched
        self.assertIn("lease expired: T1", self.log_text())  # the copy was expired and logged

    def test_config_mode_shadow_makes_plain_tick_shadow(self):
        import yaml
        with open(os.path.join(self.queue.pool_dir(), "pool.yaml")) as f:
            cfg = json.load(f)
        cfg["mode"] = "shadow"
        with open(os.path.join(self.queue.pool_dir(), "pool.yaml"), "w") as f:
            yaml.safe_dump(cfg, f)
        self.lane("a")
        self.add(1)
        modes = []
        with mock.patch.object(self.tick, "run", lambda now, mode: modes.append(mode) or []):
            self.tick.main("live")
        self.assertEqual(modes, ["shadow"])

    # -- shadow fails closed: only the exact string "live" runs live
    def not_live_configs(self):
        lanes = {n: {"repos": ["wb"], "worktree": self.wt[n]} for n in self.wt}
        base = {"repos": {"wb": {"gh": "o/wb", "path": "~"}}, "lanes": lanes, "cap_file": self.capfile,
                "alerts_dir": self.alerts}
        import yaml
        out = {"corrupt": "lanes: [unclosed\n  mode: live\n", "not a mapping": "- a\n- b\n", "missing": None,
               "empty": "", "mode absent": yaml.safe_dump(base)}
        for label, mode in (("Shadow", "Shadow"), ("shadow ", "shadow "), ("dry", "dry"), ("list", ["live"]),
                            ("int", 1), ("True", True), ("Live", "Live"), ("null", None)):
            out["mode " + label] = yaml.safe_dump({**base, "mode": mode})
        return out

    def write_pool_yaml(self, text):
        p = os.path.join(self.queue.pool_dir(), "pool.yaml")
        if text is None:
            os.unlink(p)
        else:
            with open(p, "w") as f:
                f.write(text)

    def test_anything_but_live_runs_the_tick_as_shadow(self):
        made = []
        orig = self.tick.Tick
        for label, text in self.not_live_configs().items():
            with self.subTest(label):
                self.write_pool_yaml(text)
                self.lane("a")
                self.lane("b", "busy", 0, grew=True)
                self.add(1)
                self.add(2, "pr_open", owner="b", pr=7, head_sha="abc12345def")
                self.pr_green()
                made.clear()

                def mk(now, mode):
                    made.append(orig(now, mode))
                    return made[-1]
                with mock.patch.object(self.tick, "Tick", mk):
                    self.run_tick("live")
                self.assertEqual((made[0].mode, made[0].live), ("shadow", False))
                self.assertEqual(self.queue.get(self.db, "T1")["state"], "todo")
                self.assertEqual(self.queue.get(self.db, "T2")["state"], "pr_open")
                self.assertEqual(self.deliver.calls, [])
                self.assertEqual(self.review.started, [])
                self.assertEqual([a for a in self.gh_argv() if a.startswith("pr comment")], [])
                self.assertFalse(os.path.exists(os.path.join(self.wt["a"], ".claude")))
                self.db.execute("DELETE FROM tasks")
                self.write_pool_yaml("{}")

    def test_corrupt_yaml_acts_on_no_lanes(self):
        self.write_pool_yaml("lanes: [unclosed\n")
        self.assertEqual(self.config.load()["lanes"], {})
        self.assertFalse(self.config.is_live(self.config.load()))

    def test_exact_live_is_live(self):
        self.assertTrue(self.config.is_live(self.config.load()))

    def test_main_treats_anything_but_live_as_shadow(self):
        for label, text in self.not_live_configs().items():
            with self.subTest(label):
                self.write_pool_yaml(text)
                modes = []
                with mock.patch.object(self.tick, "run", lambda now, mode: modes.append(mode) or []):
                    self.tick.main("live")
                self.assertEqual(modes, ["shadow"])
        self.write_pool_yaml('mode: live\n')
        modes = []
        with mock.patch.object(self.tick, "run", lambda now, mode: modes.append(mode) or []):
            self.tick.main("live")
        self.assertEqual(modes, ["live"])

    def test_unknown_lane_state_starts_no_reviewers(self):
        self.lane("a", "unknown", 0)
        self.lane("b", "unknown", 0)
        self.add(1, "pr_open", owner="a", pr=7, head_sha="abc12345def")
        self.pr_green()
        self.run_tick()
        self.assertEqual(self.review.started, [])
        self.assertIn("unknown", self.log_text())

    def test_pr_in_an_unconfigured_repo_is_not_reviewed(self):
        self.lane("a", "busy", 0, grew=True)
        self.add(1, "pr_open", owner="a", pr=10, head_sha="abc12345def", pr_repo="o/elsewhere")
        self.pr_green()
        self.run_tick()
        self.assertEqual(self.review.started, [])
        self.assertIn("o/elsewhere", self.log_text())
        self.assertFalse([a for a in self.gh_argv() if "o/wb" in a and " 10 " in a])  # not reviewed as the task repo

    def test_cross_repo_pr_uses_the_prs_repo(self):
        with open(os.path.join(self.queue.pool_dir(), "pool.yaml"), "w") as f:
            json.dump({"mode": "live", "repos": {"wb": {"gh": "o/wb", "path": "~"}, "af": {"gh": "o/af", "path": "~"}},
                       "lanes": {n: {"repos": ["wb"], "worktree": self.wt[n]} for n in self.wt},
                       "cap_file": self.capfile, "alerts_dir": self.alerts}, f)
        self.lane("a", "busy", 0, grew=True)
        self.add(1, "pr_open", owner="a", pr=10, head_sha="abc12345def", pr_repo="o/af")
        self.pr_green()
        self.run_tick()
        self.assertEqual(self.review.started, [("af", 10, "abc12345def")])
        self.review.results["af-10-abc12345"] = {"verdict": "MERGE-OK", "findings": [], "head_sha": "abc12345def"}
        self.run_tick(now=NOW + 60)
        argv = self.gh_argv()
        self.assertTrue([a for a in argv if a.startswith("pr checks 10 -R o/af")])
        self.assertTrue([a for a in argv if a.startswith("pr view 10 -R o/af")])
        self.assertTrue([a for a in argv if a.startswith("pr comment 10 -R o/af")])
        self.assertFalse([a for a in argv if " -R o/wb" in a and a.split()[2:3] == ["10"]])
        self.assertIn("ready to merge: #10 T1", self.deliver.of("coordinator")[0]["text"])


class PoolCliTest(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib.pool import queue
        self.queue = queue
        self.db = queue.open_db()
        for n in (1, 2):
            queue.upsert_task(self.db, "T%d" % n, "p", "wb", "Task %d" % n, "p.md", "### x", [])

    def cli(self, *a):
        return self.fleet.run(["fleet-pool", *a])

    def test_pause_resume_marker(self):
        marker = os.path.join(self.queue.pool_dir(), "paused")
        self.assertEqual(self.cli("pause").returncode, 0)
        self.assertTrue(os.path.exists(marker))
        self.assertEqual(self.cli("resume").returncode, 0)
        self.assertFalse(os.path.exists(marker))

    def test_queue_list_dep_set(self):
        out = self.cli("queue", "list")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("T1", out.stdout)
        self.assertEqual(self.cli("queue", "dep", "add", "T2", "T1").returncode, 0)
        self.assertEqual(json.loads(self.queue.get(self.db, "T2")["deps"]), ["T1"])
        self.assertNotEqual(self.cli("queue", "dep", "add", "T2", "NOPE").returncode, 0)
        self.assertEqual(self.cli("queue", "set", "T1", "dropped").returncode, 0)
        self.assertEqual(self.queue.get(self.db, "T1")["state"], "dropped")
        self.assertNotEqual(self.cli("queue", "set", "T1", "bogus").returncode, 0)
        kinds = [r["kind"] for r in self.db.execute("SELECT kind FROM events")]
        self.assertIn("queue_set", kinds)

    def test_status_md(self):
        path = os.path.join(self.fleet.home, "status.md")
        out = self.cli("status", "--md", path)
        self.assertEqual(out.returncode, 0, out.stderr)
        with open(path) as f:
            text = f.read()
        self.assertIn("ready", text.lower())
        self.assertIn("Lanes", text)
        plain = self.cli("status")
        self.assertEqual(plain.returncode, 0)
        self.assertIn("Lanes", plain.stdout)

    def test_status_last_events_skips_samples(self):
        self.queue.log_event(self.db, 1000, "T1", "a", "review", "CHANGES")
        for i in range(30):
            self.queue.log_event(self.db, 2000 + i, "", "a", "lane_idle", "ready")
        self.queue.log_event(self.db, 3000, "", "a", "stall_detected", "12")
        out = self.cli("status").stdout
        events = out.split("Last events")[1]
        self.assertIn("review", events)
        self.assertNotIn("lane_idle", events)
        self.assertNotIn("stall_detected", events)

    def test_tick_dry_run_from_cli(self):
        out = self.cli("tick", "--dry-run")
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_dep_rejects_self_and_cycles(self):
        self.assertNotEqual(self.cli("queue", "dep", "add", "T1", "T1").returncode, 0)
        self.assertEqual(self.cli("queue", "dep", "add", "T2", "T1").returncode, 0)
        self.assertNotEqual(self.cli("queue", "dep", "add", "T1", "T2").returncode, 0)
        self.assertEqual(json.loads(self.queue.get(self.db, "T1")["deps"] or "[]"), [])

    def test_set_held_state_needs_owner(self):
        for st in ("claimed", "pr_open", "changes"):
            self.assertNotEqual(self.cli("queue", "set", "T1", st).returncode, 0)
        self.assertEqual(self.queue.get(self.db, "T1")["state"], "todo")
        self.assertEqual(self.cli("queue", "set", "T1", "claimed", "--owner", "a").returncode, 0)
        row = self.queue.get(self.db, "T1")
        self.assertEqual((row["state"], row["owner"]), ("claimed", "a"))
        self.assertGreater(row["lease_until"], time.time())

    def test_status_ignores_malformed_reviews_json(self):
        with open(os.path.join(self.queue.pool_dir(), "reviews.json"), "w") as f:
            json.dump({"running": {"r1": "junk", "r2": {"pr": 3, "task": "T1"}}}, f)
        out = self.cli("status")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("r2", out.stdout)
