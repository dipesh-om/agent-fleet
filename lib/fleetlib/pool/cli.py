"""fleet-pool command line. Task 9 extends main() with the other subcommands."""
import argparse
import sys

from . import config, importer, lanes, queue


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
    args = ap.parse_args(argv)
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
