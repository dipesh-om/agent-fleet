"""fleet govern [--pause | --resume]: start the governor, or stop or restart its events."""
import sys

from .. import config, events, governor

USAGE = "usage: fleet govern [--pause | --resume]"


def run(args) -> int:
    if any(a in ("-h", "--help") for a in args):
        print(USAGE)
        return 0
    if args not in ([], ["--pause"], ["--resume"]):
        print(f"fleet govern: unexpected arguments\n{USAGE}", file=sys.stderr)
        return 1
    if args == ["--pause"]:
        events.set_paused(True)
        print("events to the governor paused (steps 1-2 keep running)")
        return 0
    if args == ["--resume"]:
        events.set_paused(False)
        print("events to the governor resumed (steps 1-2 keep running)")
        return 0
    try:
        cfg = config.load_config()
    except config.ConfigError as e:
        print(f"fleet govern: {e}", file=sys.stderr)
        return 1
    print(governor.ensure_governor(cfg))
    if events.is_paused():
        print("events: paused (resume: fleet govern --resume)")
    return 0
