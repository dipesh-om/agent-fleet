"""fleet-pool command line. Task 9 extends main() with the other subcommands."""
import argparse
import sys

from . import importer, queue


def main(argv):
    ap = argparse.ArgumentParser(prog="fleet-pool")
    sub = ap.add_subparsers(dest="cmd", required=True)
    q = sub.add_parser("queue").add_subparsers(dest="qcmd", required=True)
    imp = q.add_parser("import")
    imp.add_argument("plan")
    imp.add_argument("--prefix", required=True)
    imp.add_argument("--repo", required=True)
    args = ap.parse_args(argv)
    if args.cmd == "queue" and args.qcmd == "import":
        res = importer.import_plan(queue.open_db(), args.plan, args.prefix, args.repo)
        print(res)
        print("no explicit deps: " + " ".join(res["no_deps"]))
        return 0
    return 2
