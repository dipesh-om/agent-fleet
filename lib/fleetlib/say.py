"""fleet-say: type a message into a running session.

Rules:
- The message is sent as ONE line. The Claude TUI submits on Enter, so a real
  newline would send the message in pieces; newlines in the message (and
  between a quoted draft and the message) become " / ". The text goes through
  `tmux send-keys -l` as a single argument, never through a shell, so quotes,
  `$HOME` and backticks arrive as typed.
- An unsent draft in the input box is never lost: it is cleared with C-u
  (up to 5 tries; if it will not clear, nothing is sent) and quoted at the
  start of the message as `(Your unsent draft was: "<draft>")`.
- Nudges are capped at 2 per session per rolling hour (state `say.json`).
  `--no-cap` (answers to questions) neither checks nor records.
"""
import json
import os
import re
import sys
import time

from . import config, paths, tmux, tracksel

CAP = 2
WINDOW = 3600
CLEAR_TRIES = 5
CAP_PREFIX = "cap reached"
USAGE = "usage: fleet-say [--project <project>] <track | project/track | governor> \"<message>\" [--no-cap]"


def _path():
    return os.path.join(paths.state_dir(), "say.json")


def _load():
    try:
        with open(_path()) as f:
            d = json.load(f)
        if isinstance(d, dict):
            return d
    except (OSError, ValueError):
        pass
    return {}


def _recent(d, name, now):
    return [t for t in d.get(name, []) if isinstance(t, (int, float)) and now - WINDOW < t <= now + 60]


def _record(name, now):
    d = _load()
    d[name] = _recent(d, name, now) + [now]
    p = _path()
    with open(p + ".tmp", "w") as f:
        json.dump(d, f, indent=2)
    os.replace(p + ".tmp", p)


def one_line(text):
    return re.sub(r"\s*(?:\r\n|\r|\n)\s*", " / ", text.strip("\r\n"))


def _box_now(name):
    return tmux.input_box(tmux.capture(name))


def _wait_box(name, empty, timeout=1.0):
    """Poll the pane until the input box is empty (or not), up to timeout."""
    end = time.time() + timeout
    while True:
        box = _box_now(name)
        if (box == "") == empty or time.time() >= end:
            return box
        time.sleep(0.05)


def say(name, msg, now, cap=True):
    """Type `msg` into session `name`. Returns (ok, note); note explains a refusal."""
    if not tmux.windows().get(name):
        return False, f"{name} is not running"
    if cap and len(_recent(_load(), name, now)) >= CAP:
        return False, f"{CAP_PREFIX}: {CAP} nudges to {name} in the last hour — tell the human instead"
    text = msg
    draft = _box_now(name)
    if draft:
        for _ in range(CLEAR_TRIES):
            tmux.send_keys(name, "C-u")
            if _wait_box(name, True) == "":
                break
        if _box_now(name):
            return False, f"could not clear the unsent draft in {name}; nothing sent"
        text = f'(Your unsent draft was: "{draft}")\n{msg}'
    tmux.send_literal(name, one_line(text))
    tmux.send_keys(name, "Enter")
    if cap:
        _record(name, now)
    return True, ""


def resolve_name(arg, project=None):
    """Window name for `<track>`, `<project/track>` or `governor`. Raises tracksel.SelectError."""
    try:
        sel = tracksel.resolve(arg, config.load_config(), project, allow_governor=True)
    except config.ConfigError as e:
        raise tracksel.SelectError(str(e))
    return "governor" if sel is None else f"{sel[0].name}/{sel[1].name}"


def main(argv):
    if any(a in ("-h", "--help") for a in argv):
        print(USAGE)
        return 0
    cap, proj, pos, i = True, None, [], 0
    try:
        while i < len(argv):
            a = argv[i]
            if a == "--no-cap":
                cap = False
            elif a == "--project":
                if i + 1 >= len(argv):
                    raise ValueError("--project needs a name")
                i += 1
                proj = argv[i]
            elif a.startswith("--project="):
                proj = a.split("=", 1)[1]
            elif a.startswith("-") and len(pos) != 1:  # the message itself may start with a dash
                raise ValueError(f"unknown option {a}")
            else:
                pos.append(a)
            i += 1
        if len(pos) != 2:
            raise ValueError("expected a target and a message")
    except ValueError as e:
        print(f"fleet-say: {e}\n{USAGE}", file=sys.stderr)
        return 1
    try:
        name = resolve_name(pos[0], proj)
    except tracksel.SelectError as e:
        print(f"fleet-say: {e}", file=sys.stderr)
        return 1
    ok, note = say(name, pos[1], time.time(), cap)
    if ok:
        print(f"sent to {name}")
        return 0
    print(f"fleet-say: {note}", file=sys.stderr)
    return 3 if note.startswith(CAP_PREFIX) else 1
