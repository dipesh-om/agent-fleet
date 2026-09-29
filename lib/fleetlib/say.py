"""fleet-say: type a message into a running session.

Safe by default: when the state of the input box is not provable, nothing is
sent and any draft is left (or put back) exactly as it was.

Refused before anything is touched (exit 1, `<target> is busy / showing a
dialog — not sending`; checked again right before typing): the pane shows "esc to interrupt", has no `❯` prompt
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
that cannot finish within RESTORE_BUDGET seconds (per phase: clearing what we
typed, then clearing a remainder, each bounded) gives up and says `draft
restore incomplete (draft was: "...")`, so the draft text is never lost. Nothing
is ever typed or cleared in a dialog, and text that is not ours (neither the
draft nor a piece of what we typed) is never erased. Limits: a pane that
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

From the command line every message starts with `[from <sender>] `: the name of the fleet session
whose tmux pane the command runs in (from TMUX_PANE, so best effort), else `shell`. A track pane
cannot message the governor at all (exit 1): the human reaches the governor through Remote Control
or the attached terminal, and a track's words must not pass as theirs.

Delivery is confirmed: a user (or queued) record starting with the message text
must show up in the target session's transcript (registry session id,
`fleetlib.transcript`) within DELIVERY_WAIT seconds. If not, one retry: a last
look for a late arrival, Escape only when the visible screen shows a known dialog
by structure (a KNOWN_DIALOGS phrase together with an option line, or a footer
line such as "Esc to cancel"; never while the agent is busy; never Enter, arrows
or digits, so a dialog is never accepted or changed), our own unsent copy is
cleared, the text is retyped and awaited again; an Escape that leaves the dialog
open ends the attempt. Still absent: our text is removed, the draft put back and
the result is code "undelivered" (exit 4, `not delivered ...`) so the caller
reports a failure. A session with no registry record, or whose transcript file
does not exist, cannot be confirmed: it is reported as `sent (unconfirmed: ...)`,
exit 0, and is not retyped. Every attempt that typed text and Enter counts once
against the nudge cap, delivered or not; a retry is not a second nudge. Limit: the retry only runs when the box
is empty or holds a single line that is a prefix of our own text.

Nudges are capped at 2 per session per rolling hour (`say.json`, one sender per
session at a time under a lock so concurrent calls cannot both take the last
slot; other sessions are not blocked). `--no-cap` neither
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

from . import config, paths, supervisor, textsafe, tmux, tracksel, transcript

CAP = 2
WINDOW = 3600
CLEAR_TRIES = 5
RESTORE_TRIES = 60
RESTORE_BUDGET = 10.0  # seconds; bounds how long a restore can hold the lock
CHANGE_WAIT = 2.0
MAX_TEXT = 4000
DELIVERY_WAIT = 30.0  # seconds to wait for the message to show up in the session transcript
SETTLE = 2.0          # extra look for a late arrival before retyping
# Lower-case phrases of Claude Code dialogs that may swallow typed input. A phrase alone is not
# enough (agent output can say the same words): it must come with a numbered or selected option
# line. A dialog footer ("Enter to confirm", "Esc to cancel") on a line of its own also counts.
KNOWN_DIALOGS = ("do you trust", "trust this folder", "trust the files", "do you want to",
                 "help improve claude", "how is claude doing")
_SELECTED = re.compile(r"^❯\s*(?:\d+[.)]\s|yes\b|no\b)", re.I)  # the highlighted option of a dialog
_OTHER_OPTION = re.compile(r"^(?:\d+[.)]\s|yes\b|no\b)", re.I)
_SIDES = re.compile(r"^[│┃|\s]+|[│┃|\s]+$")  # a dialog drawn inside a frame
_RULE = re.compile(r"^[─━═╭╮╰╯┌┐└┘╌\-_=]{3,}$")  # a horizontal rule or frame edge
MIN_OWN = 4  # shorter box text is never assumed to be a piece of ours
_FOOTER = re.compile(r"^(?:enter to confirm|esc to cancel|press enter to continue)\b", re.I)
PREFIX = "Message from the governor: "
SPECIAL = ("/", "!", "#", "?", "@")
PLACEHOLDERS = (re.compile(r'^Try ".*"$'),)
USAGE = "usage: fleet-say [--project <project>] <track | project/track | governor> \"<message>\" [--no-cap] [--adopted]"

_ANSI = re.compile(r"\x1b\[[0-9;:?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")
_TOKEN = re.compile(r"\x1b\[([0-9;:]*)([@-~])|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b.|(.)", re.S)
_BORDER = re.compile(r"^[─━═╭╮╰╯│┌┐└┘\-_=\s]+$")
_OPTION = re.compile(r"^(?:❯\s*)?\d+[.)]\s")


def _path():
    return os.path.join(paths.state_dir(), "say.json")


@contextlib.contextmanager
def _flock(fname):
    with open(os.path.join(paths.state_dir(), fname), "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _locked(name):
    """One sender per session at a time (cap check, send, confirm, record); other sessions are free."""
    # the name is a window name such as "myapp/api": make it a safe file name
    return _flock("say-" + re.sub(r"[^A-Za-z0-9_.-]", "_", name) + ".lock")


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
    with _flock("say.json.lock"):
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
        self.name = name
        raw = tmux.capture(name, lines=0, escapes=True)  # the visible screen, captured once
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
        return self.text == "" or self.placeholder

    @property
    def dialog(self):
        """No prompt line, a selection option, or a known dialog on the visible screen: never type into it."""
        return (self.idx is None or _is_menu(self.lines, self.idx) or _known_dialog(self.plain))

    @property
    def unsafe(self):
        return self.dialog or tmux.is_busy(self.plain.rstrip())


def _wait_change(name, before):
    """Poll the pane until the input box differs from `before` (or CHANGE_WAIT); returns the Pane."""
    end = time.time() + CHANGE_WAIT
    while True:
        p = Pane(name)
        if p.text != before or time.time() >= end:
            return p
        time.sleep(0.05)


def _settled(name, p, quiet=0.3):
    """Wait (at most CHANGE_WAIT) until the box has stopped changing, e.g. text still being typed."""
    end = time.time() + CHANGE_WAIT
    since = time.time()
    while time.time() < end and time.time() - since < quiet:
        time.sleep(0.05)
        q = Pane(name)
        if q.text != p.text:
            p, since = q, time.time()
    return p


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
        if p.dialog:  # something opened between two tries: stop pressing keys
            return None
        if p.empty and not p.cont:
            return p
        prev = p.text
    return None


def _ours(text, draft, sent):
    """Is `text` (what the box shows) only a piece of the draft or of what we typed?"""
    return len(text) >= MIN_OWN and (draft.startswith(text) or bool(sent) and sent.startswith(text[:80]))


def _restore(name, draft, sent=""):
    """Put the draft back exactly (clearing a remainder of our own first). True when done.

    Never types or clears in a dialog, and never erases text that is not ours (`draft`
    or the `sent` message): an operator may have typed meanwhile.
    """
    p = Pane(name)
    if p.dialog:
        return False
    if p.text == draft and not p.placeholder:
        return True
    if not p.empty:
        if not _ours(p.text, draft, sent) or _clear(name, p.text, RESTORE_TRIES, RESTORE_BUDGET) is None:
            return False
    return tmux.send_literal(name, draft).returncode == 0


# ---- sending ----

def say_ex(name, msg, now, cap=True):
    """Type `msg` into session `name`. Returns (ok, code, note).

    code: "sent", "empty", "down", "cap", "busy", "draft" (multi-line, or could
    not clear), "toolong", "failed" (tmux error) or "undelivered" (typed, but
    the message never showed up in the session transcript).
    """
    with _locked(name):
        return _say(name, msg, now, cap)


def _say(name, msg, now, cap):
    if not one_line(msg.strip()).strip():  # judged after flattening: "\x07" is empty too
        return False, "empty", "empty message"
    if not tmux.windows().get(name):
        if tmux.window_state(name) == "changed":
            return False, "down", (f"{name}: its adopted tmux window was replaced (a new window has the same name); "
                                   "re-adopt with fleet adopt --force")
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
                                    + ("draft restored" if restored else _lost(draft)[2:])
                                    + ", nothing sent")
    if Pane(name).unsafe:  # something opened while we were clearing
        restored = not draft or _restore(name, draft)
        return False, "busy", f"{name} is busy / showing a dialog — not sending" + ("" if restored else _lost(draft))
    path = _transcript_path(name)
    off = transcript.size(path) if path else 0
    lit = tmux.send_literal(name, text)
    if lit.returncode != 0 or tmux.send_keys(name, "Enter").returncode != 0:
        undone = _undo(name, draft, before.text, lit.returncode == 0, text)
        return False, "failed", f"send to {name} failed" + ("" if undone else _lost(draft))
    if cap:  # an attempt that typed text counts, delivered or not (a retry is still one nudge)
        _record(name, now)
    if path is None:
        return True, "sent", "sent (unconfirmed: no registry record)"
    res = _confirm(name, text, path, off)
    if res == "nofile":
        return True, "sent", "sent (unconfirmed: transcript not found)"
    if res == "fail":
        undone = _undo(name, draft, "", False, text)
        return False, "undelivered", (f"not delivered: {name} did not show the message after a retry; "
                                      "report this as a failure, do not assume it was received"
                                      + ("" if undone else _lost(draft)))
    return True, "sent", ""


def _lost(draft):
    """Note suffix when the draft could not be put back: the text itself, so it is never lost."""
    return f'; draft restore incomplete (draft was: "{draft}")' if draft else "; box not restored"


def _confirm(name, text, path, off):
    """"ok", "nofile" (no transcript file to look at: cannot confirm, do not retype) or "fail"."""
    if _seen(path, off, text[:80], DELIVERY_WAIT):
        return "ok"
    if not os.path.exists(path):
        return "nofile"
    return "ok" if _retry(name, text, path, off) else "fail"


def _transcript_path(name):
    rec = supervisor.get(name)
    if not rec or not rec.get("cwd") or not rec.get("session_id"):
        return None  # not a registered session: delivery cannot be confirmed
    return transcript.path_for(rec["cwd"], rec["session_id"])


def _seen(path, off, needle, wait):
    """Did a user record starting with `needle` appear after byte `off` within `wait` seconds?"""
    end = time.time() + wait
    while True:
        if any(t.strip().startswith(needle) for t in transcript.user_texts_since(path, off)):
            return True
        if time.time() >= end:
            return False
        time.sleep(0.1)


def _known_dialog(screen):
    """A known dialog on this screen, by structure. Ordinary output never qualifies.

    Either the highlighted option (`❯ 1. ...`, `❯ Yes`) with a known phrase in the few lines
    above it, without a horizontal rule in between; or a footer ("Enter to confirm", "Esc to
    cancel") within the last four non-empty lines. Frame characters `│` are ignored. A normal
    input prompt (`❯` empty or plain text) is not a highlighted option, and a numbered list
    in the agent's output is not one either.
    """
    lines = [_SIDES.sub("", l) for l in screen.rstrip().splitlines()]
    if any(_FOOTER.match(l) for l in [l for l in lines if l][-4:]):
        return True
    for i, l in enumerate(lines):
        if _SELECTED.match(l):
            if not re.match(r"^❯\s*\d", l):  # "❯ Yes" alone is just typing: a menu has another option below
                nxt = next((x for x in lines[i + 1:] if x), "")
                if not _OTHER_OPTION.match(nxt):
                    continue
            for j in range(i - 1, max(-1, i - 5), -1):
                if _RULE.match(lines[j]):
                    break
                if any(k in lines[j].lower() for k in KNOWN_DIALOGS):
                    return True
    return False


def _retry(name, text, path, off):
    """The message did not show up: try once more. True when it arrived.

    Order: a last look for a late arrival (so it is never typed twice); Escape,
    only when the pane shows a known dialog (never Enter, arrows or digits, so a
    dialog is never accepted or changed); remove our own unsent copy from the
    box; retype; wait again. Anything unexpected in the pane means give up.
    """
    needle = text[:80]
    if _seen(path, off, needle, SETTLE):
        return True
    screen = Pane(name).plain
    if _known_dialog(screen) and not tmux.is_busy(screen.rstrip()):  # Escape would interrupt a working agent
        if tmux.send_keys(name, "Escape").returncode != 0:
            return False
        end = time.time() + SETTLE
        while _known_dialog(Pane(name).plain) and time.time() < end:
            time.sleep(0.05)
        if _seen(path, off, needle, 0):
            return True
    pane = Pane(name)
    if pane.unsafe:
        return False
    if not pane.empty:
        if not _ours(pane.text, "", text) or _clear(name, pane.text, CLEAR_TRIES) is None:
            return False  # not our text, or it will not clear: leave it alone
    if tmux.send_literal(name, text).returncode != 0 or tmux.send_keys(name, "Enter").returncode != 0:
        return False
    return _seen(path, off, needle, DELIVERY_WAIT)


def _undo(name, draft, before, typed, sent):
    """After a failed send: remove what we typed and put the draft back. True when clean.

    `before` is the box text before typing; when text was typed, wait (up to
    CHANGE_WAIT) for the redraw to show it so it is not mistaken for the old box.
    Nothing is sent into a dialog, and text that is not ours (neither the draft nor a
    piece of `sent`) is never erased.
    """
    p = _settled(name, _wait_change(name, before)) if typed else Pane(name)
    if p.dialog:
        return False
    ok = True
    if typed and p.empty:
        # The redraw may simply be late. Keys are handled in order, so one more C-u
        # removes the typed text whenever it lands, before the draft is typed back.
        tmux.send_keys(name, "C-u")
        p = _settled(name, Pane(name))
    if not p.empty and p.text != draft:
        if not _ours(p.text, draft, sent):
            return False
        ok = _clear(name, p.text, RESTORE_TRIES, RESTORE_BUDGET) is not None
    if draft and ok:
        ok = _restore(name, draft, sent)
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


def sender():
    """Who is calling: the name of the fleet session whose pane this runs in, else `shell`.

    Best effort: it reads TMUX_PANE, which the caller controls. It tags messages so the receiver can
    tell a track's words from a person's; it is not authentication."""
    name = tmux.window_of_pane(tmux.session(), os.environ.get("TMUX_PANE", ""))
    if name and (name == "governor" or supervisor.get(name) is not None):
        return textsafe.strip(name)
    return "shell"


def main(argv):
    seen = set()
    try:
        proj, pos = tracksel.parse_project_flag(argv, USAGE, flags=("-h", "--help", "--no-cap", "--adopted"),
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
    rec = supervisor.get(name)
    if supervisor.observing(rec):
        if "--adopted" not in seen:
            print(f"fleet-say: {name} is adopted and not yet cut over (observing; a human can pass --adopted for "
                  "a one-off message; the governor must not; best effort, `env` can bypass the check): the supervisor that started it may be typing "
                  "into the same window, and two writers garble the session. Cut over with "
                  f"`fleet adopt --live {rec.get('project')} {rec.get('track')}` once the old supervisor is off",
                  file=sys.stderr)
            return 1
        gov = tmux.pane_id(tmux.session(), "governor")
        if gov and os.environ.get("TMUX_PANE") == gov:
            print(f"fleet-say: {name} is observing; --adopted is for a human, not the governor. "
                  "Tell the human instead", file=sys.stderr)
            return 1
    who = sender()
    if name == "governor" and who not in ("governor", "shell"):
        print(f"fleet-say: {who} cannot message the governor: a track's words are not the human's. "
              "Report through your work (PR, commits) instead; the human writes to the governor "
              "through Remote Control or the attached terminal", file=sys.stderr)
        return 1
    msg = pos[1]
    if one_line(msg.strip()).strip():  # an empty message stays empty and is refused as such
        msg = f"[from {who}] {msg}"
    ok, code, note = say_ex(name, msg, time.time(), "--no-cap" not in seen)
    if ok:
        print(f"{name}: {note}" if note else f"sent to {name}")
        return 0
    print(f"fleet-say: {note}", file=sys.stderr)
    return {"cap": 3, "undelivered": 4}.get(code, 1)
