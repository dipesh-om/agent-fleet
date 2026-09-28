"""Quality signal: a track whose reviews keep needing fixes or whose PR checks keep failing.

The governor only suggests a model change; nothing here edits fleet.yaml.
"""
import fcntl
import json
import os
import re
import subprocess
import time

from . import ghwatch, paths, project, status

DAY = 86400
THRESHOLD = 3
SHA_RE = r"[0-9a-f]{7,40}"
LEDGER_RE = re.compile(r"^\s*(?:- )?Task \d+ - (" + SHA_RE + r"(?:,\s*" + SHA_RE + r")*) - review: fixes")
KEEP_VERIFY_DAYS = 30


def _verify_path():
    return os.path.join(paths.state_dir(), "verify.jsonl")


def record_verify(project_name, pr, track, ok, ts=None) -> None:
    if track is None:
        snap = ghwatch.load_snapshot(project_name) or {}
        entry = snap.get(str(pr))
        track = entry.get("track") if isinstance(entry, dict) else None
    rec = {"ts": time.time() if ts is None else ts, "project": project_name, "pr": pr,
           "track": track, "ok": bool(ok)}
    path = _verify_path()
    with open(path + ".lock", "a") as lock:  # concurrent verify runs must not lose each other's record
        fcntl.flock(lock, fcntl.LOCK_EX)
        kept = []
        try:
            with open(path) as f:
                for line in f.read().splitlines():
                    try:
                        if rec["ts"] - json.loads(line)["ts"] <= KEEP_VERIFY_DAYS * DAY:
                            kept.append(line)
                    except (ValueError, KeyError, TypeError):
                        continue
        except OSError:
            pass
        kept.append(json.dumps(rec))
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            f.write("\n".join(kept) + "\n")
        os.replace(tmp, path)


def _commit_time(cwd, sha):
    try:
        r = subprocess.run(["git", "-C", cwd, "log", "-1", "--format=%ct", sha, "--"],
                           capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        return int(r.stdout.strip()) if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def ledger_fixes(p, t, now, days=7) -> int:
    plan = status.plan_file(p, t)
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
        ct = None
        for sha in reversed(re.split(r",\s*", m.group(1))):  # dated by the last sha that resolves
            ct = _commit_time(wt, sha)
            if ct is not None:
                break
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
        if now - sent.get(key, float("-inf")) < 7 * DAY:
            continue  # cheap check first: no git or log work inside the 7 days
        reviews = ledger_fixes(p, t, now)
        fails = verify_failures(p.name, t.name, now)
        if reviews + fails < THRESHOLD:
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
