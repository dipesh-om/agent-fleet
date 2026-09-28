"""fleet govern [--pause | --resume]: start the governor, or stop or restart its events."""
import sys

from .. import config, events, governor, tick

USAGE = "usage: fleet govern [--pause | --resume]"


def _set_paused(on):
    with tick.state_lock():
        st = events.load_state()
        st["paused_events"] = on
        events.save_state(st)


def run(args) -> int:
    if any(a in ("-h", "--help") for a in args):
        print(USAGE)
        return 0
    if args not in ([], ["--pause"], ["--resume"]):
        print(f"fleet govern: unexpected arguments\n{USAGE}", file=sys.stderr)
        return 1
    if args == ["--pause"]:
        _set_paused(True)
        print("events to the governor paused (restarts and the usage guard keep running); "
              "resume: fleet govern --resume")
        return 0
    if args == ["--resume"]:
        _set_paused(False)
        print("events to the governor resumed")
        return 0
    try:
        cfg = config.load_config()
    except config.ConfigError as e:
        print(f"fleet govern: {e}", file=sys.stderr)
        return 1
    print(governor.ensure_governor(cfg))
    return 0
