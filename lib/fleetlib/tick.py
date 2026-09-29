"""fleet-tick: keep sessions alive, guard usage, detect changes, hand the governor one batch.

The batch is typed into the governor as ONE line, its lines joined by " / ", and Enter submits it.

Steps 1 and 2 (supervisor sync, usage guard) run first and independently. Every step runs in
its own try/except that logs the traceback to tick.log and carries on, so one broken detector
never stops restarts or the usage guard.
"""
import copy
import fcntl
import os
import sys
import time
import traceback
from datetime import datetime, timezone

from . import (clock, config, detect, events, ghwatch, governor, investigator, paths, project, pushing,
               quality, supervisor, tmux, transcript)

LOG_MAX = 1_000_000
LOG_KEEP = 500_000
PENDING_MAX = 500
USAGE_CMD = "claude -p /usage"


# -- log and lock

def _log_path():
    return os.path.join(paths.state_dir(), "tick.log")


def _trim_log(p):
    try:
        if os.path.getsize(p) <= LOG_MAX:
            return
        with open(p, "rb") as f:
            f.seek(-LOG_KEEP, os.SEEK_END)
            data = f.read()
        nl = data.find(b"\n")
        data = data[nl + 1:] if nl >= 0 else b""
        tmp = f"{p}.{os.getpid()}.tmp"
        with paths.open_private(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, p)
    except OSError:
        pass


_dry = False


def log(msg):
    if _dry:  # a dry run touches no files
        print(str(msg).rstrip(), file=sys.stderr)
        return
    try:
        p = _log_path()
        _trim_log(p)
        with paths.open_private(p, "a") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {str(msg).rstrip()}\n")
    except OSError:
        pass


def _lock_fd():
    return os.open(os.path.join(paths.state_dir(), "tick.lock"), os.O_CREAT | os.O_RDWR, 0o600)


def _step(label, fn, default=None):
    try:
        return fn()
    except Exception:
        log(f"{label} failed:\n{traceback.format_exc()}")
        return default


# -- detectors

def _check_sessions(p, st, live, now, tz=None, dry=False):
    """(event lines, a limit condition is new) for the registered, live tracks of one project."""
    conds, scope = [], set()
    for t in p.tracks.values():
        name = f"{p.name}/{t.name}"
        rec = supervisor.get(name)
        if rec is None or not rec.get("enabled", True) or not live.get(name):
            continue  # only registered sessions with Claude running are ever looked at

        def one(rec=rec, name=name):
            pane = tmux.capture(name)
            info = transcript.read(rec["cwd"], rec["session_id"])
            return detect.session_conditions(name, pane, info, time.time(), tz)
        got = _step(f"{name} detectors", one)
        if got is None:
            continue
        if supervisor.observing(rec) and not dry:
            _note_observed(st, name, got)  # detected, logged once, never sent to the governor
            continue
        conds.extend(got)
        scope.add(name)
    limit_new = any(c.kind == "limit" and c.key not in st["active"] for c in conds)
    return events.fresh(st, conds, scope), limit_new


def _note_observed(st, name, conds):
    seen = st.setdefault("observed", {})
    present = {c.key for c in conds}
    for key in [k for k in seen if events._name(k) == name and k not in present]:
        del seen[key]
    for c in conds:
        if c.key not in seen:
            seen[c.key] = time.time()
            log(f"observed: {name} {c.text}")


def forget_observed(name):
    """Drop `name`'s remembered observed conditions from tick.json (best effort, under the tick lock)."""
    fd = _lock_fd()
    try:
        end = time.time() + 2
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.time() > end:
                    return  # a tick is running; it prunes on its own
                time.sleep(0.05)
        st = events.load_state()
        keys = [k for k in st.get("observed", {}) if events._name(k) == name]
        if keys:
            for k in keys:
                del st["observed"][k]
            events.save_state(st)
    finally:
        os.close(fd)


def _prune_observed(st):
    """Forget observed conditions of names that are no longer observing records."""
    watching = {s["name"] for s in supervisor.all_sessions() if supervisor.observing(s)}
    seen = st.get("observed", {})
    for k in [k for k in seen if events._name(k) not in watching]:
        del seen[k]


def _hold_observed(lines, dry):
    """Real ticks log, and drop, event lines about an observing record's track."""
    if dry:
        return lines
    keep = []
    for line in lines:
        name = line.split(":", 1)[0]
        if supervisor.observing(supervisor.get(name)):
            log(f"observed: {line}")
        else:
            keep.append(line)
    return keep


def _check_github(p, dry):
    snap = ghwatch.snapshot(p)
    if snap is None:
        log(f"gh: {p.name}: pr list failed or printed garbage; no GitHub events this tick")
        return []
    lines = ghwatch.diff(p, ghwatch.load_snapshot(p.name), snap)
    if not dry:
        ghwatch.save_snapshot(p.name, snap)
    return lines


def _check_project(cfg, p, st, live, now, dry):
    lines, limit = [], False
    got = _step(f"{p.name} sessions", lambda: _check_sessions(p, st, live, now, cfg.get("timezone") or "UTC", dry))
    if got:
        lines += got[0]
        limit = got[1]
    lines += _hold_observed(_step(f"{p.name} github", lambda: _check_github(p, dry), []) or [], dry)
    lines += _hold_observed(_step(f"{p.name} quality", lambda: quality.suggestions(cfg, p, st, now), []) or [], dry)
    return lines, limit


def _digests(cfg, st, now):
    keys = clock.due_digests(cfg, datetime.fromtimestamp(now, timezone.utc), st["digest_fired"])
    if not keys:
        return []
    lines = [f"digest {k[-5:]}" for k in keys]
    clock.mark_fired(st, keys)
    return lines


# -- delivery

def _deliver(st, cfg, now, dry):
    """Take a batch and hand it to the governor; a refused batch goes back to the front."""
    batch = events.take_batch(st, now)
    if not batch:
        return None
    text = events.format_batch(batch, now, cfg.get("timezone") or "UTC")
    if dry:
        return text
    ok = False
    try:
        ok = governor.deliver(text)
    except Exception:
        log(f"deliver failed:\n{traceback.format_exc()}")
    if governor.blocked:
        log("governor input blocked: the batch was typed but Enter failed; "
            "the text may sit in the governor's input box and hold back later ticks")
    if not ok:
        st["pending"][0:0] = batch
        del st["sent"][len(st["sent"]) - len(batch):]  # undelivered events don't count towards the cap
        return None
    return text


# -- main

def _run(dry):
    global _dry
    _dry = dry
    now = time.time()
    cfg = _step("config", config.load_config)
    if cfg is None:
        cfg = copy.deepcopy(config.DEFAULTS)
    st = events.load_state()
    _prune_observed(st)
    lines = []
    out = []

    if dry:
        recs = supervisor.all_sessions()
        adopted = [s for s in recs if s.get("adopted")]
        out.append(f"dry run: would sync {len(recs) - len(adopted)} registered sessions "
                   "and restart any that stopped (skipped)")
        if adopted:
            out.append(f"dry run: {len(adopted)} adopted (observing/watch-only) are never restarted "
                       "unless cut over with --live --restart")
        out.append(f"dry run: would run the usage guard ({USAGE_CMD}, at most every 10 min; skipped)")
    else:
        def sync():
            acted = supervisor.sync()
            for a in acted:
                log(f"sync: {a}")
            return [a for a in acted if a.endswith((": created", ": restarted"))]
        lines += _step("supervisor sync", sync, []) or []
        lines += _step("usage guard", lambda: pushing.usage_guard(cfg, st, now), []) or []

    listed = _step("tmux windows", tmux.windows, None)  # None: the listing failed
    live = listed or {}
    projects = _step("projects", lambda: project.list_projects(cfg), []) or []
    if not dry:  # reports and cleans up finished investigations
        lines += _step("investigator", lambda: investigator.check(cfg, now, listed), []) or []
    limit = False
    for p in projects:
        got = _step(f"{p.name} checks", lambda: _check_project(cfg, p, st, live, now, dry))
        if got:
            lines += got[0]
            limit = limit or got[1]
    if limit and not dry:
        lines += _step("usage guard (limit)", lambda: pushing.usage_guard(cfg, st, now, force=True), []) or []
    lines += _step("digest", lambda: _digests(cfg, st, now), []) or []

    events.enqueue(st, lines)
    if len(st["pending"]) > PENDING_MAX:
        n = len(st["pending"]) - PENDING_MAX
        log(f"pending queue over {PENDING_MAX}: dropped {n} oldest pending events")
        del st["pending"][:n]
    delivered = None
    # the human may have paused while the detectors ran: look at the marker right before delivering
    paused = events.is_paused()
    if dry or not paused:
        delivered = _step("delivery", lambda: _deliver(st, cfg, now, dry))
    if dry:
        if paused:
            out.append("dry run: events are paused (fleet govern --resume); the batch below would be held")
        out.append(delivered if delivered else "dry run: no events")
        print("\n".join(out))
        return 0
    if not _step("save state", lambda: events.save_state(st) or True, False):
        log("state was not saved")
    result = ("batch delivered" if delivered else
              "governor input blocked" if governor.blocked else
              "events paused" if paused else "nothing delivered")
    log(f"tick: {len(lines)} new events, {len(st['pending'])} pending, {result}")
    return 0


def main(argv) -> int:
    if any(a in ("-h", "--help") for a in argv):
        print("usage: fleet-tick [--dry-run]")
        return 0
    if any(a != "--dry-run" for a in argv):
        print("usage: fleet-tick [--dry-run]", file=sys.stderr)
        return 2
    dry = "--dry-run" in argv
    if dry:
        return _run(True)
    fd = _lock_fd()
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log("previous tick still running; skipping this one")
            return 0
        return _run(False)
    finally:
        os.close(fd)
