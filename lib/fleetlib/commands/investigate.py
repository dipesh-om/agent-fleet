"""fleet investigate <project> "<question>" | --status | --stop: a one-off read-only investigator."""
import sys

from .. import config, investigator, project

USAGE = ('usage: fleet investigate [--run-tests] <project> "<question>"\n'
         "       fleet investigate --status | --stop\n"
         "default: read-only, enforced by plan mode, not a sandbox; --run-tests: may run tests in a throwaway clone "
         "(not enforced)")


def _stop() -> int:
    rec = investigator.running()
    if rec is None:
        print("no investigation running; nothing to stop")
        return 0
    if not investigator.stop(rec):
        print(f"{rec['name']}: stopped, but its worktree could not be removed; the next fleet-tick retries",
              file=sys.stderr)
        return 1
    print(f"{rec['name']}: stopped")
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
    run_tests = False
    while args and args[0] == "--run-tests":
        run_tests, args = True, args[1:]
    if len(args) < 2 or args[0].startswith("-"):
        print(f"fleet investigate: expected a project and a question\n{USAGE}", file=sys.stderr)
        return 1
    if "--run-tests" in args[1:]:
        print(f"fleet investigate: put --run-tests before the project\n{USAGE}", file=sys.stderr)
        return 1
    try:
        cfg = config.load_config()
        p = project.load_project(args[0], cfg)
        rec = investigator.start(cfg, p, " ".join(args[1:]), run_tests=run_tests)
    except (config.ConfigError, project.ProjectError, investigator.InvestigateError) as e:
        print(f"fleet investigate: {e}", file=sys.stderr)
        return 1
    print(f"{rec['name']}: {investigator.startup_text(rec)}")
    print(f"report: {rec['report']}")
    return 0
