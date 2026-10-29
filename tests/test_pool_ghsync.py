import json
import os

from tests.helpers import FleetTestCase


def pr(number, title="x", state="OPEN", branch="b", sha="a1", merged=None, draft=False):
    return {"number": number, "title": title, "state": state, "isDraft": draft, "headRefName": branch,
            "headRefOid": sha, "mergedAt": merged, "labels": []}


class PoolGhSyncTest(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib.pool import ghsync, queue
        self.ghsync, self.queue = ghsync, queue
        self.db = queue.open_db()
        self.repos = {"wb": "o/wb"}

    def add(self, n, state="todo", repo="wb", **fields):
        tid = "CLEAN4-T%d" % n
        self.queue.upsert_task(self.db, tid, "clean4", repo, "Task %d" % n, "p.md", "### x", [])
        if state != "todo" or fields:
            self.queue.set_state(self.db, tid, state, **fields)
        return tid

    def reply(self, prs, full="o/wb", code=0):
        self.fleet.set_stub("gh", stdout=json.dumps(prs), code=code, when="-R " + full)

    def sync(self):
        return self.ghsync.sync(self.db, self.repos, 1000)

    def test_title_prefix_links_pr(self):
        tid = self.add(2, "claimed", owner="ux-ds2")
        self.reply([pr(7, title="CLEAN4-T2: do it", branch="whatever", sha="s1")])
        self.assertEqual(self.sync(), ["CLEAN4-T2 -> pr_open (#7)"])
        row = self.queue.get(self.db, tid)
        self.assertEqual((row["state"], row["pr"], row["head_sha"], row["owner"]), ("pr_open", 7, "s1", "ux-ds2"))
        call = self.fleet.stub_log("gh")[0]
        self.assertEqual(call[:5], ["pr", "list", "-R", "o/wb", "--state"])
        self.assertEqual(self.sync(), [])  # no further change
        # merged later
        os.unlink(os.path.join(self.fleet.home, ".stub", "gh.replies"))
        self.reply([pr(7, title="CLEAN4-T2: do it", state="MERGED", merged="t")])
        self.assertEqual(self.sync(), ["CLEAN4-T2 -> merged (#7)"])

    def test_branch_name_links_pr(self):
        a = self.add(27, "claimed", owner="l")
        b = self.add(2, "claimed", owner="l")
        self.reply([pr(9, title="no prefix here", branch="clean4-t27-fix-things", sha="z")])
        self.assertEqual(self.sync(), ["CLEAN4-T27 -> pr_open (#9)"])
        self.assertEqual(self.queue.get(self.db, a)["state"], "pr_open")
        self.assertEqual(self.queue.get(self.db, b)["state"], "claimed")  # t27 must not link T2

    def test_branch_in_other_repo_links(self):
        tid = self.add(5, "claimed", owner="l", repo="wb")
        self.repos = {"wb": "o/wb", "cw": "o/cw"}
        self.reply([], "o/wb")
        self.reply([pr(3, branch="fleet/clean4-t5-x")], "o/cw")
        self.assertEqual(self.sync(), ["CLEAN4-T5 -> pr_open (#3)"])
        self.assertEqual(self.queue.get(self.db, tid)["pr"], 3)

    def test_prefers_open_then_merged_then_closed(self):
        tid = self.add(2, "pr_open", pr=4, head_sha="old", owner="l")
        self.reply([pr(4, title="CLEAN4-T2: a", state="CLOSED"),
                    pr(5, title="CLEAN4-T2: b", state="OPEN", sha="new")])
        self.assertEqual(self.sync(), [])
        row = self.queue.get(self.db, tid)
        self.assertEqual((row["state"], row["pr"], row["head_sha"]), ("pr_open", 5, "new"))

    def test_closed_unmerged_returns_to_todo(self):
        tid = self.add(2, "pr_open", pr=4, head_sha="s", owner="l")
        self.reply([pr(4, title="CLEAN4-T2: a", state="CLOSED")])
        self.assertEqual(self.sync(), ["CLEAN4-T2 -> todo (#4)"])
        row = self.queue.get(self.db, tid)
        self.assertEqual((row["state"], row["note"], row["owner"]), ("todo", "pr closed", None))
        self.assertEqual(self.sync(), [])
        # a claimed task with only an old closed PR is not requeued
        c = self.add(3, "claimed", owner="l")
        self.reply([pr(1, title="CLEAN4-T3: a", state="CLOSED")])
        self.assertEqual(self.sync(), [])
        self.assertEqual(self.queue.get(self.db, c)["state"], "claimed")
        # nor a task in changes: its lane is fixing review comments
        ch = self.add(4, "changes", pr=5, head_sha="s", owner="l")
        self.reply([pr(5, title="CLEAN4-T4: a", state="CLOSED")])
        self.assertEqual(self.sync(), [])
        self.assertEqual(self.queue.get(self.db, ch)["owner"], "l")

    def test_changes_waits_for_new_head(self):
        tid = self.add(2, "changes", pr=4, head_sha="s1", owner="l")
        self.reply([pr(4, title="CLEAN4-T2: a", sha="s1")])
        self.assertEqual(self.sync(), [])
        self.assertEqual(self.queue.get(self.db, tid)["state"], "changes")
        os.unlink(os.path.join(self.fleet.home, ".stub", "gh.replies"))
        self.reply([pr(4, title="CLEAN4-T2: a", sha="s2")])
        self.assertEqual(self.sync(), ["CLEAN4-T2 -> pr_open (#4)"])
        row = self.queue.get(self.db, tid)
        self.assertEqual((row["state"], row["head_sha"]), ("pr_open", "s2"))

    def test_blocked_and_dropped_untouched(self):
        a = self.add(2, "blocked")
        b = self.add(3, "dropped")
        self.reply([pr(1, title="CLEAN4-T2: a"), pr(2, title="CLEAN4-T3: a", state="MERGED", merged="t")])
        self.assertEqual(self.sync(), [])
        self.assertEqual([self.queue.get(self.db, t)["state"] for t in (a, b)], ["blocked", "dropped"])

    def test_gh_failure_changes_nothing(self):
        tid = self.add(2, "pr_open", pr=4, head_sha="s", owner="l")
        other = self.add(3, "claimed", repo="cw", owner="l")
        self.repos = {"wb": "o/wb", "cw": "o/cw"}
        self.reply([], "o/wb", code=1)
        self.reply([pr(8, title="CLEAN4-T3: a")], "o/cw")
        self.assertEqual(self.sync(), ["CLEAN4-T3 -> pr_open (#8)"])  # other repo not blocked
        self.assertEqual(self.queue.get(self.db, tid)["state"], "pr_open")
        os.unlink(os.path.join(self.fleet.home, ".stub", "gh.replies"))
        self.reply([], "o/wb", code=1)
        self.reply([], "o/cw", code=1)
        self.assertEqual(self.sync(), [])
        self.assertEqual(self.queue.get(self.db, tid)["state"], "pr_open")
        self.assertEqual(self.queue.get(self.db, other)["state"], "pr_open")

    def test_pr_repo_stored_and_cross_repo_merge_needs_title(self):
        self.repos = {"wb": "o/wb", "af": "o/af"}
        a = self.add(10, "claimed", owner="l")
        self.reply([], "o/wb")
        self.reply([pr(10, title="CLEAN4-T10: x", branch="zz", sha="s10")], "o/af")
        self.assertEqual(self.sync(), ["CLEAN4-T10 -> pr_open (#10)"])
        row = self.queue.get(self.db, a)
        self.assertEqual((row["pr"], row["pr_repo"], row["head_sha"]), (10, "o/af", "s10"))
        # a merged PR in another repo, linked only by its branch name, does not mark a task merged
        b = self.add(11, "claimed", owner="l")
        os.unlink(os.path.join(self.fleet.home, ".stub", "gh.replies"))
        self.reply([], "o/wb")
        self.reply([pr(3, title="unrelated", branch="clean4-t11-x", state="MERGED", merged="t")], "o/af")
        self.sync()
        self.assertEqual(self.queue.get(self.db, b)["state"], "claimed")
        # ... but the title prefix does
        os.unlink(os.path.join(self.fleet.home, ".stub", "gh.replies"))
        self.reply([], "o/wb")
        self.reply([pr(3, title="CLEAN4-T11: done", branch="x", state="MERGED", merged="t")], "o/af")
        self.sync()
        row = self.queue.get(self.db, b)
        self.assertEqual((row["state"], row["pr_repo"]), ("merged", "o/af"))

    def test_same_repo_merge_by_branch_still_counts(self):
        tid = self.add(12, "claimed", owner="l")
        self.reply([pr(4, title="no prefix", branch="clean4-t12-x", state="MERGED", merged="t")])
        self.sync()
        self.assertEqual(self.queue.get(self.db, tid)["state"], "merged")

