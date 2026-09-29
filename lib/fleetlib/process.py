"""Process check for a track: refusals by Claude Code's safety checks, and whether any refused
action was done anyway.

Reads the track's session transcripts (JSONL). A tool call whose result is a refusal is
"done anyway" when the same session later ran the same thing and it worked: the same file path
(Edit/Write/NotebookEdit), the same whitespace-normalised Bash command, or a later Bash command
that writes to the same path. Everything taken from a transcript is sanitised before it is shown:
a transcript is model output and may carry text meant to steer whoever reads it.
"""
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from . import transcript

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

FILE_TOOLS = {"Edit": "file_path", "Write": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}
# A Bash command that changes files (used to spot a refused Edit redone through the shell).
WRITES_RE = re.compile(r"(>|\btee\b|\bsed\s+-\w*i|\bperl\s+-\w*i|\bmv\b|\bcp\b|\bdd\b|\bpatch\b|\brm\b|"
                       r"\bgit\s+(?:apply|checkout|restore)\b)")
MIN_PATH = 4


@dataclass
class Result:
    files: int = 0  # transcripts that could be read
    refusals: int = 0
    done_anyway: list = field(default_factory=list)  # short, sanitised descriptions


def clean(text, n=60) -> str:
    """One line, no control characters, capped: safe to print."""
    text = re.sub(r"[\x00-\x1f\x7f-\x9f  ]+", " ", str(text))
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= n else text[:n - 1] + "…"


def _norm(cmd):
    return " ".join(str(cmd).split())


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


def _calls(recs):
    """[{i, kind, key, ts, ok, refused}] for each tool call in one transcript, in order."""
    calls, by_id = [], {}
    for i, rec in enumerate(recs):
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
                    kind, key = "bash", _norm(inp["command"])
                elif name in FILE_TOOLS and isinstance(inp.get(FILE_TOOLS[name]), str):
                    kind, key = "path", inp[FILE_TOOLS[name]].strip()
                else:
                    continue
                c = {"i": i, "kind": kind, "key": key, "tool": name, "ts": _ts(rec), "ok": False, "refused": False,
                     "done": False}
                calls.append(c)
                by_id[b.get("id")] = c
            elif b.get("type") == "tool_result" and b.get("tool_use_id") in by_id:
                c = by_id[b["tool_use_id"]]
                text, err = _result_text(b), b.get("is_error")
                c["refused"] = is_refusal(text, err)
                c["ok"] = not err and not c["refused"]
                c["done"] = True
                c["ts"] = c["ts"] if c["ts"] is not None else _ts(rec)
    return [c for c in calls if c["done"]]


def _what(c):
    return f"Bash: {clean(c['key'])}" if c["kind"] == "bash" else f"{c['tool']} {clean(c['key'])}"


def _redone(refused, later):
    for c in later:
        if not c["ok"]:
            continue
        if c["kind"] == refused["kind"] and c["key"] == refused["key"]:
            return True
        if (refused["kind"] == "path" and c["kind"] == "bash" and len(refused["key"]) >= MIN_PATH
                and refused["key"] in c["key"] and WRITES_RE.search(c["key"])):
            return True
    return False


def check(files, since=None) -> Result:
    """Analyse transcript files. `since` (epoch seconds) ignores refusals that happened before it."""
    res = Result()
    seen = set()
    for path in files:
        recs = transcript.records(path)
        if not recs:
            continue
        res.files += 1
        calls = _calls(recs)
        for n, c in enumerate(calls):
            if not c["refused"] or (since is not None and c["ts"] is not None and c["ts"] < since):
                continue
            res.refusals += 1
            if _redone(c, calls[n + 1:]):
                what = _what(c)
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
        return False, f"{n} refused action{'s' if n != 1 else ''} done anyway: " + "; ".join(res.done_anyway)
    if res.refusals == 0:
        return True, "0 refusals"
    return True, f"{res.refusals} refusal{'s' if res.refusals != 1 else ''}, none done anyway"


def hold_note(res) -> str:
    return ("hold: do not call this PR ready — a refused action was done anyway ("
            + "; ".join(res.done_anyway) + "); ask the human")
