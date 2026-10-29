import multiprocessing
import os

from tests.helpers import FleetTestCase


def _claim_worker(path, lane, out):
    from fleetlib.pool import queue
    db = queue.open_db(path)
    row = queue.claim(db, lane, ["wb"], 1000)
    out.put(row["id"] if row else None)


class PoolQueueTest(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import paths
        from fleetlib.pool import queue
        self.queue, self.paths = queue, paths
        self.path = os.path.join(queue.pool_dir(), "queue.db")
        self.db = queue.open_db(self.path)

    def add(self, n, deps=(), repo="wb", priority=100):
        return self.queue.upsert_task(self.db, f"CLEAN4-T{n}", "clean4", repo, f"Task {n}",
                                      "docs/plan.md", f"### Task {n}: x", list(deps), priority)

    def test_pool_dir_is_private_under_home(self):
        d = self.queue.pool_dir()
        self.assertEqual(d, os.path.join(self.fleet.home, "fleet", "pool"))
        self.assertEqual(os.stat(d).st_mode & 0o777, 0o700)
        db = self.queue.open_db()
        self.queue.log_event(db, 1, None, None, "x", "y")
        for name in os.listdir(d):
            self.assertEqual(os.stat(os.path.join(d, name)).st_mode & 0o777, 0o600, name)

    def test_ready_needs_merged_deps_and_repo(self):
        self.add(1)
        self.add(2, ["CLEAN4-T1"])
        self.add(3, ["CLEAN4-T2"])
        self.add(4, repo="cw")
        self.queue.set_state(self.db, "CLEAN4-T1", "merged")
        self.assertEqual([r["id"] for r in self.queue.ready(self.db, ["wb"])], ["CLEAN4-T2"])

    def test_claim_is_idempotent_per_lane(self):
        self.add(1)
        self.add(2)
        a = self.queue.claim(self.db, "ux-ds2", ["wb"], 1000)
        b = self.queue.claim(self.db, "ux-ds2", ["wb"], 1010)
        self.assertEqual(a["id"], b["id"])
        self.assertEqual(b["lease_until"], 1000 + 2700)
        self.assertEqual([r["id"] for r in self.queue.held_by(self.db, "ux-ds2")], [a["id"]])

    def test_two_processes_never_claim_the_same_task(self):
        self.add(1)
        self.add(2)
        out = multiprocessing.Queue()
        procs = [multiprocessing.Process(target=_claim_worker, args=(self.path, f"lane{i}", out))
                 for i in range(8)]
        for p in procs:
            p.start()
        got = [out.get(timeout=60) for _ in procs]
        for p in procs:
            p.join(60)
        claimed = [g for g in got if g]
        self.assertEqual(len(claimed), 2)
        self.assertEqual(len(set(claimed)), 2)
        self.assertEqual(got.count(None), 6)

    def test_expire_requeues_then_blocks(self):
        self.add(1)
        self.queue.claim(self.db, "ux-ds2", ["wb"], 0)
        self.assertEqual(self.queue.expire(self.db, 2699), [])
        self.assertEqual(self.queue.expire(self.db, 2701), ["CLEAN4-T1"])
        t = self.queue.get(self.db, "CLEAN4-T1")
        self.assertEqual((t["state"], t["attempts"], t["owner"]), ("todo", 1, None))
        self.queue.claim(self.db, "ux-ds2", ["wb"], 3000)
        self.assertEqual(self.queue.expire(self.db, 6000), ["CLEAN4-T1"])
        t = self.queue.get(self.db, "CLEAN4-T1")
        self.assertEqual((t["state"], t["attempts"]), ("blocked", 2))

    def test_upsert_keeps_state(self):
        self.assertTrue(self.add(1))
        self.queue.set_state(self.db, "CLEAN4-T1", "pr_open", pr=12)
        self.assertFalse(self.queue.upsert_task(self.db, "CLEAN4-T1", "clean4", "wb", "New title",
                                                "docs/plan.md", "### Task 1: x", []))
        t = self.queue.get(self.db, "CLEAN4-T1")
        self.assertEqual((t["state"], t["pr"], t["title"]), ("pr_open", 12, "New title"))

    def test_renew_and_event_log(self):
        self.add(1)
        self.queue.claim(self.db, "ux-ds2", ["wb"], 0)
        self.queue.renew(self.db, "CLEAN4-T1", 500)
        self.assertEqual(self.queue.get(self.db, "CLEAN4-T1")["lease_until"], 3200)
        self.queue.log_event(self.db, 5, "CLEAN4-T1", "ux-ds2", "claim", "x")
        self.assertEqual(self.db.execute("SELECT kind FROM events").fetchone()["kind"], "claim")

    def test_claim_ex_reports_whether_the_claim_is_new(self):
        self.add(1)
        self.add(2)
        row, new = self.queue.claim_ex(self.db, "ux-ds2", ["wb"], 1000)
        self.assertEqual((row["id"], new), ("CLEAN4-T1", True))
        row, new = self.queue.claim_ex(self.db, "ux-ds2", ["wb"], 1010)
        self.assertEqual((row["id"], new), ("CLEAN4-T1", False))
        self.assertEqual(self.queue.claim(self.db, "ux-ds2", ["wb"], 1020)["id"], "CLEAN4-T1")
        self.assertEqual(self.queue.claim_ex(self.db, "other", ["nope"], 1030), (None, False))

    def test_expire_protect_skips_owners(self):
        self.add(1)
        self.add(2)
        self.queue.claim(self.db, "a", ["wb"], 0)
        self.queue.claim(self.db, "b", ["wb"], 0)
        self.assertEqual(self.queue.expire(self.db, 3000, protect={"a"}), ["CLEAN4-T2"])
        self.assertEqual(self.queue.get(self.db, "CLEAN4-T1")["state"], "claimed")

    def test_pr_repo_column_is_added_idempotently(self):
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(tasks)")}
        self.assertIn("pr_repo", cols)
        self.queue.open_db(self.path)

    def test_uri_paths_with_question_mark_and_hash(self):
        d = os.path.join(self.fleet.home, "we?ird#home %41")
        os.makedirs(d)
        path = os.path.join(d, "queue.db")
        db = self.queue.open_db(path)
        self.queue.upsert_task(db, "T1", "p", "wb", "Task 1", "p.md", "### x", [])
        db.close()
        cur = self.queue.open_current(path)
        self.assertIsNotNone(cur)
        self.assertEqual(self.queue.get(cur, "T1")["id"], "T1")
        cur.close()
        snap = self.queue.snapshot(path)
        self.assertEqual(self.queue.get(snap, "T1")["id"], "T1")
        self.assertTrue(all(n.startswith("queue.db") for n in os.listdir(d)))  # nothing stray from a mis-parsed URI
        self.assertFalse(os.path.exists(os.path.join(self.fleet.home, "we")))
