"""Stub investigator: write the report it is asked for (file or final message), say DONE.

usage: _investigate.py <prompt> <mode> <cwd> <session id>
mode: 1 (report file + DONE), nofile (DONE only), empty (empty report file),
      plan (final message with the report between the markers, no file),
      planbad (the closing marker is missing), planprose (a final message without markers)
"""
import json
import os
import re
import sys

prompt, mode, cwd, sid = sys.argv[1:5]
BODY = ("## Summary\n- The cache key ignores the tenant.\n- Fix: add it to the key.\n"
        "## Findings\nlong text\n## Evidence\nx\n## Recommendation\ny\n")
final = "DONE"
if mode.startswith("plan"):
    final = {"plan": "Here is my report.\n<<<FLEET-REPORT\n" + BODY + "FLEET-REPORT>>>\n",
             "planbad": "<<<FLEET-REPORT\n" + BODY,
             "planprose": "I looked into it: the cache key ignores the tenant."}[mode]
else:
    brief = prompt.split("brief: ", 1)[-1].strip()
    text = open(brief).read()
    report = re.search(r"Write it to `([^`]+)`", text).group(1)
    if mode != "nofile":
        os.makedirs(os.path.dirname(report), exist_ok=True)
        with open(report, "w") as f:
            if mode != "empty":
                f.write(BODY)
if sid:
    d = os.path.join(os.environ["HOME"], ".claude", "projects", re.sub(r"[^A-Za-z0-9]", "-", cwd.rstrip("/")))
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, sid + ".jsonl"), "a") as f:
        f.write(json.dumps({"type": "assistant", "message": {
            "role": "assistant", "content": [{"type": "text", "text": final}], "stop_reason": "end_turn"}}) + "\n")
print("DONE")
