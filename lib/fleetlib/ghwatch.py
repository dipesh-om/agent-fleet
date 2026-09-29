"""One `gh pr list` per project per tick, diffed against the stored snapshot."""
import json
import os
import re

from . import github, paths

FIELDS = "number,headRefName,isDraft,mergeable,headRefOid,state,isCrossRepository"


def _clean(text, n=60):
    """A branch name safe to put in an event line: no control characters or newlines, capped."""
    text = re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+", " ", str(text))
    return text if len(text) <= n else text[:n - 1] + "…"


def _track_of(p, branch):
    for t in p.tracks.values():
        if t.branch == branch:
            return t.name
    return None


def snapshot(p):
    """{str(number): {...}} of the project's PRs, or None when gh failed or printed garbage."""
    prs = github.gh_json(p.repo, "pr", "list", "--state", "all", "--limit", "100", "--json", FIELDS)
    if not isinstance(prs, list):
        return None
    out = {}
    for x in prs:
        if not isinstance(x, dict) or "number" not in x:
            return None
        track = _track_of(p, x.get("headRefName"))
        if x.get("isCrossRepository") or track is None:
            continue  # a fork's or a stranger's PR is never watched (and never verified)
        entry = {k: x.get(k) for k in FIELDS.split(",")}
        entry["track"] = track
        out[str(x["number"])] = entry
    return out


def diff(p, old, new) -> list:
    if old is None:
        return []
    lines = []
    for key in sorted(new, key=lambda k: int(k) if str(k).isdigit() else 0):
        cur, prev = new[key], old.get(key)
        who = f"{p.name}/{_track_of(p, cur.get('headRefName')) or _clean(cur.get('headRefName'))}"
        n = cur.get("number", key)
        what = []
        if prev is None:
            if cur.get("state") == "OPEN":
                what.append("opened (draft)" if cur.get("isDraft") else "opened")
            elif cur.get("state") == "MERGED":
                what.append("merged")
        elif cur.get("state") == "MERGED":
            if prev.get("state") != "MERGED":
                what.append("merged")
        elif cur.get("state") == "OPEN":
            if prev.get("isDraft") and not cur.get("isDraft"):
                what.append("draft→ready")
            if prev.get("headRefOid") != cur.get("headRefOid"):
                what.append("new commits (draft)" if cur.get("isDraft") else "new commits")
            if prev.get("mergeable") != "CONFLICTING" and cur.get("mergeable") == "CONFLICTING":
                what.append("now conflicting")
            elif prev.get("mergeable") == "CONFLICTING" and cur.get("mergeable") == "MERGEABLE":
                what.append("mergeable again")
        if what:
            lines.append(f"{who}: PR #{n} " + ", ".join(what))
    return lines


def _path(project):
    d = os.path.join(paths.state_dir(), "gh")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f"{project}.json")


def load_snapshot(project):
    try:
        with open(_path(project)) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def save_snapshot(project, snap) -> None:
    p = _path(project)
    tmp = f"{p}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(snap, f)
    os.replace(tmp, p)
