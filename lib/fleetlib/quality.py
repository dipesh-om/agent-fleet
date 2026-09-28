"""Quality signal: a track whose reviews keep needing fixes or whose PR checks keep failing.

The governor only suggests a model change; nothing here edits fleet.yaml.
"""
import json
import os
import re
import subprocess
import time

from . import ghwatch, paths, project, status

DAY = 86400
THRESHOLD = 3
LEDGER_RE = re.compile(r"^\s*(?:- )?Task \d+ - ([0-9a-f]{7,40}) - review: fixes")


def _verify_path():
    return os.path.join(paths.state_dir(), "verify.jsonl")


def record_verify(project_name, pr, track, ok, ts=None) -> None:
    if track is None:
        snap = ghwatch.load_snapshot(project_name) or {}
        entry = snap.get(str(pr))
        track = entry.get("track") if isinstance(entry, dict) else None
    rec = {"ts": time.time() if ts is None else ts, "project": project_name, "pr": pr,
           "track": track, "ok": bool(ok)}
    with open(_verify_path(), "a") as f:
        f.write(json.dumps(rec) + "\n")


def _commit_time(cwd, sha):
    try:
        r = subprocess.run(["git", "-C", cwd, "log", "-1", "--format=%ct", sha, "--"],
                           capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        return int(r.stdout.strip()) if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def ledger_fixes(p, t, now, days=7) -> int:
    plan = status._plan_file(p, t)
    if not plan:
        return 0
    try:
        with open(plan, errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return 0
    wt = project.worktree_path(p, t)
    if not os.path.isdir(wt):
        return 0
    n = 0
    for line in lines:
        m = LEDGER_RE.match(line)
        if not m:
            continue
        ct = _commit_time(wt, m.group(1))
        if ct is not None and now - ct <= days * DAY:
            n += 1
    return n


def verify_failures(project_name, track, now, days=7) -> int:
    n = 0
    try:
        with open(_verify_path()) as f:
            raw = f.read().splitlines()
    except OSError:
        return 0
    for line in raw:
        try:
            r = json.loads(line)
            if (r["project"] == project_name and r["track"] == track and not r["ok"]
                    and now - r["ts"] <= days * DAY):
                n += 1
        except (ValueError, KeyError, TypeError):
            continue
    return n


def _plural(n, one, many):
    return f"{n} {one if n == 1 else many}"


def suggestions(cfg, p, st, now) -> list:
    sent = st.setdefault("quality_sent", {})
    out = []
    for t in p.tracks.values():
        key = f"{p.name}/{t.name}"
        reviews = ledger_fixes(p, t, now)
        fails = verify_failures(p.name, t.name, now)
        if reviews + fails < THRESHOLD or now - sent.get(key, float("-inf")) < 7 * DAY:
            continue
        parts = []
        if reviews:
            parts.append(_plural(reviews, "review", "reviews") + " needed fixes")
        if fails:
            parts.append(_plural(fails, "PR check", "PR checks") + " failed")
        offers = []
        if t.model != "opus":
            offers.append(f"tracks.{t.name}.model: opus (controller)")
        if t.reviewer_model != "opus":
            offers.append(f"tracks.{t.name}.reviewer: opus")
        tail = ("suggest " + " or ".join(offers)) if offers else "already on opus for both, look at the brief instead"
        out.append(f"{key}: quality: {' and '.join(parts)} this week; {tail}")
        sent[key] = now
    return out
