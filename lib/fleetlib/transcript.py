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
