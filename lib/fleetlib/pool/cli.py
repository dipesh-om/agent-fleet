"""fleet-pool command line. Task 9 extends main() with the other subcommands."""
import argparse
import json
import os
import sys
import time

from .. import paths
from . import config, hooks, importer, lanes, queue


def _hook(kind):
    """Run a hook: print only the JSON dict; on any error log to hooks.log and print nothing. Always 0."""
    try:
        payload = json.loads(sys.stdin.read())
        if not isinstance(payload, dict):
            raise ValueError("hook payload is not an object")
        out = hooks.stop_hook(payload, int(time.time())) if kind == "stop" else hooks.session_start_hook(payload)
        if out is not None:
            sys.stdout.write(json.dumps(out) + "\n")
    except BaseException as e:  # a hook bug must never trap a lane
        hooks.log_error("hook " + str(kind), e)
    return 0


def main(argv):
    ap = argparse.ArgumentParser(prog="fleet-pool")
    sub = ap.add_subparsers(dest="cmd", required=True)
    q = sub.add_parser("queue").add_subparsers(dest="qcmd", required=True)
    imp = q.add_parser("import")
    imp.add_argument("plan")
    imp.add_argument("--prefix", required=True)
    imp.add_argument("--repo", required=True)
    lane = sub.add_parser("lane").add_subparsers(dest="lcmd", required=True).add_parser("add")
    lane.add_argument("lane", nargs="?")
    lane.add_argument("--coordinator", action="store_true")
    hk = sub.add_parser("hook").add_subparsers(dest="hcmd", required=True)
    hk.add_parser("stop")
    hk.add_parser("session-start")
    args = ap.parse_args(argv)
    if args.cmd == "hook":
        return _hook(args.hcmd)
    if args.cmd == "queue" and args.qcmd == "import":
        res = importer.import_plan(queue.open_db(), args.plan, args.prefix, args.repo)
        print(res)
        print("no explicit deps: " + " ".join(res["no_deps"]))
        return 0
    if args.cmd == "lane" and args.lcmd == "add":
        if bool(args.lane) == args.coordinator:
            print("fleet-pool lane add: give a lane name or --coordinator, not both", file=sys.stderr)
            return 2
        try:
            rec = lanes.register(config.load(), "coordinator" if args.coordinator else args.lane)
        except lanes.LaneError as e:
            print(f"fleet-pool lane add: {e}", file=sys.stderr)
            return 1
        print(f"registered {rec['name']}: session {rec['session_id']} in {rec['tmux_target']} (live, never restarted)")
        return 0
    return 2
