"""fleet-say: type a message into a running session.

Safe by default: when the state of the input box is not provable, nothing is
sent and any draft is left (or put back) exactly as it was.

Refused before anything is touched (exit 1, `<target> is busy / showing a
dialog — not sending`): the pane shows "esc to interrupt", has no `❯` prompt
line, or the prompt line looks like a selection option (`❯ 1. Yes`, or numbered
option lines around it). Also refused before touching: an empty message; a
message that, flattened and with the draft prefix, exceeds 4000 characters
(`send-keys -l` fails on very long text); a multi-line unsent draft (lines
under the prompt line, above the box border; C-u clears only one line and a
multi-line draft cannot be typed back faithfully, since Enter submits).

The box: an unsent draft is real text after `❯` that is not a placeholder. A
placeholder is text matching PLACEHOLDERS (`Try "..."`) or rendered dim/grey
(`capture-pane -e`: SGR faint, bright black, grey 256-colour or grey truecolor).
A placeholder needs no clearing and is not quoted. A real draft is cleared with
C-u (up to 5 tries, each waiting up to CHANGE_WAIT seconds for the redraw);
success only when the box is then empty or a placeholder. "Unchanged" is never
taken as "cleared". Otherwise the draft is typed back (a partial remainder is
cleared first) and nothing is sent. The draft is also restored when the send or
Enter fails (waiting for the typed text to show before removing it). A restore
that cannot finish within RESTORE_BUDGET seconds gives up and says `draft
restore incomplete`, so the lock is never held for long. Limits: a pane that
redraws later than CHANGE_WAIT can make the restore misjudge; a draft that
literally reads `Try "..."` is taken as a placeholder; leading spaces of a
draft are kept, trailing blanks cannot be read from a screen and are lost;
grey means mid-grey only (near-black and light greys count as real text).

The message goes out as ONE line (the TUI submits on Enter): newlines become
" / ", tabs and other control characters become spaces, and a quoted draft is
prefixed as `(Your unsent draft was: "<draft>")`. The text goes through
`tmux send-keys -l` as one argument, never through a shell. Text starting (after
leading whitespace) with `/`, `!`, `#`, `?` or `@` gets "Message from the
governor: " in front so the TUI never sees a command, bash mode, memory note,
help or file mention.

Nudges are capped at 2 per session per rolling hour (`say.json`, guarded by a
lock so concurrent calls cannot both take the last slot). `--no-cap` neither
checks nor records. Only a successful send is recorded.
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
RESTORE_TRIES = 60
RESTORE_BUDGET = 10.0  # seconds; bounds how long a restore can hold the lock
CHANGE_WAIT = 2.0
MAX_TEXT = 4000
PREFIX = "Message from the governor: "
SPECIAL = ("/", "!", "#", "?", "@")
PLACEHOLDERS = (re.compile(r'^Try ".*"$'),)
USAGE = "usage: fleet-say [--project <project>] <track | project/track | governor> \"<message>\" [--no-cap]"

_ANSI = re.compile(r"\x1b\[[0-9;:?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")
_TOKEN = re.compile(r"\x1b\[([0-9;:]*)([@-~])|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b.|(.)", re.S)
_BORDER = re.compile(r"^[─━═╭╮╰╯│┌┐└┘\-_=\s]+$")
_OPTION = re.compile(r"^(?:❯\s*)?\d+[.)]\s")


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
    text = re.sub(r"\s*(?:\r\n|\r|\n|\u2028|\u2029|\x85)\s*", " / ", text.strip("\r\n\u2028\u2029\x85"))
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", text)


# ---- reading the pane ----

def _grey(params, i):
    """(is_grey, next index) for an extended colour at params[i] == 38."""
    kind = params[i + 1] if i + 1 < len(params) else None
    if kind == 5 and i + 2 < len(params):
        n = params[i + 2]
        return (n == 8 or 238 <= n <= 250), i + 2
    if kind == 2 and i + 4 < len(params):
        r, g, b = params[i + 2:i + 5]
        # mid greys only: near-black (a normal dark foreground) and light greys are real text
        return (max(r, g, b) - min(r, g, b) <= 10 and 64 <= min(r, g, b) and max(r, g, b) < 200), i + 4
    return False, i


def _dim_text(raw_line):
    """True when everything typed after the `❯` is faint or grey (a placeholder look)."""
    faint = grey = seen = False
    chars = []
    for m in _TOKEN.finditer(raw_line):
        if m.group(2) == "m":
            try:
                p = [int(x) for x in re.split(r"[;:]", m.group(1)) if x != ""] or [0]
            except ValueError:
                continue
            i = 0
            while i < len(p):
                c = p[i]
                if c == 0:
                    faint = grey = False
                elif c == 2:
                    faint = True
                elif c == 22:
                    faint = False
                elif c == 90:
                    grey = True
                elif c == 39 or 30 <= c <= 37 or 91 <= c <= 97:
                    grey = False
                elif c == 38:
                    grey, i = _grey(p, i)
                elif c == 48:
                    _, i = _grey(p, i)
                i += 1
        elif m.group(3) is not None:
            ch = m.group(3)
            if not seen:
                seen = ch == "❯"
            elif not ch.isspace():
                chars.append(faint or grey)
    return bool(chars) and all(chars)


def _is_menu(lines, idx):
    """Does the prompt line at lines[idx] look like a selection option?"""
    after = lines[idx].strip()[1:].strip()
    if re.match(r"^\d+[.)]\s", after):
        return True
    near = [lines[j].strip() for j in (idx - 1, idx + 1) if 0 <= j < len(lines)]
    return any(_OPTION.match(n) for n in near)


class Pane:
    """What the input area looks like right now."""

    def __init__(self, name):
        raw = tmux.capture(name, escapes=True)
        self.plain = _ANSI.sub("", raw)
        self.lines = self.plain.splitlines()
        raws = raw.splitlines()
        idx = [i for i, l in enumerate(self.lines) if l.strip().startswith("❯")]
        self.idx = idx[-1] if idx else None
        self.box = tmux.input_box(self.plain) if self.idx is not None else ""
        # the text exactly as drawn after the prompt (leading spaces kept; trailing
        # blanks cannot be told from empty cells on a screen)
        self.text = ""
        if self.idx is not None:
            after = self.lines[self.idx].lstrip()[1:]
            self.text = (after[1:] if after[:1].isspace() else after).rstrip()
        self.dim = self.idx is not None and self.idx < len(raws) and _dim_text(raws[self.idx])
        self.cont = []
        if self.idx is not None:
            for l in self.lines[self.idx + 1:]:
                s = l.strip()
                if s and _BORDER.match(s):
                    break
                if s:
                    self.cont.append(s)

    @property
    def placeholder(self):
        return bool(self.box) and (self.dim or any(p.match(self.box) for p in PLACEHOLDERS))

    @property
    def empty(self):
        return self.box == "" or self.placeholder

    @property
    def unsafe(self):
        return (self.idx is None or tmux.is_busy(self.plain.rstrip()) or _is_menu(self.lines, self.idx))


def _wait_change(name, before):
    """Poll the pane until the input box differs from `before` (or CHANGE_WAIT); returns the Pane."""
    end = time.time() + CHANGE_WAIT
    while True:
        p = Pane(name)
        if p.box != before or time.time() >= end:
            return p
        time.sleep(0.05)


def _clear(name, box, tries, budget=None):
    """C-u until the box is empty or a placeholder; returns that Pane, or None.

    Never assumes "cleared" from an unchanged box. `budget` (seconds) bounds the whole loop.
    """
    prev = box
    deadline = time.time() + budget if budget else None
    for _ in range(tries):
        if deadline and time.time() > deadline:
            return None
        if tmux.send_keys(name, "C-u").returncode != 0:
            return None
        p = _wait_change(name, prev)
        if p.idx is not None and p.empty and not p.cont:
            return p
        prev = p.box
    return None


def _restore(name, draft):
    """Put the draft back exactly (clearing any partial remainder first). True when done."""
    p = Pane(name)
    if p.idx is None:
        return False
    if p.text == draft and not p.placeholder:
        return True
    if not p.empty and not _clear(name, p.box, RESTORE_TRIES, RESTORE_BUDGET):
        return False
    return tmux.send_literal(name, draft).returncode == 0


# ---- sending ----

def say_ex(name, msg, now, cap=True):
    """Type `msg` into session `name`. Returns (ok, code, note).

    code: "sent", "empty", "down", "cap", "busy", "draft" (multi-line, or could
    not clear), "toolong" or "failed" (tmux error).
    """
    with _locked():
        return _say(name, msg, now, cap)


def _say(name, msg, now, cap):
    if not one_line(msg.strip()).strip():  # judged after flattening: "\x07" is empty too
        return False, "empty", "empty message"
    if not tmux.windows().get(name):
        return False, "down", f"{name} is not running"
    if cap and len(_recent(_load(), name, now)) >= CAP:
        return False, "cap", (f"cap reached: {CAP} nudges to {name} in the last hour "
                              "— tell the human instead")
    pane = Pane(name)
    if pane.unsafe:
        return False, "busy", f"{name} is busy / showing a dialog — not sending"
    if pane.cont:
        return False, "draft", f"{name} has a multi-line unsent draft; not touching it, nothing sent"
    draft = "" if pane.empty else pane.text
    text = msg if not draft else f'(Your unsent draft was: "{draft}")\n{msg}'
    text = one_line(text).strip()
    if text.startswith(SPECIAL):
        text = PREFIX + text
    if len(text) > MAX_TEXT:
        return False, "toolong", f"message too long ({len(text)} characters, the limit is {MAX_TEXT}); nothing sent"
    before = pane
    if draft:
        before = _clear(name, draft, CLEAR_TRIES)
        if before is None:
            restored = _restore(name, draft)
            return False, "draft", (f"could not clear the unsent draft in {name}; "
                                    + ("draft restored" if restored else f'draft restore incomplete (it was: "{draft}")')
                                    + ", nothing sent")
    lit = tmux.send_literal(name, text)
    if lit.returncode != 0 or tmux.send_keys(name, "Enter").returncode != 0:
        undone = _undo(name, draft, before.box, lit.returncode == 0)
        return False, "failed", f"send to {name} failed" + ("" if undone else "; draft restore incomplete")
    if cap:
        _record(name, now)
    return True, "sent", ""


def _undo(name, draft, before, typed):
    """After a failed send: remove what was typed and put the draft back. True when clean.

    `before` is the box text before typing; when text was typed, wait (up to
    CHANGE_WAIT) for the redraw to show it so it is not mistaken for the old box.
    """
    p = _wait_change(name, before) if typed else Pane(name)
    ok = True
    if p.idx is not None and not p.empty and p.text != draft:
        ok = _clear(name, p.box, RESTORE_TRIES, RESTORE_BUDGET) is not None
    if draft and ok:
        ok = _restore(name, draft)
    return ok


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
