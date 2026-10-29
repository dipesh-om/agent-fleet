"""Import a plan's tasks into the pool queue. Fenced code is ignored; re-import keeps existing states."""
import json
import re
import time

from .. import tasks
from . import queue

TASK_HEADING = re.compile(r"^#{2,3} Task (\w+): (.+)$")
ANY_HEADING = re.compile(r"^#{1,3} ")
DEPENDS = re.compile(r"^\*\*Depends on:\*\*[ \t]*(.*)$", re.I)
REPO_TAG = re.compile(r"[ \t]*\[repo:[ \t]*([^\]]+?)[ \t]*\][ \t]*")
FULL_ID = re.compile(r"^[A-Za-z0-9]+-T\w+$")


def _dep_id(token, prefix):
    token = token.strip().strip("`").rstrip(".;)")
    if FULL_ID.match(token):
        return token
    m = re.match(r"^T(\w+)$", token, re.I)
    return "%s-T%s" % (prefix, m.group(1)) if m else None


def parse_plan(text, prefix, repo):
    """[(id, title, heading, repo, deps)] in plan order."""
    out = []
    cur = None
    for line in tasks.FENCE.sub(lambda m: "\n" * m.group(0).count("\n"), text).splitlines():
        m = TASK_HEADING.match(line)
        if m:
            title = m.group(2)
            tag = REPO_TAG.search(title)
            task_repo = tag.group(1) if tag else repo
            if tag:
                title = REPO_TAG.sub(" ", title).strip()
            cur = {"id": "%s-T%s" % (prefix, m.group(1)), "title": title.strip(), "heading": line.strip(),
                   "repo": task_repo, "deps": []}
            out.append(cur)
            continue
        if ANY_HEADING.match(line):
            cur = None
            continue
        d = DEPENDS.match(line.strip())
        if d and cur is not None:
            for tok in re.split(r"[,\s]+", d.group(1)):
                dep = _dep_id(tok, prefix) if tok else None
                if dep and dep not in cur["deps"]:
                    cur["deps"].append(dep)
    return out


def import_plan(db, path, prefix, repo, now=None):
    """-> {added, updated, dropped: [ids], no_deps: [ids]}."""
    now = int(time.time()) if now is None else now
    with open(path) as f:
        found = parse_plan(f.read(), prefix, repo)
    plan = prefix.lower()
    added = updated = 0
    seen = set()
    no_deps = []
    for t in found:
        seen.add(t["id"])
        if queue.upsert_task(db, t["id"], plan, t["repo"], t["title"], path, t["heading"], t["deps"]):
            added += 1
        else:
            updated += 1
            row = queue.get(db, t["id"])
            if row["state"] == "dropped":  # the task is back in the plan
                queue.set_state(db, t["id"], "todo", updated=now)
        if not t["deps"]:
            no_deps.append(t["id"])
    dropped = []
    for r in db.execute("SELECT id FROM tasks WHERE plan=? AND state='todo' ORDER BY id", (plan,)).fetchall():
        if r["id"] not in seen:
            queue.set_state(db, r["id"], "dropped", updated=now)
            queue.log_event(db, now, r["id"], None, "dropped", "vanished from " + path)
            dropped.append(r["id"])
    return {"added": added, "updated": updated, "dropped": dropped, "no_deps": no_deps}
