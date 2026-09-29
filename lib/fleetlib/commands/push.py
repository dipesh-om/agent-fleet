"""fleet push [--project P] [track]: push every track's work now; sessions keep running."""
import sys

from .. import config, pushing, tracksel

USAGE = "usage: fleet push [--project <project>] [track]"


def run(args) -> int:
    if any(a in ("-h", "--help") for a in args):
        print(USAGE)
        return 0
    try:
        proj, pos = tracksel.parse_project_flag(args, USAGE)
        if len(pos) > 1:
            raise ValueError("at most one track")
    except ValueError as e:
        print(f"fleet push: {e}\n{USAGE}", file=sys.stderr)
        return 1
    try:
        if pos:
            p, t = tracksel.resolve(pos[0], config.load_config(), proj)
            lines = pushing.push_track(p, t)
        else:
            lines = pushing.push_all(proj)
    except (config.ConfigError, tracksel.SelectError) as e:
        print(f"fleet push: {e}", file=sys.stderr)
        return 1
    if not lines:
        print("nothing to push (no launched tracks)")
    for line in lines:
        print(line)
    bad = ("rejected (not fast-forward)", "push failed", "wip snapshot failed")
    return 1 if any(b in l for l in lines for b in bad) else 0
