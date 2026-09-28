"""fleet pause: stop every track session and push its work (the governor keeps running)."""
from .. import pushing


def run(args) -> int:
    if args:
        print("usage: fleet pause")
        return 0 if any(a in ("-h", "--help") for a in args) else 1
    for line in pushing.pause_all("manual"):
        print(line)
    return 0
