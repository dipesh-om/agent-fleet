"""Lane reasons: why a lane is idle (or stuck), and what happens next. One reason per lane, first match wins.

`classify(Facts)` is pure. The watchdog builds `Facts` from what it can see (pane flags, the process table, the
cap) and leaves the rest at its default, which never matches, so a detector without data stays silent. The pane is
parsed by the caller: only booleans reach this module, so no pane text can end up in lanes.json. Details hold fixed
words, numbers and a process name only: never a command line.
"""
import time
from collections import namedtuple
from dataclasses import dataclass, field

Reason = namedtuple("Reason", "code detail action owner escalate_after_min")

# precedence, first match wins (the order of the Task 13 table, with the three resource codes added)
ORDER = ("undelivered", "orphan_process", "mem_hog", "permission_blocked", "usage_limit", "hung_subagent", "cpu_hog",
         "context_full", "ci_failed", "waiting_human", "waiting_dependency", "waiting_ci", "waiting_review", "capped",
         "no_work", "unknown")

ACTIONS = {
    "working": "none",
    "undelivered": "press Enter once and re-check (watchdog)",
    "orphan_process": "reaper: stop it (TERM, KILL after 10 s) when the lane is idle and --reap is on; else alert",
    "mem_hog": "alert with the top process; if the lane is idle and it is a dev/test server, ask the lane to stop its stack",
    "permission_blocked": "never answer; write the exact command to needs-human.md",
    "usage_limit": "wait for the reset",
    "hung_subagent": "pool: tell the lane to stop it; manual: alert wb-watch",
    "cpu_hog": "alert; ask the lane what it runs; a stray watcher or test loop gets stopped",
    "context_full": "pool: ask for a handover, then /clear; manual: alert",
    "ci_failed": "pool: send the lane the failing check names; manual: alert",
    "waiting_human": "shown in Needs you with the recommendation",
    "waiting_dependency": "none: it unblocks on merge",
    "waiting_ci": "none; flag if no runner is online",
    "waiting_review": "pool: start a reviewer; manual: add to wb-watch's review list",
    "capped": "none: resumes when the cap rises",
    "no_work": "pool: claim the next ready task; manual: alert wb-watch with the top 3 ready tasks",
    "unknown": "ask the lane one line: What are you waiting on? Reply in one line.",
}
OWNERS = {"working": "none", "undelivered": "wb-watch", "orphan_process": "wb-watch", "mem_hog": "wb-watch",
          "permission_blocked": "human", "usage_limit": "none", "hung_subagent": "wb-watch", "cpu_hog": "wb-watch",
          "context_full": "wb-watch", "ci_failed": "lane", "waiting_human": "human", "waiting_dependency": "none",
          "waiting_ci": "wb-watch", "waiting_review": "wb-watch", "capped": "none", "no_work": "wb-watch",
          "unknown": "wb-watch"}
# minutes after which the reason escalates; 0 = at once; None = never
ESCALATE = {"working": None, "undelivered": 10, "orphan_process": None, "mem_hog": 15, "permission_blocked": 0,
            "usage_limit": None, "hung_subagent": 20, "cpu_hog": 30, "context_full": 15, "ci_failed": 30,
            "waiting_human": None, "waiting_dependency": None, "waiting_ci": 60, "waiting_review": 30,
            "capped": None, "no_work": 15, "unknown": 30}
# the Facts field each code reads (used by tests and docs)
DETECT_KEY = {"undelivered": "real_input", "orphan_process": "orphans", "mem_hog": "mem", "permission_blocked": "menu",
              "usage_limit": "usage_paused", "hung_subagent": "subagent_quiet_min", "cpu_hog": "cpu",
              "context_full": "context_full", "ci_failed": "pr", "waiting_human": "needs_human",
              "waiting_dependency": "task", "waiting_ci": "pr", "waiting_review": "pr", "capped": "cap_reached",
              "no_work": "work_known"}

MEM_HOG_MIB = 8 * 1024
MEM_GROWTH_MIB_H = 1024
MEM_SAMPLES = 3
CPU_HOG_PCT = 90
CPU_HOG_MIN = 30
HUNG_MIN = 20
BIG_ORPHAN_MIB = 4 * 1024
DETAIL_MAX = 80
ACTIONABLE_ORPHAN = ("would_reap", "reaped", "killed", "skip_lane_busy", "skip_lane_active", "skip_lane_unknown",
                     "skip_merged_listening")
MAX_GAP_S = 600


@dataclass
class Facts:
    lane: str
    status: str = "idle"                 # busy | idle | anything else (treated as not working)
    idle_s: int = 0
    real_input: bool = False             # non-dim text after the prompt
    menu: bool = False                   # a permission prompt or dialog is on screen
    denied_recent: bool = False          # a classifier denial in the recent transcript
    limit_message: bool = False
    usage_paused: bool = False
    context_full: bool = False
    subagent_quiet_min: int = None       # minutes of the longest subagent when the transcript is quiet
    pr: dict = None                      # number, checks ("pass"|"fail"|"pending"|"none"|None), reviewed_at_head
    task: dict = None                    # id, deps_open
    needs_human: bool = False
    cap_reached: bool = False
    work_known: bool = False             # True only when the caller really knows there is no PR, claim or todo
    orphans: list = field(default_factory=list)   # [{pid, rss_mib, code}]
    mem: dict = None                     # tree_mib, growth_mib_h, samples, top{name, rss_mib, age_h, dev_server}
    cpu: dict = None                     # name, pid, pct, minutes (the hottest process of the lane)


def _r(code, detail, escalate=...):
    return Reason(code, detail[:DETAIL_MAX], ACTIONS[code], OWNERS[code], ESCALATE[code] if escalate is ... else escalate)


def _orphans(f):
    return [o for o in f.orphans if isinstance(o, dict) and o.get("code") in ACTIONABLE_ORPHAN]


def _mem_hog(f):
    m = f.mem
    if not m:
        return False
    if (m.get("tree_mib") or 0) >= MEM_HOG_MIB:
        return True
    g = m.get("growth_mib_h")
    return g is not None and g >= MEM_GROWTH_MIB_H and (m.get("samples") or 0) >= MEM_SAMPLES


def classify(f):
    idle = f.status == "idle"
    if idle and f.real_input:
        return _r("undelivered", "text typed in the input box but not sent")
    orph = _orphans(f)
    if orph:
        top = max(o.get("rss_mib") or 0 for o in orph)
        return _r("orphan_process", f"{len(orph)} orphan process(es), largest {top} MiB",
                  0 if top >= BIG_ORPHAN_MIB else None)
    if _mem_hog(f):
        t = (f.mem.get("top") or {})
        return _r("mem_hog", f"{t.get('name', '?')} {t.get('rss_mib', 0)} MiB, tree {f.mem.get('tree_mib', 0)} MiB")
    if f.status == "busy":
        return _r("working", "")
    if f.menu or f.denied_recent:
        return _r("permission_blocked", "a permission prompt or denial is waiting for the human")
    if f.usage_paused or f.limit_message:
        return _r("usage_limit", "usage limit reached; waiting for the reset")
    if f.subagent_quiet_min is not None and f.subagent_quiet_min >= HUNG_MIN:
        return _r("hung_subagent", f"a subagent has run {f.subagent_quiet_min} min with no transcript growth")
    c = f.cpu
    if idle and c and c.get("pct", 0) >= CPU_HOG_PCT and c.get("minutes", 0) >= CPU_HOG_MIN:
        return _r("cpu_hog", f"{c.get('name', '?')} at {int(c['pct'])}% for {int(c['minutes'])} min")
    if f.context_full:
        return _r("context_full", "context nearly full")
    pr = f.pr or {}
    if pr.get("checks") == "fail":
        return _r("ci_failed", "a required check is failing on the PR")
    if f.needs_human:
        return _r("waiting_human", "an open needs-human entry names this lane")
    if (f.task or {}).get("deps_open"):
        return _r("waiting_dependency", "the task has an unmerged dependency")
    if pr.get("checks") == "pending":
        return _r("waiting_ci", "PR checks are queued or running")
    if pr.get("checks") == "pass" and pr.get("reviewed_at_head") is False:
        return _r("waiting_review", "PR is green with no review at its head")
    if f.cap_reached:
        return _r("capped", "busy lanes have reached the cap")
    if f.work_known and not f.pr and not f.task:
        return _r("no_work", "no PR, no claim and no todo row")
    return _r("unknown", "no known cause")


# ---- tracking (state is a dict the caller persists: {"lanes": {...}, "minutes": {day: {code: seconds}}}) ----

def _num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def sanitize(raw):
    raw = raw if isinstance(raw, dict) else {}
    lanes = {}
    for k, v in (raw.get("lanes") if isinstance(raw.get("lanes"), dict) else {}).items():
        if isinstance(v, dict) and isinstance(v.get("code"), str) and _num(v.get("since")) and _num(v.get("last")):
            lanes[str(k)] = {"code": v["code"], "since": v["since"], "last": v["last"], "escalated": v.get("escalated") is True}
    minutes = {}
    for d, v in (raw.get("minutes") if isinstance(raw.get("minutes"), dict) else {}).items():
        if isinstance(d, str) and isinstance(v, dict):
            minutes[d] = {c: s for c, s in v.items() if isinstance(c, str) and _num(s)}
    return {"lanes": lanes, "minutes": minutes}


def track(state, lane, reason, now):
    """Keep `since` per lane (reset when the code changes) and add the elapsed idle time to the day's seconds by
    code (at most 10 minutes per call, so a gap in runs does not inflate it)."""
    lanes = state.setdefault("lanes", {})
    mins = state.setdefault("minutes", {})
    rec = lanes.get(lane)
    if rec:
        if rec["code"] != "working":
            day = time.strftime("%Y-%m-%d", time.localtime(now))
            d = mins.setdefault(day, {})
            d[rec["code"]] = d.get(rec["code"], 0) + max(0, min(now - rec["last"], MAX_GAP_S))
        if rec["code"] != reason.code:
            rec = None
    if not rec:
        rec = lanes[lane] = {"code": reason.code, "since": now, "last": now, "escalated": False}
    rec["last"] = now
    return rec


def minutes_view(state):
    return {d: {c: int(s // 60) for c, s in v.items()} for d, v in (state.get("minutes") or {}).items()}


def due(state, lane, reason, now):
    """True once per episode when the reason has lasted its escalation time."""
    rec = (state.get("lanes") or {}).get(lane)
    n = reason.escalate_after_min
    if not rec or rec["code"] != reason.code or n is None or rec.get("escalated"):
        return False
    if now >= rec["since"] + n * 60:
        rec["escalated"] = True
        return True
    return False
