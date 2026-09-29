"""Read Claude Code session transcripts (JSONL, one record per line) without ever raising."""
import glob
import json
import os
from dataclasses import dataclass, field

from . import paths

TAIL_BYTES = 256 * 1024


@dataclass
class Sub:
    path: str
    mtime: float
    finished: bool


@dataclass
class Info:
    exists: bool = False
    mtime: float = None
    last_text: str = None
    last_is_final: bool = False
    subagents: list = field(default_factory=list)


def path_for(cwd, sid) -> str:
    return os.path.join(paths.claude_project_dir(cwd), sid + ".jsonl")


def _tail_records(path):
    """Parsed records from the last TAIL_BYTES of the file; unparseable lines are skipped."""
    with open(path, "rb") as f:
        size = f.seek(0, os.SEEK_END)
        start = max(0, size - TAIL_BYTES)
        f.seek(max(0, start - 1))
        data = f.read()
    if start > 0:
        # The read began one byte early, so dropping through the first newline removes exactly
        # the partial line (or nothing but that byte when the window starts on a line boundary).
        nl = data.find(b"\n")
        data = b"" if nl < 0 else data[nl + 1:]
    out = []
    for raw in data.split(b"\n"):
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _assistant(rec):
    """(text or None, stop_reason) for an assistant record, else None."""
    if rec.get("type") != "assistant":
        return None
    msg = rec.get("message")
    if not isinstance(msg, dict):
        return None
    content = msg.get("content")
    parts = []
    if isinstance(content, list):
        parts = [b["text"] for b in content
                 if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
    return ("".join(parts) if parts else None), msg.get("stop_reason")


def _summarise(path):
    """(last_text, last_is_final) over the tail of one transcript."""
    last_text, final, seen = None, False, False
    for rec in _tail_records(path):
        if rec.get("type") == "user":
            final = False  # new input (a prompt or a tool result) after the last answer
            continue
        a = _assistant(rec)
        if a is None:
            continue
        seen = True
        final = a[1] == "end_turn"
        if a[0] is not None:
            last_text = a[0]
    return last_text, (final and seen)


def read(cwd, sid) -> Info:
    path = path_for(cwd, sid)
    try:
        mtime = os.path.getmtime(path)
        text, final = _summarise(path)
    except OSError:
        return Info()
    subs = []
    for sp in sorted(glob.glob(os.path.join(path[:-len(".jsonl")], "subagents", "agent-*.jsonl"))):
        try:
            sm = os.path.getmtime(sp)
            _t, done = _summarise(sp)
        except OSError:
            continue
        subs.append(Sub(path=sp, mtime=sm, finished=done))
    return Info(exists=True, mtime=mtime, last_text=text, last_is_final=final, subagents=subs)


def size(path) -> int:
    """Current size of a transcript file (0 when missing)."""
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _texts(rec):
    """Strings a record carries as user input: a prompt, its text blocks, or a queued message."""
    if rec.get("type") == "queue-operation":
        c = rec.get("content")
        return [c] if isinstance(c, str) else []
    if rec.get("type") != "user":
        return []
    msg = rec.get("message")
    c = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(c, str):
        return [c]
    if isinstance(c, list):
        return [b["text"] for b in c if isinstance(b, dict) and isinstance(b.get("text"), str)]
    return []


def user_texts_since(path, offset) -> list:
    """User-input strings written to the transcript after byte `offset`, never raising.

    A partial last line (write in progress) and unparseable lines are skipped. If the file is
    now smaller than `offset` it is read from the start.
    """
    try:
        with open(path, "rb") as f:
            end = f.seek(0, os.SEEK_END)
            f.seek(offset if 0 <= offset <= end else 0)
            data = f.read()
    except OSError:
        return []
    out = []
    for raw in data.split(b"\n")[:-1] if not data.endswith(b"\n") else data.split(b"\n"):
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.extend(_texts(rec))
    return out


def records(path):
    """Every parseable record of a transcript, in file order. Never raises; [] when unreadable."""
    out = []
    try:
        with open(path, "rb") as f:
            for raw in f:
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
    except OSError:
        return []
    return out


def session_files(cwd, sid=None) -> list:
    """Transcript files of a working directory, oldest first: every session ever run there, subagents included.

    The pinned session's file is always included when it exists.
    """
    d = paths.claude_project_dir(cwd)
    found = glob.glob(os.path.join(d, "*.jsonl")) + glob.glob(os.path.join(d, "*", "subagents", "*.jsonl"))
    if sid:
        cur = path_for(cwd, sid)
        if os.path.exists(cur) and cur not in found:
            found.append(cur)

    def mtime(p):
        try:
            return os.path.getmtime(p)
        except OSError:
            return 0
    return sorted(found, key=mtime)
