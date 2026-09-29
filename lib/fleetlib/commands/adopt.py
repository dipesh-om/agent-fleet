"""fleet adopt: register a session that already runs in some tmux window, without touching it."""
import os
import re
import sys

from .. import config, paths, project, supervisor, tmux

USAGE = """\
usage: fleet adopt <project> <track> --session-id <uuid> --cwd <dir> --tmux-target <session:window>
                   [--no-restart | --restart] [--force]
       fleet adopt --live <project> <track> [--restart]
       fleet adopt --remove <project> <track>

Watch a session that already runs in a tmux window of any tmux session. Nothing is started,
restarted, renamed or typed by adopting. By default the session is watch-only (--no-restart):
the supervisor never relaunches it. --restart lets the supervisor run `claude --resume <id>`
in that same window when Claude has left a bare shell there (the window is never created or
killed). --force replaces an earlier adoption of the same project/track.

A new adoption is observe-only: fleet-tick detects events but sends none to the governor and
fleet-say refuses (--adopted overrides), so the old supervisor and fleet never both drive the
session. After the old supervisor is off for that session, `fleet adopt --live` ends observing
(--restart also opts in to relaunch). `--remove` deletes the record only."""

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
VALUE_FLAGS = ("--session-id", "--cwd", "--tmux-target")
BOOL_FLAGS = ("--restart", "--no-restart", "--force", "--remove", "--live")


def _parse(args):
    opts, pos, i = {}, [], 0
    while i < len(args):
        a = args[i]
        if a in VALUE_FLAGS:
            if i + 1 >= len(args):
                raise ValueError(f"{a} needs a value")
            opts[a] = args[i + 1]
            i += 2
            continue
        if a in BOOL_FLAGS:
            opts[a] = True
        elif a.startswith("-"):
            raise ValueError(f"unknown option {a}")
        else:
            pos.append(a)
        i += 1
    return opts, pos


def _fail(msg):
    print(f"fleet adopt: {msg}", file=sys.stderr)
    return 1


def _only(opts, allowed, what):
    """Refuse options that mean nothing for this form (a silently ignored flag hides mistakes)."""
    extra = [k for k in opts if k not in allowed]
    if extra:
        return _fail(f"{', '.join(extra)} do{'es' if len(extra) == 1 else ''} not apply to {what}")
    return None


def _remove(pos, opts):
    bad = _only(opts, ("--remove",), "--remove")
    if bad:
        return bad
    if len(pos) != 2:
        print(f"fleet adopt: expected <project> <track>\n{USAGE}", file=sys.stderr)
        return 1
    name = f"{pos[0]}/{pos[1]}"
    rec = supervisor.get(name)
    if rec is None:
        return _fail(f"{name} is not registered")
    if not rec.get("adopted"):
        return _fail(f"{name} is not adopted (fleet started it); use fleet stop")
    supervisor.unregister(name)
    _forget(name)
    print(f"{name}: no longer watched; its tmux window ({rec['tmux_target'].replace('=', '')}) was not touched")
    return 0


def _forget(name):
    try:
        from .. import tick
        tick.forget_observed(name)
    except Exception:
        pass  # the next tick prunes it anyway


def _project_file(proj):
    try:
        cfg = config.load_config()
    except config.ConfigError:
        cfg = None
    return os.path.join(paths.projects_dir(cfg), proj, "fleet.yaml")


def _track_settings(proj, track):
    """rc/mode/model/effort/env from the project file's track, for a --restart relaunch; {} without one."""
    from .launch import track_record
    try:
        cfg = config.load_config()
        p = project.load_project(proj, cfg)
        if track not in p.tracks:
            return {}
        rec = track_record(p, p.tracks[track], cfg)
    except Exception:
        return {}
    return {k: rec[k] for k in ("rc", "mode", "model", "effort", "env")}


def _live(pos, opts):
    bad = _only(opts, ("--live", "--restart", "--no-restart"), "--live")
    if bad:
        return bad
    if len(pos) != 2:
        print(f"fleet adopt: expected <project> <track>\n{USAGE}", file=sys.stderr)
        return 1
    if opts.get("--restart") and opts.get("--no-restart"):
        return _fail("--restart and --no-restart contradict each other")
    name = f"{pos[0]}/{pos[1]}"
    seen = {}

    def flip(rec):
        if rec is None:
            raise ValueError(f"{name} is not registered")
        if not rec.get("adopted"):
            raise ValueError(f"{name} is not adopted (fleet started it); nothing to cut over")
        rec["observe"] = False
        if opts.get("--restart"):
            rec["restart"] = True
        elif opts.get("--no-restart"):
            rec["restart"] = False
        rec.update(_track_settings(pos[0], pos[1]))  # the project file may have changed since adoption
        seen.update(rec)
    try:
        supervisor.modify(name, flip)
    except ValueError as e:
        return _fail(str(e))
    _forget(name)
    print(f"{name}: live. fleet-tick now sends its events to the governor and fleet-say works on it.")
    if seen.get("restart"):
        print("relaunch is ON: if Claude exits there, the supervisor runs `claude --resume` in that window. "
              "Only safe once the old supervisor is off for this session.")
    else:
        print("still watch-only: never relaunched (--restart opts in).")
    return 0


def run(args) -> int:
    try:
        return _run(args)
    except supervisor.RegistryError as e:
        return _fail(str(e))


def _run(args) -> int:
    if any(a in ("-h", "--help") for a in args):
        print(USAGE)
        return 0
    try:
        opts, pos = _parse(args)
    except ValueError as e:
        print(f"fleet adopt: {e}\n{USAGE}", file=sys.stderr)
        return 1
    if opts.get("--remove") and opts.get("--live"):
        return _fail("--live does not apply to --remove (and the other way round)")
    if opts.get("--remove"):
        return _remove(pos, opts)
    if opts.get("--live"):
        return _live(pos, opts)
    missing = [f for f in VALUE_FLAGS if f not in opts]
    if len(pos) != 2 or missing:
        print(f"fleet adopt: expected <project> <track> and {', '.join(VALUE_FLAGS)}\n{USAGE}", file=sys.stderr)
        return 1
    if opts.get("--restart") and opts.get("--no-restart"):
        return _fail("--restart and --no-restart contradict each other")
    proj, track = pos
    try:
        project.check_project_name(proj)
    except project.ProjectError as e:
        return _fail(str(e))
    if track == "investigate":
        return _fail("the track name 'investigate' is reserved for the investigator session")
    if not project.NAME_RE.fullmatch(track):
        return _fail(f"track name '{track}' must match [a-z0-9][a-z0-9_-]{{0,39}}")
    sid, cwd, target = opts["--session-id"], opts["--cwd"], opts["--tmux-target"]
    if not UUID_RE.match(sid):
        return _fail(f"session id '{sid}' does not look like a UUID")
    if not os.path.isdir(cwd):
        return _fail(f"--cwd {cwd} is not a directory")
    cwd = os.path.realpath(cwd)
    parsed = tmux.parse_target(target)
    if parsed is None:
        return _fail(f"--tmux-target '{target}' must be session:window (no ':', '=', '.' or spaces inside)")
    if parsed[0] == tmux.session():
        return _fail(f"--tmux-target {target} is inside fleet's own tmux session ('{parsed[0]}'); "
                     "adopt is for windows fleet did not create")
    exact = tmux.exact_target(*parsed)
    name = f"{proj}/{track}"
    matches = tmux.window_matches(*parsed)
    if not matches:
        return _fail(f"tmux window {target} does not exist (exact name match); adopt never creates windows")
    if len(matches) > 1:
        return _fail(f"more than one window in '{parsed[0]}' is named '{parsed[1]}'; rename one first "
                     "(adopting would be ambiguous)")
    pid, panes, wid = matches[0]
    if panes != 1:
        return _fail(f"window {target} has {panes} panes; adopt needs a window with exactly one pane")
    restart = bool(opts.get("--restart"))
    rec = {"name": name, "cwd": cwd, "session_id": sid, "kind": "track", "project": proj, "track": track,
           "adopted": True, "tmux_target": exact, "window_id": wid, "restart": restart, "observe": True, "enabled": True,
           **_track_settings(proj, track)}

    def guard(old, everyone):
        if old is not None and not old.get("adopted"):
            raise ValueError(f"{name} is already registered and not adopted (fleet started it); "
                             "refusing to touch it")
        if old is not None and not opts.get("--force"):
            raise ValueError(f"{name} is already adopted; use --force to replace the record")
        for s in everyone:
            if s.get("tmux_target") == exact and s["name"] != name:
                raise ValueError(f"{target} is already adopted as {s['name']}")
    try:
        supervisor.replace(rec, guard)
    except ValueError as e:
        return _fail(str(e))
    kids, comm = tmux.proc_tree()
    if not tmux.has_claude(pid, kids, comm):
        print(f"warning: no claude process found in {target} right now", file=sys.stderr)
    if not os.path.exists(os.path.join(paths.claude_project_dir(cwd), sid + ".jsonl")):
        print(f"warning: no transcript for session {sid} under {cwd} yet; detectors need it "
              "(check --session-id and --cwd)", file=sys.stderr)
    print(f"adopted {name}: session {sid} in {cwd}, tmux window {target}")
    print("mode: observe-only. fleet will:")
    print("  - read that window's screen and the session transcript to detect events")
    print("  - show the events in `fleet-tick --dry-run` and the session in `fleet status` (observing)")
    print("  - log each detected condition once to tick.log; send NOTHING to the governor")
    print("fleet will not:")
    print("  - create, rename, kill or type into that window; adopting typed nothing")
    print("  - accept fleet-say to it (use --adopted for a one-off you type yourself)")
    print("  - stop, start or pause it (fleet stop/start/pause skip adopted sessions)")
    if restart:
        print("  - relaunch it while observing; relaunch (claude --resume in that window) turns on "
              "after `fleet adopt --live`")
    else:
        print("  - relaunch it if Claude exits: watch-only (--restart opts in)")
    print(f"cut over, once the old supervisor is OFF for this session: fleet adopt --live {proj} {track}")
    print(f"undo: fleet adopt --remove {proj} {track}  (deletes the record only)")
    if not os.path.exists(_project_file(proj)):
        print(f"note: no project file for '{proj}' yet; fleet-tick and fleet-say need it to know track '{track}'")
    return 0
