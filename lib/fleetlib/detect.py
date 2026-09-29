"""Pure detectors: pane text + transcript Info + a clock value in, conditions out.

No subprocess, no clock reads and no file access here; callers pass everything in.
"""
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from . import clock, textsafe, tmux

STALLED_IDLE = 1200   # 20 min
HUNG_SILENT = 1800    # 30 min
DEAD_SUB_SILENT = 1800
ASKING_IDLE = 120     # 2 min
QUOTE_MAX = 160

# The session must be waiting on an AGENT (a bare "task" is too loose); fenced code is stripped first.
WAITING_RE = re.compile(
    r"\bwaiting (on|for) .*\b(agent|subagent)s?\b|\b(agent|subagent)s?\b .*running", re.I)
_FENCE_RE = re.compile(r"```.*?(```|\Z)", re.S)
DONE_RE = re.compile(r"\b(done|finished|complete[d]?|stopped (after|at))\b|draft PR|PR #\d+", re.I)
LIMIT_RE = re.compile(r"You['\u2019]ve hit your .{0,40}limit")
_USAGE_LINE_RE = re.compile(r"^\s*Current (?:session|week)\b.*?(\d+)% used", re.M)


@dataclass
class Condition:
    key: str    # "<name>:<kind>"
    kind: str   # stalled, hung, dead-subagent, asking, finished, limit
    text: str


def _hhmm(ts, tz=None):
    """HH:MM in the configured timezone (the same one the event header uses); machine-local if none given."""
    if tz is None:
        return time.strftime("%H:%M", time.localtime(ts))
    return datetime.fromtimestamp(ts, timezone.utc).astimezone(clock.zone(tz)).strftime("%H:%M")


def _tail(text, n=QUOTE_MAX):
    return text[-n:] if len(text) > n else text


def _last_paragraph(text):
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    return " ".join(paras[-1].split()) if paras else ""


def session_conditions(name, pane, info, now, tz=None):
    out = []

    def add(kind, text):
        out.append(Condition("%s:%s" % (name, kind), kind, text))

    if LIMIT_RE.search(pane or ""):
        add("limit", "hit the usage limit")

    if not info.exists or info.mtime is None:
        return out

    idle_s = now - info.mtime
    busy = tmux.is_busy(pane or "")
    subs = info.subagents or []
    newest = max([info.mtime] + [s.mtime for s in subs])
    text = info.last_text or ""

    if not busy and idle_s >= STALLED_IDLE:
        m = WAITING_RE.search(_FENCE_RE.sub("", text))
        live = any((not s.finished) and now - s.mtime < DEAD_SUB_SILENT for s in subs)
        if m and not live:
            add("stalled", 'stalled %dm ("%s"; agent log silent since %s)'
                % (idle_s // 60, textsafe.quote(_tail(m.group(0))), _hhmm(newest, tz)))

    if busy and now - newest >= HUNG_SILENT:
        add("hung", "hung %dm (busy, no transcript write since %s)"
            % ((now - newest) // 60, _hhmm(newest, tz)))

    dead = [s for s in subs if (not s.finished) and now - s.mtime >= DEAD_SUB_SILENT]
    if dead:
        last = max(s.mtime for s in dead)
        add("dead-subagent", "dead subagent: %d listed as running, log silent %dm since %s"
            % (len(dead), (now - last) // 60, _hhmm(last, tz)))

    if not busy and idle_s >= ASKING_IDLE and info.last_is_final and text.rstrip().endswith("?"):
        add("asking", 'asking: "%s"' % textsafe.quote(_tail(_last_paragraph(text))))

    if (not busy and info.last_is_final and not text.rstrip().endswith("?")
            and DONE_RE.search(text)):
        add("finished", 'finished: "%s"' % textsafe.quote(_tail(_last_paragraph(text))))

    return out


def parse_usage(text):
    vals = [int(m.group(1)) for m in _USAGE_LINE_RE.finditer(text or "")]
    return max(vals) if vals else None
