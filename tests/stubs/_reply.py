"""Helper for the bash stubs: log argv and print the first matching canned reply.

usage: _reply.py <name> [args...]   (exit code = canned code)
"""
import json
import os
import sys

name, argv = sys.argv[1], sys.argv[2:]
if not os.path.isdir(os.environ["HOME"]):
    sys.exit(0)
d = os.path.join(os.environ["HOME"], ".stub")
os.makedirs(d, exist_ok=True)
with open(os.path.join(d, name + ".log"), "a") as f:
    f.write(json.dumps(argv) + "\n")
joined = " ".join(argv)
try:
    lines = open(os.path.join(d, name + ".replies")).read().splitlines()
except OSError:
    lines = []
for line in lines:
    try:
        r = json.loads(line)
    except ValueError:
        continue
    if r.get("when") is None or r["when"] in joined:
        sys.stdout.write(r.get("stdout", ""))
        sys.stdout.flush()
        sys.exit(int(r.get("code", 0)))
