"""Stub investigator: read the brief named by the prompt, write the report it asks for, say DONE.

usage: _investigate.py <prompt> <mode> <cwd> <session id>
mode: 1 (report + DONE), nofile (DONE only), empty (empty report file)
"""
import json
import os
import re
import sys

prompt, mode, cwd, sid = sys.argv[1:5]
brief = prompt.split("brief: ", 1)[-1].strip()
text = open(brief).read()
report = re.search(r"Write the report to `([^`]+)`", text).group(1)
if mode != "nofile":
    os.makedirs(os.path.dirname(report), exist_ok=True)
    with open(report, "w") as f:
        if mode != "empty":
            f.write("## Summary\n- The cache key ignores the tenant.\n- Fix: add it to the key.\n"
                    "## Findings\nlong text\n## Evidence\nx\n## Recommendation\ny\n")
if sid:
    d = os.path.join(os.environ["HOME"], ".claude", "projects", re.sub(r"[^A-Za-z0-9]", "-", cwd.rstrip("/")))
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, sid + ".jsonl"), "a") as f:
        f.write(json.dumps({"type": "assistant", "message": {
            "role": "assistant", "content": [{"type": "text", "text": "DONE"}], "stop_reason": "end_turn"}}) + "\n")
print("DONE")
