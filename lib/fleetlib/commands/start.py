"""fleet start [--project P] <track|project/track|governor>"""
from .. import supervisor
from .stop import _target

USAGE = "usage: fleet start [--project <project>] <track | project/track | governor>"


def run(args) -> int:
    name = _target("start", args, USAGE)
    if name is None:
        return 1
    supervisor.set_enabled(name, True)
    supervisor.sync()
    print(f"{name}: started")
    return 0
