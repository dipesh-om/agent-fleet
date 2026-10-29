"""Lane state from `claude agents --json`, transcript growth and tmux activity; live adoption of lanes."""
import json
import os
import re
import subprocess
from dataclasses import dataclass

from .. import paths, supervisor, tmux, transcript
from . import queue

GROWTH_WINDOW_S = 600
SUFFIX_RE = re.compile(r"-[0-9a-f]{2}$")


class LaneError(Exception):
    pass


@dataclass
class LaneState:
    name: str
    status: str  # busy | idle | down | unknown (`claude agents` failed: nothing is known about the lane)
    session_id: str = None
    cwd: str = None
    transcript_grew_10m: bool = False
    idle_s: int = 0


def agents():
    """lane name (trailing -xx stripped) -> newest agent row of `claude agents --json`.
    {} means claude answered with no sessions; None means it could not be asked (failure, timeout, bad JSON)."""
    try:
        r = subprocess.run([paths.claude_cmd(), "agents", "--json"], capture_output=True, text=True, timeout=30)
        rows = json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if isinstance(rows, dict):
        rows = rows.get("agents") or []
    if not isinstance(rows, list):
        return None
    out = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("name"), str):
            continue
        name = SUFFIX_RE.sub("", row["name"])
        if name not in out or (row.get("startedAt") or 0) >= (out[name].get("startedAt") or 0):
            out[name] = row
    return out


def _activity(sess):
    """window name -> window_activity (unix seconds), or None when the tmux session is missing."""
    r = tmux.tmux("list-windows", "-t", "=" + sess, "-F", "#{window_name}\t#{window_activity}")
    if r.returncode != 0:
        return None
    out = {}
    for line in r.stdout.splitlines():
        n, _, a = line.partition("\t")
        if a.strip().isdigit():
            out[n] = int(a)
    return out


def _sizes_path():
    return os.path.join(paths.home(), "fleet", "pool", "lanes.json")  # reading must not create the folder


def _load_sizes():
    try:
        with open(_sizes_path()) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_sizes(d):
    queue.pool_dir()
    tmp = _sizes_path() + ".tmp"
    with paths.open_private(tmp) as f:
        json.dump(d, f)
    os.replace(tmp, _sizes_path())


def states(cfg, now, save=True) -> dict:
    """LaneState for every configured lane. Missing from the agents JSON, or no window: down.
    When `claude agents` or tmux itself fails every lane is "unknown" (never down) and nothing is saved."""
    rows = agents()
    act = _activity(cfg["tmux_session"]) if rows is not None else None
    if rows is None or act is None:
        return {lane: LaneState(lane, "unknown") for lane in cfg["lanes"]}
    prev = _load_sizes()
    cur, out = {}, {}
    for lane in cfg["lanes"]:
        row = rows.get(lane)
        if row is None or lane not in act:
            out[lane] = LaneState(lane, "down", (row or {}).get("sessionId"), (row or {}).get("cwd"))
            if lane in prev:
                cur[lane] = prev[lane]
            continue
        sid, cwd = row.get("sessionId"), row.get("cwd")
        sizes = {p: transcript.size(p) for p in transcript.session_files(cwd, sid)} if cwd else {}
        old = prev.get(lane) or {}
        old_sizes = old.get("sizes")
        grew_at = old.get("grew_at")
        if old_sizes is not None and any(s > old_sizes.get(p, 0) for p, s in sizes.items()):
            grew_at = now
        cur[lane] = {"sizes": sizes, "grew_at": grew_at}
        status = "busy" if row.get("status") == "busy" else "idle"
        out[lane] = LaneState(lane, status, sid, cwd,
                              grew_at is not None and now - grew_at <= GROWTH_WINDOW_S,
                              max(0, now - act[lane]))
    if save:  # a dry run must not move the growth baseline
        _save_sizes(cur)
    return out


def register(cfg, lane) -> dict:
    """Adopt the live lane window as an observe-off, never-restarted record `pool/<lane>`.

    `lane` is a configured lane name or "coordinator" (the window named cfg["coordinator"]).
    Same window checks as `fleet adopt`; raises LaneError on refusal."""
    if lane == "coordinator":
        window = cfg["coordinator"]
    elif lane in cfg["lanes"]:
        window = lane
    else:
        raise LaneError(f"{lane} is not a configured lane")
    sess = cfg["tmux_session"]
    if sess == tmux.session():
        raise LaneError(f"tmux session '{sess}' is fleet's own; pool lanes live in another session")
    matches = tmux.window_matches(sess, window)
    if not matches:
        raise LaneError(f"tmux window {sess}:{window} does not exist; pool never creates windows")
    if len(matches) > 1:
        raise LaneError(f"more than one window in '{sess}' is named '{window}'")
    _pid, panes, wid = matches[0]
    if panes != 1:
        raise LaneError(f"window {sess}:{window} has {panes} panes; pool needs a window with exactly one pane")
    found = agents()
    if found is None:
        raise LaneError("`claude agents --json` failed; cannot adopt a lane now")
    row = found.get(window)
    if not row or not row.get("sessionId") or not row.get("cwd"):
        raise LaneError(f"no session named {window} in `claude agents --json`")
    name = f"pool/{lane}"
    rec = {"name": name, "cwd": os.path.realpath(row["cwd"]), "session_id": row["sessionId"], "kind": "pool",
           "adopted": True, "tmux_target": f"{sess}:{window}", "window_id": wid,
           "restart": False, "observe": False, "enabled": True}

    def guard(old, everyone):
        if old is not None and not old.get("adopted"):
            raise ValueError(f"{name} is already registered and not adopted; refusing to touch it")
    try:
        supervisor.replace(rec, guard)
    except ValueError as e:
        raise LaneError(str(e))
    return rec
