"""`fleet` entry point: a fixed command table, each command in fleetlib.commands.<name>."""
import importlib
import sys

COMMANDS = {
    "setup": "check and prepare this machine (--check to only report)",
    "plan": "turn a goal into a project: tracks, briefs, fleet.yaml",
    "launch": "create worktrees and start the track sessions",
    "status": "show tracks, sessions and usage",
    "govern": "talk to the governor or pause its events",
    "stop": "stop a session or track",
    "start": "start a stopped session or track",
    "pause": "stop all track sessions (the governor keeps running)",
    "resume": "start the tracks again after a pause",
    "push": "push a track's branch",
    "adopt": "watch an existing session in another tmux window (nothing is started or renamed)",
    "investigate": "start a one-off read-only investigator session that writes a report",
    "set-model": "set the model of a track's controller, reviewer or subagents (alias only)",
}

USAGE = "usage: fleet <command> [args]\n\ncommands:\n" + "".join(
    f"  {n:<10} {d}\n" for n, d in COMMANDS.items())


def main(argv) -> int:
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE, end="")
        return 0
    name, rest = argv[0], list(argv[1:])
    if name not in COMMANDS:
        print(f"fleet: unknown command '{name}'\n", file=sys.stderr)
        print(USAGE, end="", file=sys.stderr)
        return 1
    mod = "fleetlib.commands." + name.replace("-", "_")
    try:
        m = importlib.import_module(mod)
    except ModuleNotFoundError as e:
        if e.name != mod:
            raise
        print(f"fleet {name}: not available yet")
        return 2
    return int(m.run(rest) or 0)
