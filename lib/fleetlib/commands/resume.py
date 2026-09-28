"""fleet resume: start the track sessions that a pause stopped."""
from .. import pushing


def run(args) -> int:
    if args:
        print("usage: fleet resume")
        return 0 if any(a in ("-h", "--help") for a in args) else 1
    for line in pushing.resume_all():
        print(line)
    return 0
