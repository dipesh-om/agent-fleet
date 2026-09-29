"""Per-track status rows and their table."""
import glob
import os
import re
import time
import types

from . import detect, github, project, supervisor, tasks, tmux, transcript

# (p, track, rec, info, pane) -> state name or None. `fleet status` installs detect_state;
# library callers (and tests) leave it unset and see plain "running".
STATE_HOOK = None

COLUMNS = (("track", "track"), ("state", "state"), ("tasks", "tasks"), ("pr", "PR"), ("last", "last"))


def ago(seconds) -> str:
    s = int(seconds)
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{s // 60}m ago"
    if s < 86400:
        return f"{s // 3600}h ago"
    return f"{s // 86400}d ago"


def plan_file(p, t):
    wt = project.worktree_path(p, t)
    if t.plan:
        return tasks.resolve(t.plan, t.name, wt)
    found = glob.glob(os.path.join(wt, "docs", "**", "plans", "*.md"), recursive=True)
    found = [f for f in found if os.path.isfile(f)]
    return max(found, key=os.path.getmtime) if found else None


def _tasks(p, t):
    """"done/total" for the track's plan (rules in tasks.count), or "-"."""
    path = plan_file(p, t)
    if not path:
        return "-"
    try:
        with open(path, errors="replace") as f:
            got = tasks.count(f.read())
    except OSError:
        return "-"
    return f"{got[0]}/{got[1]}" if got else "-"


def fetch_prs(p):
    """All PRs of the project's repo, or None when gh failed."""
    prs = github.gh_json(p.repo, "pr", "list", "--state", "all", "--limit", "200",
                         "--json", "number,headRefName,state,isDraft,isCrossRepository")
    if not isinstance(prs, list):
        return None
    return [x for x in prs if isinstance(x, dict) and isinstance(x.get("number"), int)]


def pr_for(prs, branch):
    """The track's PR dict: an open one if any, else the newest; None when there is none."""
    mine = [x for x in prs if x.get("headRefName") == branch and not x.get("isCrossRepository")]
    if not mine:
        return None
    open_ = [x for x in mine if x.get("state") == "OPEN"]
    return max(open_ or mine, key=lambda x: x["number"])


def _merged(prs, branch):
    return prs is not None and any(x.get("headRefName") == branch and x.get("state") == "MERGED"
                                    and not x.get("isCrossRepository") for x in prs)


_KIND_STATE = (("limit", "limit"), ("hung", "hung"), ("stalled", "stalled"), ("dead-subagent", "stalled"),
               ("asking", "asking"), ("finished", "finished"))


def detect_state(p, track, rec, info, pane, now=None):
    """limit, hung, stalled, asking, finished, coding (busy) or idle, from the same detectors as the tick."""
    now = time.time() if now is None else now
    kinds = {c.kind for c in detect.session_conditions(rec["name"], pane, info, now)}
    for kind, state in _KIND_STATE:
        if kind in kinds:
            return state
    return "coding" if tmux.is_busy(pane or "") else "idle"


def _refine(p, t, rec, info, pane):
    hook = STATE_HOOK
    if hook is None:
        return None
    try:
        return hook(p, t.name, rec, info, pane)
    except Exception:
        return None


def target_text(rec) -> str:
    """An adopted record's tmux target as a human writes it: legacy:myapp-a."""
    return (rec.get("tmux_target") or "").replace("=", "")


def adopted_mode(rec) -> str:
    return "watch-only" if supervisor.observing(rec) else "live"


_NOTES = {"changed": "window changed", "gone": "window gone"}
_NOT_LIVE = ("window changed", "down", "exited", "stopped")
_PLAIN = ("running", "idle", "coding")


def _adopted_cells(rec, row, detected, age):
    """State and last cells of an adopted track: 'adopted (watch-only|live)', then
    '<window note>, <detected event>, <age> [target legacy:myapp-a]'."""
    row["state"] = f"adopted ({adopted_mode(rec)})"
    bits = [_NOTES.get(tmux.window_state(rec["name"])), detected if detected not in _PLAIN else None, age]
    bits = [b for b in bits if b]
    row["last"] = " ".join(filter(None, [", ".join(bits), f"[target {target_text(rec)}]"]))


def adopted_only_rows(project_name, skip, now=None):
    """Rows of the adopted tracks of a project that fleet.yaml does not list (or that has no fleet.yaml)."""
    now = time.time() if now is None else now
    rows = []
    for rec in supervisor.all_sessions():
        if not rec.get("adopted") or rec.get("kind", "track") != "track" or rec.get("project") != project_name:
            continue
        if rec.get("track") in skip:
            continue
        row = {"track": rec["track"], "state": None, "tasks": "-", "pr": "-", "last": "-"}
        age = detected = None
        info = None
        if rec.get("cwd") and rec.get("session_id"):
            info = transcript.read(rec["cwd"], rec["session_id"])
            if info.exists and info.mtime:
                age = ago(now - info.mtime)
        if rec.get("enabled", True) and STATE_HOOK is not None and tmux.window_state(rec["name"]) == "ok":
            detected = _refine(None, types.SimpleNamespace(name=rec["track"]), rec, info,
                              tmux.capture(rec["name"]))
        _adopted_cells(rec, row, detected, age)
        rows.append(row)
    return rows


def adopted_projects(known):
    """Project names that have adopted track records but are not in `known`, sorted."""
    return sorted({r["project"] for r in supervisor.all_sessions()
                   if r.get("adopted") and r.get("kind", "track") == "track" and r.get("project")
                   and r.get("track") and r["project"] not in known})


def build_rows(p, prs, now=None):
    now = time.time() if now is None else now
    live = None
    rows = []
    for t in p.tracks.values():
        name = f"{p.name}/{t.name}"
        rec = supervisor.get(name)
        row = {"track": t.name, "state": None, "tasks": _tasks(p, t), "pr": "?", "last": "-"}
        if prs is not None:
            pr = pr_for(prs, t.branch)
            row["pr"] = f"#{pr['number']}" if pr else "-"
        info = None
        if rec is not None and rec.get("cwd") and rec.get("session_id"):
            info = transcript.read(rec["cwd"], rec["session_id"])
            if info.exists and info.mtime:
                row["last"] = ago(now - info.mtime)
        if rec is None:
            pending = [a for a in t.after if not _merged(prs, p.tracks[a].branch)]
            if pending:
                row["state"] = "waiting"
                row["last"] = "after: " + ", ".join(pending)
            else:
                row["state"] = "down"
        elif not rec.get("enabled", True):
            row["state"] = "stopped"
        else:
            if live is None:
                live = tmux.windows()
            if name not in live:
                row["state"] = "window changed" if tmux.window_state(name) == "changed" else "down"
            elif not live[name]:
                row["state"] = "exited"
            else:
                pane = tmux.capture(name) if STATE_HOOK is not None else ""
                row["state"] = _refine(p, t, rec, info, pane) or "running"
                if supervisor.observing(rec):
                    row["state"] += " (observing)"
        if rec is not None and rec.get("adopted"):
            seen = (row["state"] or "").replace(" (observing)", "")
            aged = row["last"] if row["last"] != "-" else None
            _adopted_cells(rec, row, seen if seen not in _NOT_LIVE else None, aged)
        rows.append(row)
    return rows


def track_rows(p, now=None) -> list:
    return build_rows(p, fetch_prs(p), now) + adopted_only_rows(p.name, set(p.tracks), now)


def format_table(rows) -> str:
    cols = [(k, h) for k, h in COLUMNS]
    widths = {k: max([len(h)] + [len(str(r.get(k, ""))) for r in rows]) for k, h in cols}
    lines = []
    for cells in [{k: h for k, h in cols}] + rows:
        lines.append("  ".join(str(cells.get(k, "")).ljust(widths[k]) for k, _ in cols).rstrip())
    return "\n".join(lines)


def trim(text, limit=200):
    s = " ".join((text or "").split())
    return s if len(s) <= limit else s[:limit - 1].rstrip() + "…"
