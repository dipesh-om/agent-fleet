"""Sync task states from the PRs of every pool repo (PR title prefix or head branch name links a PR to a task)."""
import os

from .. import github
from . import queue

FIELDS = "number,title,state,isDraft,headRefName,headRefOid,mergedAt,labels"
RANK = {"OPEN": 0, "MERGED": 1, "CLOSED": 2}
SKIP = ("blocked", "dropped")


def _links(task_id, p) -> bool:
    tid = task_id.lower()
    if (p.get("title") or "").lower().startswith(tid + ":"):
        return True
    branch = "-" + (p.get("headRefName") or "").lower().replace("/", "-") + "-"
    return "-" + tid + "-" in branch


def _best(task_id, prs):
    mine = [p for p in prs if _links(task_id, p) and p.get("state") in RANK]
    if not mine:
        return None
    return min(mine, key=lambda p: (RANK[p["state"]], -int(p.get("number") or 0)))


def sync(db, repos, now) -> list:
    """repos maps a queue repo name to owner/name. A repo whose gh call fails keeps its tasks untouched."""
    fetched = {}
    for name, full in repos.items():
        prs = github.gh_json(os.path.expanduser("~"),
                             "pr", "list", "-R", full, "--state", "all", "--limit", "300", "--json", FIELDS)
        if isinstance(prs, list):
            fetched[name] = [p for p in prs if isinstance(p, dict)]
    all_prs = [p for prs in fetched.values() for p in prs]  # a PR may live in another pool repo
    events = []
    for t in db.execute("SELECT * FROM tasks WHERE state NOT IN ('blocked','dropped','merged') ORDER BY id").fetchall():
        if t["repo"] not in fetched:
            continue
        p = _best(t["id"], all_prs)
        if p is None:
            continue
        n, sha, state = p["number"], p.get("headRefOid"), t["state"]
        new = None
        if p["state"] == "MERGED":
            new = ("merged", {"pr": n})
        elif p["state"] == "OPEN":
            if state == "changes":
                if t["head_sha"] and sha and sha != t["head_sha"]:
                    new = ("pr_open", {"pr": n, "head_sha": sha})
            elif state != "pr_open":
                new = ("pr_open", {"pr": n, "head_sha": sha})
            elif (t["pr"], t["head_sha"]) != (n, sha):
                queue.set_state(db, t["id"], "pr_open", pr=n, head_sha=sha, updated=now)  # new head, same state
        elif state == "pr_open":  # CLOSED unmerged; a lane in claimed/changes is working and is never requeued under its feet
            new = ("todo", {"pr": None, "head_sha": None, "owner": None, "lease_until": None, "note": "pr closed"})
        if new:
            queue.set_state(db, t["id"], new[0], updated=now, **new[1])
            queue.log_event(db, now, t["id"], t["owner"], "gh_sync", "%s -> %s (#%s)" % (state, new[0], n))
            events.append("%s -> %s (#%s)" % (t["id"], new[0], n))
    return events
