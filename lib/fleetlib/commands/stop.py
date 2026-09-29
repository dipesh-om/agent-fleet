"""fleet stop [--project P] <track|project/track|governor>"""
import sys

from .. import config, supervisor, tracksel

USAGE = "usage: fleet stop [--project <project>] <track | project/track | governor>"


def _target(verb, args, usage):
    """Registry name for the argument, or None after printing an error."""
    if any(a in ("-h", "--help") for a in args):
        print(usage)
        raise SystemExit(0)
    try:
        proj, pos = tracksel.parse_project_flag(args, usage)
        if len(pos) != 1:
            raise ValueError("expected exactly one track")
    except ValueError as e:
        print(f"fleet {verb}: {e}\n{usage}", file=sys.stderr)
        return None
    try:
        sel = tracksel.resolve(pos[0], config.load_config(), proj, allow_governor=True)
    except (config.ConfigError, tracksel.SelectError) as e:
        print(f"fleet {verb}: {e}", file=sys.stderr)
        return None
    name = "governor" if sel is None else f"{sel[0].name}/{sel[1].name}"
    if supervisor.get(name) is None:
        print(f"fleet {verb}: {name} has not been launched yet; run: fleet launch", file=sys.stderr)
        return None
    rec = supervisor.get(name)
    if rec.get("adopted"):
        proj, track = rec.get("project"), rec.get("track")
        print(f"fleet {verb}: {name} is adopted (watch-only): fleet never stops, starts or restarts it. "
              f"To stop watching it: fleet adopt --remove {proj} {track}", file=sys.stderr)
        return None
    return name


def run(args) -> int:
    name = _target("stop", args, USAGE)
    if name is None:
        return 1
    supervisor.set_enabled(name, False)
    supervisor.stop(name)
    print(f"{name}: stopped")
    return 0
