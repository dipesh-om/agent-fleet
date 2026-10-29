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


def _title_links(task_id, p) -> bool:
    return (p.get("title") or "").lower().startswith(task_id.lower() + ":")


def _best(task_id, prs, home_repo=None):
    """The PR that carries a task. A PR in another repo than the task's own counts only while OPEN or CLOSED when
    linked by title or branch, and as MERGED only when linked by the `<ID>:` title prefix: a branch name that
    happens to contain the ID must never mark a task merged."""
    def counts(p):
        if p.get("state") not in RANK or not _links(task_id, p):
            return False
        return p["state"] != "MERGED" or p["_repo"] == home_repo or _title_links(task_id, p)
    mine = [p for p in prs if counts(p)]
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
    # a PR may live in another pool repo: remember which one (owner/name) with every PR
    all_prs = [{**p, "_repo": repos[name]} for name, prs in fetched.items() for p in prs]
    events = []
    for t in db.execute("SELECT * FROM tasks WHERE state NOT IN ('blocked','dropped','merged') ORDER BY id").fetchall():
        if t["repo"] not in fetched:
            continue
        p = _best(t["id"], all_prs, repos.get(t["repo"]))
        if p is None:
            continue
        n, sha, state, prr = p["number"], p.get("headRefOid"), t["state"], p["_repo"]
        new = None
        if p["state"] == "MERGED":
            new = ("merged", {"pr": n, "pr_repo": prr})
        elif p["state"] == "OPEN":
            if state == "changes":
                if t["head_sha"] and sha and sha != t["head_sha"]:
                    new = ("pr_open", {"pr": n, "head_sha": sha, "pr_repo": prr})
            elif state != "pr_open":
                new = ("pr_open", {"pr": n, "head_sha": sha, "pr_repo": prr})
            elif (t["pr"], t["head_sha"], t["pr_repo"]) != (n, sha, prr):
                queue.set_state(db, t["id"], "pr_open", pr=n, head_sha=sha, pr_repo=prr, updated=now)  # new head, same state
        elif state == "pr_open":  # CLOSED unmerged; a lane in claimed/changes is working and is never requeued under its feet
            new = ("todo", {"pr": None, "head_sha": None, "pr_repo": None, "owner": None, "lease_until": None, "note": "pr closed"})
        if new:
            queue.set_state(db, t["id"], new[0], updated=now, **new[1])
            queue.log_event(db, now, t["id"], t["owner"], "gh_sync", "%s -> %s (#%s)" % (state, new[0], n))
            events.append("%s -> %s (#%s)" % (t["id"], new[0], n))
    return events
