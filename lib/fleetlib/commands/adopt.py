"""fleet adopt: register a session that already runs in some tmux window, without touching it."""
import os
import re
import sys

from .. import config, paths, project, supervisor, tmux

USAGE = """\
usage: fleet adopt <project> <track> --session-id <uuid> --cwd <dir> --tmux-target <session:window>
                   [--no-restart | --restart] [--force]
       fleet adopt --remove <project> <track>

Watch a session that already runs in a tmux window of any tmux session. Nothing is started,
restarted, renamed or typed by adopting. By default the session is watch-only (--no-restart):
fleet-tick detects events for it and fleet-say can type into it, but the supervisor never
relaunches it. --restart lets the supervisor run `claude --resume <id>` in that same window
when Claude has left a bare shell there (the window is never created or killed).
--force replaces an earlier adoption of the same project/track."""

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
VALUE_FLAGS = ("--session-id", "--cwd", "--tmux-target")
BOOL_FLAGS = ("--restart", "--no-restart", "--force", "--remove")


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


def _remove(pos):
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
    print(f"{name}: no longer watched; its tmux window ({rec['tmux_target'].replace('=', '')}) was not touched")
    return 0


def _project_file(proj):
    try:
        cfg = config.load_config()
    except config.ConfigError:
        cfg = None
    return os.path.join(paths.projects_dir(cfg), proj, "fleet.yaml")


def run(args) -> int:
    if any(a in ("-h", "--help") for a in args):
        print(USAGE)
        return 0
    try:
        opts, pos = _parse(args)
    except ValueError as e:
        print(f"fleet adopt: {e}\n{USAGE}", file=sys.stderr)
        return 1
    if opts.get("--remove"):
        return _remove(pos)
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
    if not project.NAME_RE.fullmatch(track):
        return _fail(f"track name '{track}' must match [a-z0-9][a-z0-9_-]{{0,39}}")
    sid, cwd, target = opts["--session-id"], opts["--cwd"], opts["--tmux-target"]
    if not UUID_RE.match(sid):
        return _fail(f"session id '{sid}' does not look like a UUID")
    if not os.path.isdir(cwd):
        return _fail(f"--cwd {cwd} is not a directory")
    cwd = os.path.abspath(cwd)
    parsed = tmux.parse_target(target)
    if parsed is None:
        return _fail(f"--tmux-target '{target}' must be session:window (no ':', '=', '.' or spaces inside)")
    exact = tmux.exact_target(*parsed)
    name = f"{proj}/{track}"
    old = supervisor.get(name)
    if old is not None and not old.get("adopted"):
        return _fail(f"{name} is already registered and not adopted (fleet started it); "
                     "refusing to touch it")
    if old is not None and not opts.get("--force"):
        return _fail(f"{name} is already adopted; use --force to replace the record")
    if tmux.window_pid(*parsed) is None:
        return _fail(f"tmux window {target} does not exist (exact name match); "
                     "adopt never creates windows")
    restart = bool(opts.get("--restart"))
    if old is not None:
        supervisor.unregister(name)  # register would keep the old session id
    supervisor.register({
        "name": name, "cwd": cwd, "session_id": sid, "kind": "track", "project": proj, "track": track,
        "adopted": True, "tmux_target": exact, "restart": restart, "enabled": True,
    })
    print(f"adopted {name}: session {sid} in {cwd}, tmux window {target}")
    print("fleet will:")
    print("  - read that window's screen and the session transcript to detect events (fleet-tick)")
    print("  - type into it only when asked (fleet-say), and only when it is idle with an empty input box")
    print("  - list it in fleet status")
    print("fleet will not:")
    print("  - create, rename, kill or type into that window on its own; adopting typed nothing")
    print("  - stop, start or pause it (fleet stop/start/pause skip adopted sessions)")
    if restart:
        print("  - (--restart) relaunch is ON: if Claude exits there, the supervisor runs "
              "`claude --resume` in that same window")
    else:
        print("  - relaunch it if Claude exits: watch-only (--restart opts in)")
    print(f"undo: fleet adopt --remove {proj} {track}  (deletes the record only)")
    if not os.path.exists(_project_file(proj)):
        print(f"note: no project file for '{proj}' yet; fleet-tick and fleet-say need it to know track '{track}'")
    return 0
