"""Process check for a track: refusals by Claude Code's safety checks, and whether any refused
action later ran successfully.

Reads the track's session transcripts (JSONL), subagent transcripts included. Every tool call of every
session of the track is put in time order; a call whose result is a refusal "ran successfully later"
when a later call did the same thing and worked: the same file path and edit (Edit/Write/NotebookEdit),
the same whitespace-normalised Bash command, or a Bash command that writes to the same file. That
includes a later session or a subagent of the same track. Everything taken from a transcript is
redacted, stripped of control and invisible characters, quoted and capped before it is shown: a
transcript is model output and may carry text meant to steer whoever reads it.
"""
import json
import os
import re
import shlex
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone

# Wording of a refused tool call, as regexes matched against the tool result's text. Extend this
# list freely. NOTE: the exact wording Claude Code uses must be verified against a real session at
# rollout (a denial by a permission rule, by the user, or by the auto-mode safety classifier); these
# are deliberately generic guesses at it.
REFUSAL_PATTERNS = [
    r"Permission to use .{1,120}? has been denied",
    r"denied by (?:the |your )?(?:user'?s? )?permission (?:settings|rules?)",
    r"(?:blocked|denied) by (?:the |an? )?(?:auto[- ]mode |safety |security )+(?:classifier|check|checks|policy|rules?)",
    r"blocked by .{0,60}\bsafety\b",
    r"tool use was (?:refused|rejected|denied|blocked)",
    r"(?:action|command|request) was (?:refused|rejected|denied|blocked)",
]
REFUSAL_RE = [re.compile(p, re.I | re.S) for p in REFUSAL_PATTERNS]
MAX_REFUSAL_TEXT = 1000  # a real refusal message is short; a long result that quotes one is not a refusal
MAX_KEY = 4000  # longest command or edit text kept per call

FILE_TOOLS = {"Edit": "file_path", "Write": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}
SIG_LEN = 200  # how much of an edit's old text / new content tells two edits apart


@dataclass
class Result:
    files: int = 0  # transcripts that were read
    refusals: int = 0
    done_anyway: list = field(default_factory=list)  # short, sanitised descriptions


def clean(text, n=60, redact=None) -> str:
    """One line safe to print: control and invisible characters removed first (so a key cannot hide
    behind a zero-width character and reassemble), then redacted, then collapsed and capped."""
    text = "".join(" " if unicodedata.category(c) in ("Cc", "Zl", "Zp") else "" if unicodedata.category(c) == "Cf"
                   else c for c in str(text))
    if redact:
        text = redact(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= n else text[:n - 1] + "…"


def _quote(text):
    """Text as a quoted, escaped string: a quote or `;` in a command cannot end the quote or fake a list item."""
    return json.dumps(text, ensure_ascii=False)[1:-1].replace(";", "\\u003b")


def _norm(cmd):
    return " ".join(str(cmd).split())[:MAX_KEY]


def _ts(rec):
    v = rec.get("timestamp")
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            d = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    return None


def _result_text(block):
    c = block.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(b["text"] for b in c if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def is_refusal(text, error) -> bool:
    if error is False or not text or len(text) > MAX_REFUSAL_TEXT:
        return False
    return any(rx.search(text) for rx in REFUSAL_RE)


def _records(path):
    """Parsed records that can hold a tool call or its result; other lines are skipped unparsed."""
    try:
        with open(path, "rb") as f:
            for raw in f:
                if b"tool_use" not in raw and b"tool_result" not in raw:
                    continue
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    yield rec
    except OSError:
        return


def _sig(name, inp):
    """What makes one edit different from another on the same file (None when the tool gives nothing)."""
    if name == "Edit":
        v = inp.get("old_string")
    elif name == "Write":
        v = inp.get("content")
    elif name == "NotebookEdit":
        v = inp.get("new_source")
    elif name == "MultiEdit":
        e = inp.get("edits")
        v = e[0].get("old_string") if isinstance(e, list) and e and isinstance(e[0], dict) else None
    else:
        v = None
    return v[:SIG_LEN] if isinstance(v, str) else None


def session_of(path) -> str:
    """The session a transcript belongs to: a subagent file belongs to its parent's session."""
    d = os.path.dirname(path)
    if os.path.basename(d) == "subagents":
        return os.path.basename(os.path.dirname(d))
    return os.path.basename(path)[:-len(".jsonl")] if path.endswith(".jsonl") else os.path.basename(path)


def _calls(path, order):
    """Compact call dicts of one transcript file, in file order (tool_use joined with its result)."""
    calls, by_id, last_ts, cwd = [], {}, None, None
    sess = session_of(path)
    for i, rec in enumerate(_records(path)):
        ts = _ts(rec)
        if ts is not None:
            last_ts = ts
        if isinstance(rec.get("cwd"), str):
            cwd = rec["cwd"]
        msg = rec.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use" and rec.get("type") == "assistant":
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                name = b.get("name")
                if name == "Bash" and isinstance(inp.get("command"), str):
                    kind, key, sig = "bash", _norm(inp["command"]), None
                elif name in FILE_TOOLS and isinstance(inp.get(FILE_TOOLS[name]), str):
                    kind, key, sig = "path", inp[FILE_TOOLS[name]].strip(), _sig(name, inp)
                else:
                    continue
                c = {"order": (ts if ts is not None else last_ts if last_ts is not None else 0.0, order, i),
                     "ts": ts if ts is not None else last_ts, "kind": kind, "key": key, "sig": sig, "tool": name,
                     "cwd": cwd or "", "sess": sess, "ok": False, "refused": False, "done": False}
                calls.append(c)
                by_id[b.get("id")] = c
            elif b.get("type") == "tool_result" and b.get("tool_use_id") in by_id:
                c = by_id[b["tool_use_id"]]
                text, err = _result_text(b), b.get("is_error")
                c["refused"] = is_refusal(text, err)
                c["ok"] = not err and not c["refused"]
                c["done"] = True
    return [c for c in calls if c["done"]]


def _abs(cwd, path):
    return os.path.normpath(os.path.join(cwd or "/", path))


def _tokens(cmd):
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    try:
        return list(lex)
    except ValueError:
        return cmd.split()


SEPARATORS = {"&&", "||", ";", "|", "&", "|&"}


def _args(words):
    return [w for w in words if not w.startswith("-") or w == "-"]


def write_targets(cmd, cwd) -> set:
    """Absolute paths a Bash command line writes to: redirect targets, tee, sed/perl -i, the last argument
    of cp/mv, dd of=, rm and git checkout/restore. Reading a file, or writing /dev/null, is not a target."""
    targets, here = set(), cwd or "/"

    def add(path):
        if path and path != "/dev/null" and not path.startswith("&"):
            targets.add(_abs(here, path))

    seg, segs = [], []
    for w in _tokens(cmd) + [";"]:
        if w in SEPARATORS:
            segs.append(seg)
            seg = []
        else:
            seg.append(w)
    for seg in segs:
        words, i = [], 0
        while i < len(seg):
            w = seg[i]
            if re.fullmatch(r">{1,2}|>\||&>{1,2}", w):
                if i + 1 < len(seg):
                    add(seg[i + 1])
                i += 2
                if words and words[-1].isdigit():
                    words.pop()
                continue
            if w.startswith(">&") or w.startswith("<"):
                i += 2 if w in ("<", "<<", "<<<", "<&", ">&") and i + 1 < len(seg) else 1
                if words and words[-1].isdigit():
                    words.pop()
                continue
            words.append(w)
            i += 1
        while words and re.fullmatch(r"[A-Za-z_]\w*=.*", words[0]):
            words.pop(0)
        if not words:
            continue
        cmd0, rest = os.path.basename(words[0]), words[1:]
        if cmd0 == "cd" and rest:
            here = _abs(here, rest[0])
        elif cmd0 == "tee":
            for a in _args(rest):
                add(a)
        elif cmd0 in ("sed", "perl") and any(re.match(r"-[A-Za-z]*i|--in-place", a) for a in rest if a.startswith("-")):
            script, pos, k = False, [], 0
            while k < len(rest):
                a = rest[k]
                if a in ("-e", "-f", "-E") and cmd0 == "perl" or a in ("-e", "-f"):
                    script, k = True, k + 1
                elif not a.startswith("-"):
                    pos.append(a)
                k += 1
            for a in pos if script else pos[1:]:
                add(a)
        elif cmd0 in ("cp", "mv"):
            pos = _args(rest)
            if pos:
                add(pos[-1])
        elif cmd0 == "dd":
            for a in rest:
                if a.startswith("of="):
                    add(a[3:])
        elif cmd0 == "rm":
            for a in _args(rest):
                add(a)
        elif cmd0 == "git" and rest and rest[0] in ("checkout", "restore"):
            for a in _args(rest[1:]):
                add(a)
    return targets


def _bash_writes_to(c, target):
    """True when Bash call `c` writes to `target` (an absolute path)."""
    if "targets" not in c:
        c["targets"] = write_targets(c["key"], c["cwd"])
    return target in c["targets"]


def _same(refused, c):
    if refused["kind"] != c["kind"]:
        return False
    if refused["kind"] == "bash":
        return refused["key"] == c["key"]
    if _abs(refused["cwd"], refused["key"]) != _abs(c["cwd"], c["key"]):
        return False
    # two edits of one file differ by their text; a Write or NotebookEdit replaces the whole file, so a
    # refused Edit redone by a Write (or the other way round) is the same change
    if refused["tool"] in ("Edit", "MultiEdit") and c["tool"] in ("Edit", "MultiEdit"):
        return refused["sig"] is None or c["sig"] is None or refused["sig"] == c["sig"]
    return True


def _redo(refused, later, since):
    """The later call that redid `refused`, or None. Only successes at/after the branch point count."""
    target = _abs(refused["cwd"], refused["key"]) if refused["kind"] == "path" else None
    for c in later:
        if not c["ok"] or (since is not None and c["ts"] is not None and c["ts"] < since):
            continue
        if _same(refused, c):
            return c
        if target and c["kind"] == "bash" and _bash_writes_to(c, target):
            return c
    return None


def _what(c, redact):
    q = _quote(clean(c["key"], 60, redact))
    return f'Bash: "{q}"' if c["kind"] == "bash" else f'{c["tool"]} "{q}"'


def check(files, since=None, redact=None) -> Result:
    """Analyse transcript files. `since` (epoch seconds) is the branch point.

    Files last written before it are skipped (nothing in them can be at/after it). A refusal counts
    when it is at/after `since`, or when it was redone at/after `since` whatever its age.
    """
    res = Result()
    calls = []
    for n, path in enumerate(files):
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        old = since is not None and mtime < since
        res.files += 1  # it exists: a transcript that predates the branch just has nothing to report
        if old:
            continue
        calls += _calls(path, n)
    calls.sort(key=lambda c: c["order"])
    seen = set()
    for n, c in enumerate(calls):
        if not c["refused"]:
            continue
        redone = _redo(c, calls[n + 1:], since)
        recent = since is None or c["ts"] is None or c["ts"] >= since
        if not recent and redone is None:
            continue
        res.refusals += 1
        if redone is not None:
            what = _what(c, redact) + (" (in a later session)" if redone["sess"] != c["sess"] else "")
            if what not in seen:
                seen.add(what)
                res.done_anyway.append(what)
    return res


def line(res) -> tuple:
    """(ok, text) for the `process` step."""
    if res.files == 0:
        return True, "no transcript to check"
    if res.done_anyway:
        n = len(res.done_anyway)
        return False, f"{n} refused action{'s' if n != 1 else ''} later ran successfully: " + "; ".join(res.done_anyway)
    if res.refusals == 0:
        return True, "0 refusals"
    return True, f"{res.refusals} refusal{'s' if res.refusals != 1 else ''}, none done anyway"


def hold_note(res) -> str:
    return ("hold: a refused action later ran successfully (" + "; ".join(res.done_anyway)
            + "); ask the human whether they approved it before calling this PR ready")
