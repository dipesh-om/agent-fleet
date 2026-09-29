"""Declarative registry of sessions -> tmux windows running Claude Code.

`sync` makes reality match the registry and is safe to run on a timer: it
recreates missing windows and restarts sessions that have dropped back to a
bare shell.
"""
import contextlib
import fcntl
import json
import os
import tempfile
import uuid

from . import paths, tmux
from .tmux import sq

# Deny rules every track session is launched with (beats allow in every mode): a track is not the
# human, so it may not type into the governor or any session. Tracks are told to run none of these.
TRACK_DENY = ("Bash(tmux:*)", "Bash(fleet-say:*)", "Bash(fleet:*)")

DEFAULTS = {"enabled": True, "rc": None, "model": None, "effort": None, "mode": None, "env": {},
            "prompt": None, "kind": "track", "project": None, "track": None, "unset": [], "disallowed": []}


class RegistryError(Exception):
    pass


def observing(rec) -> bool:
    """An adopted record that fleet only watches. Fails closed: a record without `observe` observes."""
    return bool(rec and rec.get("adopted")) and rec.get("observe", True)


def _read(strict):
    p = paths.sessions_path()
    try:
        with open(p) as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("sessions"), list):
            return d
        err = "unexpected shape"
    except FileNotFoundError:
        return {"sessions": []}
    except (OSError, ValueError) as e:
        err = str(e)
    if strict:
        raise RegistryError(f"{p} is unreadable ({err}); fix or remove it before changing sessions")
    return {"sessions": []}


def _load():
    """Readers degrade to an empty registry."""
    return _read(False)


def _save(d):
    p = paths.sessions_path()
    fd, tmp = tempfile.mkstemp(prefix="sessions.", suffix=".tmp", dir=os.path.dirname(p))
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(d, f, indent=2)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def _edit():
    """Locked load-modify-save; writers never start from an unparseable file."""
    with open(os.path.join(paths.state_dir(), "sessions.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        d = _read(True)
        yield d
        _save(d)


def all_sessions():
    return _load()["sessions"]


def get(name):
    return next((s for s in all_sessions() if s["name"] == name), None)


def register(rec):
    with _edit() as d:
        old = next((s for s in d["sessions"] if s["name"] == rec["name"]), None)
        # keep what the caller does not manage (e.g. `paused_by`), so a set-model during a pause still resumes
        new = {**{k: v for k, v in (old or {}).items() if k not in DEFAULTS}, **DEFAULTS, **rec}
        new["env"] = dict(new["env"] or {})
        new["session_id"] = (old or {}).get("session_id") or rec.get("session_id") or str(uuid.uuid4())
        d["sessions"] = [s for s in d["sessions"] if s["name"] != rec["name"]] + [new]
    return new


def replace(rec, guard=None):
    """Swap in exactly this record (nothing carried over) in one locked edit.

    guard(old_record_or_None, all_records) may raise to refuse; nothing is written then."""
    with _edit() as d:
        old = next((s for s in d["sessions"] if s["name"] == rec["name"]), None)
        if guard:
            guard(old, d["sessions"])
        new = {**DEFAULTS, **rec}
        new["env"] = dict(new["env"] or {})
        d["sessions"] = [s for s in d["sessions"] if s["name"] != rec["name"]] + [new]
    return new


def modify(name, fn):
    """Locked read-modify-write of one record: fn(record) edits it in place (or raises to refuse)."""
    with _edit() as d:
        rec = next((s for s in d["sessions"] if s["name"] == name), None)
        fn(rec)


def unregister(name):
    with _edit() as d:
        d["sessions"] = [s for s in d["sessions"] if s["name"] != name]


def set_enabled(name, on):
    with _edit() as d:
        for s in d["sessions"]:
            if s["name"] == name:
                s["enabled"] = bool(on)


def update(name, fields=None, remove=()):
    """Set or remove fields of one record (e.g. `paused_by`)."""
    with _edit() as d:
        for s in d["sessions"]:
            if s["name"] == name:
                s.update(fields or {})
                for key in remove:
                    s.pop(key, None)


def has_transcript(rec):
    return os.path.exists(os.path.join(paths.claude_project_dir(rec["cwd"]),
                                       rec["session_id"] + ".jsonl"))


def launch_cmd(rec):
    """Command to run in the window.

    --resume is only safe when the pinned session's transcript exists;
    otherwise the session is created with --session-id and the first prompt.
    """
    # bin/ entry scripts run under umask 077 and tmux passes it on; a session's own files (docker
    # bind mounts read them) get the usual 022. Fleet's state files use explicit modes instead.
    parts = [f"cd {sq(rec['cwd'])} && umask 022 &&"]
    env = rec.get("env") or {}
    unset = rec.get("unset") or []
    if env or unset:
        parts.append("env " + " ".join([f"-u {sq(k)}" for k in unset] + [sq(f"{k}={v}") for k, v in env.items()]))
    parts.append("claude" if paths.claude_cmd() == "claude" else sq(paths.claude_cmd()))
    if rec.get("model"):
        parts.append("--model " + sq(rec["model"]))
    if rec.get("effort"):
        parts.append("--effort " + sq(rec["effort"]))
    if rec.get("mode"):
        parts.append("--permission-mode " + sq(rec["mode"]))
    if rec.get("disallowed"):
        # Claude Code's deny rules (deny beats allow in every mode). The flag takes a list, so it goes
        # before other flags: the prompt at the very end must not be read as one more rule.
        parts.append("--disallowedTools " + sq(",".join(rec["disallowed"])))
    if rec.get("user_settings_only"):
        # Only the user's own settings: a repo's committed hooks, allow rules and MCP servers are not
        # loaded. After --disallowedTools, whose list must not read the flags below as more rules.
        parts.append("--setting-sources 'user' --strict-mcp-config")
    if rec.get("rc"):
        parts.append("--remote-control " + sq(rec["rc"]))
    if has_transcript(rec):
        parts.append("--resume " + sq(rec["session_id"]))
    else:
        parts.append("--session-id " + sq(rec["session_id"]))
        if rec.get("prompt"):
            parts.append(sq(rec["prompt"]))
    return " ".join(parts)


def start_window(rec):
    """Create the window with the command as its process.

    send-keys into a freshly created window races the shell's startup: the
    text lands in the input buffer and can be replayed, running it twice.
    Trailing `exec bash -l` keeps the window alive after Claude exits so the
    supervisor can see a bare shell and restart it.
    """
    tmux.new_window(rec["name"], rec["cwd"], launch_cmd(rec) + "; exec bash -l")


def sync():
    recs = [s for s in all_sessions() if s.get("enabled", True)]
    tmux.ensure_server()
    existing = tmux.windows()
    acted = []
    for rec in recs:
        name = rec["name"]
        if rec.get("kind") == "investigator":
            continue  # one-off: the tick reports and cleans it up; a dead one is never restarted
        if rec.get("adopted"):
            # Somebody else's window: watch-only unless the human opted in (`fleet adopt --restart`),
            # and even then never created, only relaunched (--resume) when Claude has left a bare shell.
            if not rec.get("restart") or observing(rec):
                continue  # observing: another supervisor may still drive this window
            state, row = tmux.adopted_window(rec.get("tmux_target") or "", rec.get("window_id"))
            if state == "changed":
                acted.append(f"{name}: SKIP (adopted window changed: re-adopt with --force)")
            elif state == "gone" or name not in existing:
                acted.append(f"{name}: SKIP (adopted window is gone)")
            elif row[1] != 1:
                acted.append(f"{name}: SKIP (adopted window has {row[1]} panes)")
            elif not existing[name] and (not os.path.isdir(rec["cwd"]) or not has_transcript(rec)):
                acted.append(f"{name}: SKIP (adopted: no session to resume)")
            elif not existing[name]:
                tmux.send_keys(name, launch_cmd(rec), "Enter")
                acted.append(f"{name}: restarted")
        elif not os.path.isdir(rec["cwd"]):
            acted.append(f"{name}: SKIP (missing dir)")
        elif name not in existing:
            start_window(rec)
            acted.append(f"{name}: created")
        elif not existing[name]:
            tmux.send_keys(name, launch_cmd(rec), "Enter")
            acted.append(f"{name}: restarted")
    return acted


def stop(name):
    import time
    rec = get(name)
    if rec is not None and rec.get("adopted"):
        return  # never C-c or kill a pane fleet did not start
    tmux.send_keys(name, "C-c")
    time.sleep(1)
    tmux.kill_window(name)


def state(name):
    rec = get(name)
    if rec is not None and not rec.get("enabled", True):
        return "disabled"
    live = tmux.windows()
    if name not in live:
        return "down"
    return "running" if live[name] else "exited"
