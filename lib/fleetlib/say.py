"""fleet-say: type a message into a running session.

Rules:
- The message is sent as ONE line. The Claude TUI submits on Enter, so a real
  newline would send the message in pieces; newlines in the message (and
  between a quoted draft and the message) become " / ", tabs and other control
  characters become spaces. The text goes through `tmux send-keys -l` as a
  single argument, never through a shell, so quotes, `$HOME` and backticks
  arrive as typed.
- A message that would start with `/` (TUI command), `!` (bash mode) or `#`
  (memory note) is prefixed with "Message from the governor: " so it is never
  interpreted by the TUI.
- An unsent draft in the input box is never lost: it is cleared with C-u
  (up to 5 tries) and quoted at the start of the message as
  `(Your unsent draft was: "<draft>")`. If it will not clear, nothing is sent
  and the draft is typed back. A box whose text does not change after a C-u
  holds a placeholder (an empty box), not a draft. Limit: only the last
  prompt line is read (`tmux.input_box`), so of a multi-line draft only that
  line is quoted.
- Nudges are capped at 2 per session per rolling hour (state `say.json`,
  guarded by a lock so concurrent calls cannot both take the last slot).
  `--no-cap` (answers to questions) neither checks nor records. A send whose
  tmux call fails is not recorded.
"""
import contextlib
import fcntl
import json
import os
import re
import sys
import tempfile
import time

from . import config, paths, tmux, tracksel

CAP = 2
WINDOW = 3600
CLEAR_TRIES = 5
CHANGE_WAIT = 0.5
PREFIX = "Message from the governor: "
USAGE = "usage: fleet-say [--project <project>] <track | project/track | governor> \"<message>\" [--no-cap]"


def _path():
    return os.path.join(paths.state_dir(), "say.json")


@contextlib.contextmanager
def _locked():
    with open(os.path.join(paths.state_dir(), "say.lock"), "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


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
    fd, tmp = tempfile.mkstemp(dir=paths.state_dir(), prefix="say.", suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(d, f, indent=2)
    os.replace(tmp, _path())


def one_line(text):
    text = re.sub(r"\s*(?:\r\n|\r|\n)\s*", " / ", text.strip("\r\n"))
    return re.sub(r"[\x00-\x1f\x7f]", " ", text)


def _box_now(name):
    return tmux.input_box(tmux.capture(name))


def _wait_change(name, before, timeout=CHANGE_WAIT):
    """Poll the input box until it differs from `before` (or timeout); returns it."""
    end = time.time() + timeout
    while True:
        box = _box_now(name)
        if box != before or time.time() >= end:
            return box
        time.sleep(0.05)


def _restore(name, draft):
    """Type the draft back as far as the box lacks it."""
    box = _box_now(name)
    if box == "":
        tmux.send_literal(name, draft)
    elif box != draft and draft.startswith(box):
        tmux.send_literal(name, draft[len(box):])


def _clear(name, box):
    """Clear the input box. Returns (cleared, was_placeholder)."""
    prev = box
    for n in range(CLEAR_TRIES):
        if tmux.send_keys(name, "C-u").returncode != 0:
            return False, False
        cur = _wait_change(name, prev)
        if cur == "":
            return True, False
        if cur == prev:  # C-u changed nothing: an empty box showing a placeholder
            return True, n == 0
        prev = cur
    return False, False


def say_ex(name, msg, now, cap=True):
    """Type `msg` into session `name`. Returns (ok, code, note).

    code: "sent", "down", "cap", "draft" (could not clear) or "failed" (tmux error).
    """
    with _locked():
        return _say(name, msg, now, cap)


def _say(name, msg, now, cap):
    if not tmux.windows().get(name):
        return False, "down", f"{name} is not running"
    if cap and len(_recent(_load(), name, now)) >= CAP:
        return False, "cap", (f"cap reached: {CAP} nudges to {name} in the last hour "
                              "— tell the human instead")
    failed = (False, "failed", f"send to {name} failed")
    text = msg
    draft = _box_now(name)
    if draft:
        cleared, placeholder = _clear(name, draft)
        if not cleared:
            _restore(name, draft)
            return False, "draft", f"could not clear the unsent draft in {name}; nothing sent"
        if not placeholder:
            text = f'(Your unsent draft was: "{draft}")\n{msg}'
    text = one_line(text)
    if text.startswith(("/", "!", "#")):
        text = PREFIX + text
    if tmux.send_literal(name, text).returncode != 0 or tmux.send_keys(name, "Enter").returncode != 0:
        return failed
    if cap:
        _record(name, now)
    return True, "sent", ""


def say(name, msg, now, cap=True):
    """(ok, note): note explains a refusal."""
    ok, _, note = say_ex(name, msg, now, cap)
    return ok, note


def resolve_name(arg, project=None):
    """Window name for `<track>`, `<project/track>` or `governor`. Raises tracksel.SelectError."""
    try:
        sel = tracksel.resolve(arg, config.load_config(), project, allow_governor=True)
    except config.ConfigError as e:
        raise tracksel.SelectError(str(e))
    return "governor" if sel is None else f"{sel[0].name}/{sel[1].name}"


def main(argv):
    seen = set()
    try:
        proj, pos = tracksel.parse_project_flag(argv, USAGE, flags=("-h", "--help", "--no-cap"),
                                                seen=seen, literal_at=1)
        if seen & {"-h", "--help"}:
            print(USAGE)
            return 0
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
    ok, code, note = say_ex(name, pos[1], time.time(), "--no-cap" not in seen)
    if ok:
        print(f"sent to {name}")
        return 0
    print(f"fleet-say: {note}", file=sys.stderr)
    return 3 if code == "cap" else 1
