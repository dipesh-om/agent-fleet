"""fleet investigate <project> "<question>" | --status | --stop: a one-off read-only investigator."""
import sys

from .. import config, investigator, project

USAGE = ('usage: fleet investigate <project> "<question>"\n'
         "       fleet investigate --status | --stop")


def _stop() -> int:
    rec = investigator.running()
    if rec is None:
        print("no investigation running; nothing to stop")
        return 0
    if not investigator.stop(rec):
        print(f"{rec['name']}: stopped, but its worktree could not be removed; the next fleet-tick retries",
              file=sys.stderr)
        return 1
    print(f"{rec['name']}: stopped (no report is written)")
    return 0


def _status() -> int:
    lines = investigator.status_lines()
    print("\n".join(lines) if lines else "no investigation running")
    return 0


def run(args) -> int:
    if any(a in ("-h", "--help") for a in args):
        print(USAGE)
        return 0
    if args in (["--status"], ["--stop"]):
        return _status() if args[0] == "--status" else _stop()
    if len(args) < 2 or args[0].startswith("-"):
        print(f"fleet investigate: expected a project and a question\n{USAGE}", file=sys.stderr)
        return 1
    try:
        cfg = config.load_config()
        p = project.load_project(args[0], cfg)
        rec = investigator.start(cfg, p, " ".join(args[1:]))
    except (config.ConfigError, project.ProjectError, investigator.InvestigateError) as e:
        print(f"fleet investigate: {e}", file=sys.stderr)
        return 1
    print(f"{rec['name']}: investigating ({rec['model']}, read-only)")
    print(f"report: {rec['report']}")
    return 0
