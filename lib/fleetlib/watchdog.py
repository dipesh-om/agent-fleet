"""fleet-watchdog: report on stuck lanes; the coordinator (wb-watch) acts.

It never answers dialogs, types text, clears, restarts or kills a lane. The one exception is the orphan reaper
(reaper.py): it signals a stray node/nest/next process only when started with `--reap` and the lane is idle.
The only key it ever sends to a lane is Enter, once, into an idle lane whose input box holds real (non-dim) text that has not moved for 2 minutes.
Everything outside the process (claude, tmux, nudge-tracks, the clock, the load) comes in through `Deps`,
so `run()` is testable without the real thing. `--dry-run` computes and prints; it writes nothing.

Files under COORD_DIR (default ~/coord): watchdog/state.json, watchdog/cap.json, watchdog/health.json, watchdog/reaper.log
(counts and lane names only), inbox/<HHMM>-watchdog.md, inbox/ALERT-coordinator.md, inbox/ALERT-delivery.md.
"""
import calendar
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time

from . import paths, reasons, reaper, say, tmux, transcript

COORD_WINDOW = "wb-watch"
COORD_CWD_NAMES = ("wb-watch", "watch")  # the coordinator's cwd folder is not its window name
INPUT_STABLE = 2 * 60        # real text unchanged this long, lane idle: Enter once
RECHECK_SECONDS = 5
IDLE_WORK_MIN = 15           # idle this long gets a line in the alert
COOLDOWN = 30 * 60           # same alert, same lane
SUB_MIN = 45                 # a subagent running this long (minutes) is a suspect
SUB_QUIET = 20 * 60          # ... when the transcript has not grown this long
COORD_BUSY = 40 * 60
NUDGE_GAP = 10 * 60
CTX_PCT = 10
CTX_TOKENS_K = 180
DESC_MAX = 80
KEEP_DAYS = 14
LOAD_HIGH, LOAD_LOW = 30, 22          # 5-minute load average
MEM_LOW_GIB, MEM_OK_GIB = 30, 40      # MemAvailable
ENTERED_FORGET_RUNS = 10              # a lane absent this many good runs in a row is gone for good
CAP_TOP = 16
CAP_MIN = 1

_SUB = re.compile(r"^\s*◯\s+(\S+)\s+(.+?)\s+((?:\d+[hms]\s+){0,2}\d+[hms])\s*(?:·|$)")
_DUR = re.compile(r"(\d+)([hms])")
_PCT = re.compile(r"(<)?\s*(\d+)%\s+until auto-compact")
_CLEAR = re.compile(r"/clear to save\s+([\d.]+)k tokens")
_PR = re.compile(r"\bPR #(\d+)")
_RULE_LINE = re.compile(r"^[─━═\-_]{10,}$")
_FOOTER_HINTS = ("⏵", "auto mode", "for shortcuts", "shift+tab", "bypass permissions", "accept edits", "plan mode",
                 "until auto-compact", "/clear to save", "esc to interrupt", "for agents")
_BELOW = re.compile(r"until auto-compact|/clear to save|^\s*[●◯]")
_WINDOW_OK = re.compile(r"^[^:=\s.][^:\s.]*$")  # same idea as tmux._TARGET_RE for the window part
GH_TIMEOUT = 20
GIT_TIMEOUT = 5
TMUX_TIMEOUT = 10
CAP_KEYS = ("cap", "load5", "mem_available_gib", "since")
NUDGE_TIMEOUT = 90
AGENT_MISSES = 2
SAMPLE_GAP = 120              # seconds between memory/cpu samples that count
GUARD_MEM_LOW, GUARD_MEM_OK = 15, 18      # GiB MemAvailable: enter / leave the box guard
GUARD_SWAP_HIGH, GUARD_SWAP_OK = 80, 70   # percent swap used: enter / leave
CPU_RECENT_TOOL = 5 * 60      # transcript grew this recently: a tool call is running
MEM_SAMPLE_KEEP = 3
CPU_SAMPLE_MAX = 300
OWN_ALERT = "orphan_process"  # its own alert already went out; the escalation at once adds nothing
try:
    CLK_TCK = os.sysconf("SC_CLK_TCK")
except (ValueError, OSError):
    CLK_TCK = 100
_LIMIT = re.compile(r"(usage|rate|5-hour|weekly|session) limit (reached|hit)|limit reached", re.I)
ORPHAN_REALERT = 6 * 3600     # the same orphan, same outcome: alert again after this
REAPER_LOG_LINES = 2000
LANE_QUIET = 10 * 60          # no transcript growth this long before any signal


MEM_SPAN_MIN = 1200          # growth needs the first and last of three samples at least 20 min apart
MEM_STALE = 900              # a series whose newest sample is older than this is dropped
BIG_ORPHAN_MIB = 4096
GUARD_REALERT = 3600
_NAME_BAD = re.compile(r"[^A-Za-z0-9._+-]")


def _name(comm):
    """A process name safe to print: [A-Za-z0-9._+-], at most 15 characters."""
    return _NAME_BAD.sub("", str(comm))[:15] or "?"


class Deps:
    """Everything outside the process. Tests pass fakes; `real_deps()` passes the real thing."""

    def __init__(self, agents, windows, capture, press_enter, nudge, load5, mem_gib, transcript_mtime, sleep, clock,
                 procs=None, read_proc=None, listening=None, kill=None, pr_merged=None, manager_pids=None, uid=None,
                 protected_path=None, handle=None, guard=None, swap_used_pct=None):
        self.agents, self.windows, self.capture, self.press_enter = agents, windows, capture, press_enter
        self.nudge, self.load5, self.mem_gib = nudge, load5, mem_gib
        self.transcript_mtime, self.sleep, self.clock = transcript_mtime, sleep, clock
        # the reaper's world; all None (the default) means the reaper does not run
        self.procs, self.read_proc, self.listening, self.kill = procs, read_proc, listening, kill
        self.pr_merged, self.manager_pids, self.uid, self.protected_path = pr_merged, manager_pids, uid, protected_path
        self.handle, self.guard, self.swap_used_pct = handle, guard, swap_used_pct


# ---- reading a pane ----

class Pane:
    def __init__(self, raw):
        self.plain = say._ANSI.sub("", raw)
        self.lines = self.plain.splitlines()
        raws = raw.splitlines()
        idx = [i for i, l in enumerate(self.lines) if l.strip().startswith("❯")]
        self.idx = idx[-1] if idx else None
        self.text = ""
        self.dim = False
        if self.idx is not None:
            after = self.lines[self.idx].lstrip()[1:]
            self.text = after.strip()
            self.dim = self.idx < len(raws) and say._dim_text(raws[self.idx])
        tail = "\n".join(self.lines[-15:]).lower()
        self.menu = self.idx is not None and (say._is_menu(self.lines, self.idx) or say._known_dialog(self.plain)
                                              or "do you want" in tail)
        self.busy = tmux.is_busy(self.plain.rstrip())
        self.recognised = self.idx is not None and self._box_ok()
        m = _PR.findall("\n".join(self.lines[self.idx + 1:] if self.idx is not None else self.lines[-6:]))
        self.pr = m[-1] if m else None
        self.subagents = parse_subagents(self.plain)
        self.context_full = _context_full(self.plain)

    def _box_ok(self):
        """The prompt line sits between two rules, the footer line is next, and only subagent rows follow.

        Anything else (a dialog drawn below a `❯` line, a prompt far up the screen) is not a box we know."""
        i, n = self.idx, len(self.lines)
        if i < 1 or i + 1 >= n or not (_RULE_LINE.match(self.lines[i - 1].strip()) and _RULE_LINE.match(self.lines[i + 1].strip())):
            return False
        below = [l for l in self.lines[i + 2:] if l.strip()]
        if not below or not any(h in below[0].lower() for h in _FOOTER_HINTS):
            return False
        return len(below) <= 20 and all(_BELOW.search(l) or "tokens" in l for l in below[1:])

    @property
    def real_input(self):
        return self.recognised and bool(self.text) and not self.dim


def parse_pane(raw):
    return Pane(raw)


def _minutes(dur):
    mult = {"h": 60, "m": 1, "s": 0}
    return sum(int(n) * mult[u] for n, u in _DUR.findall(dur))


def parse_subagents(plain):
    """[(agent, description (<= 80 chars), minutes)] for the `◯ agent  description  1h 1m 19s · ...` rows."""
    out = []
    for line in plain.splitlines():
        m = _SUB.match(line)
        if m:
            out.append((m.group(1), m.group(2).strip()[:DESC_MAX], _minutes(m.group(3))))
    return out


def _context_full(plain):
    for m in _PCT.finditer(plain):
        if m.group(1) or int(m.group(2)) < CTX_PCT:
            return True
    return any(float(m.group(1)) >= CTX_TOKENS_K for m in _CLEAR.finditer(plain) if m.group(1).replace(".", "", 1).isdigit())


# ---- lane cap ----

def cap_from(load5, mem_gib):
    """1, 2 or 3 lanes. Unreadable load or memory is 1: when we cannot see, be careful."""
    if not _num(load5) or not _num(mem_gib):
        return 1
    if load5 > LOAD_HIGH or mem_gib < MEM_LOW_GIB:
        return 1
    if load5 < LOAD_LOW and mem_gib >= MEM_OK_GIB:
        return 3
    return 2


def step_cap(prev, load5, mem_gib, now):
    """Lower at once; raise only after 2 consecutive readings that agree on a higher target (to the lower of
    the two). With no usable previous state the cap is 1 and that first reading does not count towards a raise."""
    target = cap_from(load5, mem_gib)
    seen = {"load5": round(load5, 2) if _num(load5) else None,
            "mem_available_gib": round(mem_gib, 2) if _num(mem_gib) else None}
    if not prev:
        return {"cap": 1, **seen, "since": now, "pending": None, "pending_runs": 0}
    cap = prev["cap"]
    pending, runs = prev.get("pending"), prev.get("pending_runs", 0)
    since = prev["since"]
    if target < cap:
        cap, since, pending, runs = target, now, None, 0
    elif target > cap:
        pending = target if pending is None else min(pending, target)
        runs += 1
        if runs >= 2:
            cap, since, pending, runs = pending, now, None, 0
    else:
        pending, runs = None, 0
    return {"cap": cap, **seen, "since": since, "pending": pending, "pending_runs": runs}


# ---- files ----

def _num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _dict(x):
    return x if isinstance(x, dict) else {}


def _sanitize(raw):
    """A state dict of the right shape whatever the file held: each bad field falls back to its default."""
    raw = _dict(raw)
    lanes = {}
    for name, v in _dict(raw.get("lanes")).items():
        v = _dict(v)
        st = {k: v[k] for k in ("idle_since", "busy_since", "counted_to") if _num(v.get(k))}
        inp = _dict(v.get("input"))
        if isinstance(inp.get("h"), str) and _num(inp.get("since")):
            st["input"] = {"h": inp["h"], "since": inp["since"]}
        st["alerts"] = {k: t for k, t in _dict(v.get("alerts")).items() if _num(t)}
        if v.get("idle_alerted") is True:
            st["idle_alerted"] = True
        lanes[str(name)] = st
    out = {"lanes": lanes}
    c = _dict(raw.get("cap"))
    if c.get("cap") in (1, 2, 3) and _num(c.get("since")):
        out["cap"] = {"cap": c["cap"], "load5": c["load5"] if _num(c.get("load5")) else None,
                      "mem_available_gib": c["mem_available_gib"] if _num(c.get("mem_available_gib")) else None,
                      "since": c["since"],
                      "pending": c["pending"] if c.get("pending") in (1, 2, 3) else None,
                      "pending_runs": c["pending_runs"] if isinstance(c.get("pending_runs"), int) else 0}
    out["idle_with_work_min"] = {d: {l: m for l, m in _dict(v).items() if _num(m)}
                                 for d, v in _dict(raw.get("idle_with_work_min")).items() if isinstance(d, str)}
    pf = raw.get("pending_files")
    out["pending_files"] = [x for x in pf if isinstance(x, str)] if isinstance(pf, list) else []
    out["last_nudge"] = raw["last_nudge"] if _num(raw.get("last_nudge")) else None
    for k in ("delivery_failures", "agent_misses"):
        out[k] = raw[k] if isinstance(raw.get(k), int) and not isinstance(raw.get(k), bool) else 0
    out["entered"] = {str(k): {"h": e["h"], "missing": e["missing"] if isinstance(e.get("missing"), int) else 0}
                      for k, e in ((k, _dict(e)) for k, e in _dict(raw.get("entered")).items()) if isinstance(e.get("h"), str)}
    out["reasons"] = reasons.sanitize(raw.get("reasons"))
    out["mem_samples"] = {str(l): [[t, m] for t, m in v if _num(t) and _num(m)][-MEM_SAMPLE_KEEP:]
                          for l, v in _dict(raw.get("mem_samples")).items()
                          if isinstance(v, list) and all(isinstance(x, list) and len(x) == 2 for x in v)}
    out["cpu_samples"] = {str(l): {str(k): {"t": e["t"], "ticks": e["ticks"], "hot": e["hot"] if _num(e.get("hot")) else None,
                                            "pct": e["pct"] if _num(e.get("pct")) else 0}
                                   for k, e in ((k, _dict(e)) for k, e in _dict(v).items())
                                   if _num(e.get("t")) and _num(e.get("ticks"))}
                          for l, v in _dict(raw.get("cpu_samples")).items()}
    g = _dict(raw.get("guard"))
    out["guard"] = {"active": g.get("active") is True, "since": g["since"] if _num(g.get("since")) else None,
                    "alerted": g["alerted"] if _num(g.get("alerted")) else None}
    out["orphan_alerts"] = {k: t for k, t in _dict(raw.get("orphan_alerts")).items() if isinstance(k, str) and _num(t)}
    out["meta_alerts"] = {k: t for k, t in _dict(raw.get("meta_alerts")).items() if _num(t)}
    la = raw.get("last_alerts")
    out["last_alerts"] = [x for x in la if isinstance(x, str)] if isinstance(la, list) else []
    return out


def _read_state(path):
    try:
        with open(path) as f:
            return _sanitize(json.load(f))
    except (OSError, ValueError):
        return _sanitize({})


def _write(path, text):
    """Unique temp file in the same directory, fsync, then rename: a reader sees the old or the new file."""
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix="." + os.path.basename(path) + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _wd(coord, name):
    return os.path.join(coord, "watchdog", name)


def last_alerts(coord):
    """The alert lines of the most recent run."""
    return list(_read_state(_wd(coord, "state.json"))["last_alerts"])


# ---- the run ----

def _digest(text):
    return hashlib.sha1(text.encode()).hexdigest()[:12]


def _map_windows(windows, agents):
    """(window -> agent record, duplicate folder names). Matched by worktree folder name; the coordinator
    by its known folder names. A folder shared by several agents prefers a non-idle one."""
    out, dups = {}, []
    for w in windows:
        names = COORD_CWD_NAMES if w == COORD_WINDOW else (w,)
        hits = [a for a in agents if os.path.basename(str(a.get("cwd") or "").rstrip("/")) in names]
        if len(hits) > 1:
            dups.append(w)
        if hits:
            out[w] = next((a for a in hits if a.get("status") != "idle"), hits[0])
    return out, dups


class _Run:
    def __init__(self, coord, deps, dry):
        self.coord, self.deps, self.dry = coord, deps, dry
        self.now = deps.clock()
        self.state = _read_state(_wd(coord, "state.json"))
        self.lanes = self.state["lanes"]
        self.alerts, self.enters, self.would, self.health_lanes = [], [], [], {}
        self.coord_alert = None
        self.lane_errors = 0
        self.lane_pr = {}
        self.panes, self.sub_quiet = {}, {}
        self.procs, self.lane_pids, self.lane_rss = None, {}, {}
        self.mem_facts, self.cpu_facts, self.orphans_by_lane = {}, {}, {}
        self.lanes_out, self.cap_out = [], None
        self.lanes_known = False
        self.reaper_counts = None
        self.reaper_log = []

    def alert(self, lane, kind, text, key=None):
        """Queue an alert unless the same one went out within the cooldown."""
        seen = self.state["meta_alerts"] if lane == "watchdog" else self.lanes.setdefault(lane, {}).setdefault("alerts", {})
        k = key or kind
        if self.now - seen.get(k, -COOLDOWN - 1) >= COOLDOWN:
            seen[k] = self.now
            self.alerts.append({"lane": lane, "kind": kind, "text": text})
            return True
        return False

    def track_state(self, lane, status):
        st = self.lanes.setdefault(lane, {})
        if status == "idle":
            st.setdefault("idle_since", self.now)
            st.pop("busy_since", None)
        else:
            st.pop("idle_since", None)
            st.pop("counted_to", None)
            st.pop("idle_alerted", None)
            st.setdefault("busy_since", self.now)
        idle_min = int((self.now - st["idle_since"]) // 60) if "idle_since" in st else 0
        self.health_lanes[lane] = {"state": status, "idle_min": idle_min}
        return st, idle_min

    def undelivered(self, lane, st, pane, raw_again):
        """Rule 2/7. Enter once for real text that sat unchanged; re-check; alert when it is still there."""
        entered = self.state["entered"]
        ent = entered.get(lane)
        if pane.recognised and not pane.menu and not pane.busy:
            # The marker lives until the box is seen empty or holding other text; a dialog or a
            # vanished lane does not reset it, so the same stuck text never gets a second Enter.
            if not pane.real_input or (ent and ent["h"] != _digest(pane.text)):
                entered.pop(lane, None)
                ent = None
        if not pane.real_input or pane.menu or pane.busy:
            st.pop("input", None)
            return
        h = _digest(pane.text)
        inp = st.get("input")
        if not inp or inp.get("h") != h:
            st["input"] = {"h": h, "since": self.now}
            return
        if ent or self.now - inp["since"] < INPUT_STABLE:
            return
        if self.dry:
            self.would.append(f"{lane}: would press Enter (input unchanged {int((self.now - inp['since']) // 60)} min)")
            return
        now_pane = parse_pane(raw_again(lane))  # look again right before the key: it may have changed
        if not now_pane.real_input or now_pane.menu or now_pane.busy or _digest(now_pane.text) != h:
            st.pop("input", None)
            return
        entered[lane] = {"h": h, "missing": 0}  # recorded before the key, so a crash later never presses twice
        self.deps.press_enter(lane)
        self.deps.sleep(RECHECK_SECONDS)
        after = parse_pane(raw_again(lane))
        if after.recognised and not after.menu and after.real_input:
            self.enters.append({"lane": lane, "result": "still-there"})
            self.alert(lane, "undelivered", f"lane {lane}: input typed but undelivered (Enter pressed, text still in the box)")
        else:
            self.enters.append({"lane": lane, "result": "delivered"})
            st.pop("input", None)
            entered.pop(lane, None)

    def lane(self, name, agent, raw_again):
        status = agent.get("status") or "unknown"
        coordinator = name == COORD_WINDOW
        st, idle_min = self.track_state(name, status)
        pane = parse_pane(raw_again(name))
        self.lane_pr[name] = pane.pr
        self.panes[name] = pane
        if status == "idle":
            self.undelivered(name, st, pane, raw_again)
        else:
            st.pop("input", None)
            self.state["entered"].pop(name, None)
        if coordinator:
            busy_min = (self.now - st["busy_since"]) // 60 if "busy_since" in st else 0
            mt = self.deps.transcript_mtime(agent.get("cwd"))
            if status != "idle" and busy_min * 60 >= COORD_BUSY and mt is not None and self.now - mt >= COORD_BUSY:
                if self.alert(name, "coordinator-stuck", f"coordinator: busy {int(busy_min)} min with no transcript growth"):
                    self.coord_alert = self.alerts.pop()["text"]
            return
        if status == "idle" and idle_min >= IDLE_WORK_MIN:
            pr = f"PR #{pane.pr}" if pane.pr else "no PR in footer"
            if not st.get("idle_alerted"):  # once per idle episode, not every cooldown
                st["idle_alerted"] = True
                self.alerts.append({"lane": name, "kind": "idle", "text": f"lane {name}: idle {idle_min} min (last {pr})"})
            counted = st.get("counted_to", st["idle_since"])
            add = int((self.now - counted) // 60)
            if add > 0:
                day = time.strftime("%Y-%m-%d", time.localtime(self.now))
                d = self.state["idle_with_work_min"].setdefault(day, {})
                d[name] = d.get(name, 0) + add
                st["counted_to"] = self.now
        if status == "idle" and pane.context_full:
            self.alert(name, "context", f"lane {name}: context nearly full; ask for a handover then /clear")
        long_rows = [mins for _agent, _desc, mins in pane.subagents if mins >= reasons.HUNG_MIN]
        if long_rows:
            mt0 = self.deps.transcript_mtime(agent.get("cwd"))
            if mt0 and self.now - mt0 >= SUB_QUIET:
                self.sub_quiet[name] = max(long_rows)
        hung = [mins for _agent, _desc, mins in pane.subagents if mins >= SUB_MIN]
        if hung:  # lane name, a fixed code and a count only: never the description
            mt = self.deps.transcript_mtime(agent.get("cwd")) or 0
            if mt and self.now - mt >= SUB_QUIET:
                self.alert(name, "hung", f"lane {name}: subagent hung ({max(hung)}m, transcript quiet)")


    def orphans(self, deps, windows, mapped, reap, dups, agents):
        """Rule 9: stray node/nest/next processes in lane worktrees. Alert always; signal only with `reap`, when
        the lane is idle and quiet and the process is re-verified. Counts and codes only leave this method."""
        if deps.procs is None or not mapped:
            return
        lanes = {w: str(a["cwd"]) for w, a in mapped.items()
                 if w != COORD_WINDOW and isinstance(a.get("cwd"), str) and a["cwd"].startswith("/")}
        if not lanes:
            return
        try:
            procs = self.procs
            if procs is None:
                return
            managers = set(_safe_call(deps.manager_pids) or ())
            uid = deps.uid if deps.uid is not None else os.getuid()
            protected = reaper.read_protected(deps.protected_path)
        except Exception:
            return
        ambiguous = _ambiguous_lanes(lanes, set(dups))
        agent_pids = {a["pid"] for a in agents if isinstance(a.get("pid"), int) and not isinstance(a.get("pid"), bool)}

        def status_of(agents_map, lane):
            a = agents_map.get(lane)
            s = a.get("status") if a else None
            return True if s == "idle" else False if s == "busy" else None
        idle_cache, pr_cache = {}, {}

        def idle_cached(lane):  # once per lane per run
            if lane not in idle_cache:
                idle_cache[lane] = status_of(mapped, lane)
            return idle_cache[lane]

        def idle_fresh(lane):  # asked again right before KILL
            got = _agent_list(deps)
            return None if got is None else status_of(_map_windows(windows, got)[0], lane)

        def quiet(lane):
            mt = deps.transcript_mtime(lanes[lane])
            return None if mt is None else deps.clock() - mt >= LANE_QUIET

        def pr_merged(lane):  # gh once per lane per run, not per process
            if lane not in pr_cache:
                pr = self.lane_pr.get(lane)
                pr_cache[lane] = deps.pr_merged(lane, pr, lanes[lane]) if pr and deps.pr_merged else None
            return pr_cache[lane]

        def listen(pid):
            return deps.listening(pid) if deps.listening else None
        found = reaper.find_orphans(procs, self.now, lanes=lanes, manager_pids=managers, uid=uid, listening=listen,
                                    lane_idle=idle_cached, pr_merged=pr_merged, protected=protected, lane_quiet=quiet,
                                    agent_pids=agent_pids, ambiguous=ambiguous)
        enabled = bool(reap and not self.dry and deps.kill and deps.read_proc and deps.procs)
        res = reaper.act(found, enabled=enabled, read_proc=deps.read_proc or (lambda pid: None), table=deps.procs,
                         protected=lambda: reaper.read_protected(deps.protected_path), agent_pids=agent_pids,
                         listening=listen, lane_idle=idle_cached, lane_idle_fresh=idle_fresh, lane_quiet=quiet,
                         kill=deps.kill or (lambda pid, sig: None), sleep=deps.sleep, manager_pids=managers, uid=uid,
                         handle=deps.handle, guard=deps.guard or reaper.default_guard)
        skipped, texts = {}, []
        for o in found:
            code = res[o.pid]
            if o.rss_mib >= BIG_ORPHAN_MIB and code in reasons.ACTIONABLE_ORPHAN:
                self.alert(o.lane, "orphan_big", f"lane {o.lane}: orphan_process largest orphan >= 4 GiB "
                           f"({o.kind} pid {o.pid} {o.rss_mib} MiB age {int(o.age_s // 3600)}h)",
                           key=f"orphan_big:{o.pid}:{o.start_ticks}")
            self.orphans_by_lane.setdefault(o.lane, []).append({"pid": o.pid, "rss_mib": o.rss_mib, "code": code})
            if code.startswith("skip_"):
                skipped[code[5:]] = skipped.get(code[5:], 0) + 1
            if self.dry:
                texts.append((o, code))
                continue
            key = f"{o.pid}:{o.start_ticks}:{code}"
            seen = self.state["orphan_alerts"]
            acted = code in ("reaped", "killed")
            if acted or self.now - seen.get(key, -ORPHAN_REALERT - 1) >= ORPHAN_REALERT:
                seen[key] = self.now
                texts.append((o, code))
                self.reaper_log.append(reaper.log_line(o, code, self.now))
        self.state["orphan_alerts"] = {k: t for k, t in self.state["orphan_alerts"].items() if self.now - t < 86400}
        self.reaper_counts = {"orphans_found": len(found), "reaped": sum(c in ("reaped", "killed") for c in res.values()),
                              "skipped": skipped, "enabled": enabled}
        if not self.dry:  # the record of what was done, before anything else can go wrong
            try:
                _write(_wd(self.coord, "state.json"), json.dumps(self.state, indent=1))
                _append_log(self)
            except OSError:
                pass
        for o, code in texts:
            text = reaper.describe(o, code)
            if self.dry:
                self.would.append(text)
            else:
                self.alerts.append({"lane": o.lane, "kind": "orphan", "text": text})

    def sample(self, deps, mapped, agents):
        """Read the process table once: per-lane RAM (the lane agent's tree plus processes whose cwd is in the
        lane's worktree), memory and CPU samples, and the mem_hog / cpu_hog alerts. Numbers and names only."""
        if deps.procs is None or not mapped:
            return
        try:
            procs = deps.procs()
        except Exception:
            return
        self.procs = procs
        lanes = {w: str(a["cwd"]) for w, a in mapped.items()
                 if w != COORD_WINDOW and isinstance(a.get("cwd"), str) and a["cwd"].startswith("/")}
        kids = reaper._children_map(procs)
        owner = {}
        for w in lanes:
            pid = mapped[w].get("pid")
            if reaper._valid_pid(pid) and pid in procs:
                for q in [pid] + reaper._descendants(pid, kids, procs):
                    owner.setdefault(q, w)
        for q, p in procs.items():
            if q not in owner and q > 1:
                w = reaper._lane_of(p.cwd, lanes)
                if w:
                    owner[q] = w
        members = {w: [procs[q] for q, l in owner.items() if l == w] for w in lanes}
        ms = self.state["mem_samples"]
        for w, plist in members.items():
            try:
                self.lane_rss[w] = sum(p.rss_kib for p in plist) // 1024
            except Exception:
                self.lane_errors += 1
                continue
            try:
                self._mem(deps, w, plist, mapped[w], ms)
            except Exception:
                self.lane_errors += 1
            try:
                self._cpu(deps, w, plist, mapped[w])
            except Exception:
                self.lane_errors += 1

    def _mem(self, deps, lane, plist, agent, ms):
        if not plist:
            ms.pop(lane, None)
            return
        tree = self.lane_rss[lane]
        top = max(plist, key=lambda p: p.rss_kib)
        kind = reaper._kind(top.comm) is not None
        dev = bool(kind and _safe_call(lambda: deps.listening(top.pid)) is True)
        samples = ms.setdefault(lane, [])
        if samples and (self.now < samples[-1][0] or self.now - samples[-1][0] > MEM_STALE):
            samples.clear()                       # a future timestamp, or a series gone stale
        if not samples or self.now - samples[-1][0] >= SAMPLE_GAP:
            samples.append([self.now, tree])
            del samples[:-MEM_SAMPLE_KEEP]
        growth = None
        if len(samples) == MEM_SAMPLE_KEEP and samples[0][1] < samples[1][1] < samples[2][1]:
            span = samples[2][0] - samples[0][0]
            gained = samples[2][1] - samples[0][1]
            if span >= MEM_SPAN_MIN and gained >= reasons.MEM_GROWTH_MIB_H:
                growth = gained / (span / 3600)
        m = {"tree_mib": tree, "growth_mib_h": growth, "samples": len(samples),
             "top": {"name": _name(top.comm), "rss_mib": top.rss_kib // 1024, "age_h": int(max(0, self.now - top.start) // 3600),
                     "dev_server": dev}}
        if not reasons._mem_hog(reasons.Facts(lane=lane, mem=m)):
            return
        self.mem_facts[lane] = m
        t = m["top"]
        text = f"lane {lane}: mem_hog tree {tree} MiB, top {t['name']} {t['rss_mib']} MiB age {t['age_h']}h"
        if growth is not None and growth >= reasons.MEM_GROWTH_MIB_H and tree < reasons.MEM_HOG_MIB:
            text += f" (growing about {int(growth)} MiB/h)"
        if agent.get("status") == "idle" and dev:
            text += " (lane idle, dev/test server: ask the lane to stop its stack)"
        self.alert(lane, "mem_hog", text)

    def _cpu(self, deps, lane, plist, agent):
        samples = self.state["cpu_samples"].setdefault(lane, {})
        seen, best = set(), None
        mt = deps.transcript_mtime(agent.get("cwd")) if agent.get("status") == "idle" else None
        quiet = mt is not None and self.now - mt >= CPU_RECENT_TOOL     # idle and no tool call lately
        for p in plist[:CPU_SAMPLE_MAX]:
            key = f"{p.pid}:{p.start_ticks}"
            seen.add(key)
            prev = samples.get(key)
            ticks = getattr(p, "cpu_ticks", 0) or 0
            if not prev:
                samples[key] = {"t": self.now, "ticks": ticks, "hot": None, "pct": 0}
                continue
            dt = self.now - prev["t"]
            if dt < 30:
                continue
            pct = max(0, ticks - prev["ticks"]) / CLK_TCK / dt * 100
            hot = (prev["hot"] if prev["hot"] is not None else prev["t"]) if (quiet and pct >= reasons.CPU_HOG_PCT) else None
            samples[key] = {"t": self.now, "ticks": ticks, "hot": hot, "pct": pct}
            if hot is not None and (best is None or hot < best[0]):
                best = (hot, p, pct)
        for k in list(samples):
            if k not in seen:
                del samples[k]
        if best is None or not quiet:
            return
        hot, p, pct = best
        minutes = int((self.now - hot) // 60)
        self.cpu_facts[lane] = {"name": _name(p.comm), "pid": p.pid, "pct": pct, "minutes": minutes}
        if pct >= reasons.CPU_HOG_PCT and minutes >= reasons.CPU_HOG_MIN:
            self.alert(lane, "cpu_hog", f"lane {lane}: cpu_hog {_name(p.comm)} pid {p.pid} at {int(pct)}% for {minutes} min "
                                        "while idle; ask the lane what it runs")

    def box_guard(self, cap, mem, swap):
        """Memory/swap guard with hysteresis. Returns the cap to publish: one step lower (min 1) while active."""
        g = self.state["guard"]
        trigger = (mem is not None and mem < GUARD_MEM_LOW) or (swap is not None and swap > GUARD_SWAP_HIGH)
        recovered = mem is not None and mem >= GUARD_MEM_OK and (swap is None or swap < GUARD_SWAP_OK)
        if not g["active"] and trigger:
            g["active"], g["since"] = True, self.now
            top = sorted(self.lane_rss.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
            lanes = "; top lanes by RAM: " + ", ".join(f"{l} {m} MiB" for l, m in top if m > 0) if any(m > 0 for _l, m in top) else ""
            mem_txt = f"{mem:.1f} GiB" if mem is not None else "unknown"
            swap_txt = f"{int(swap)}%" if swap is not None else "unknown"
            self.alert("watchdog", "boxguard", f"watchdog: box under memory pressure (MemAvailable {mem_txt}, swap used {swap_txt}){lanes}; cap lowered one step")
            g["alerted"] = self.now
        elif g["active"] and recovered:
            g["active"], g["since"], g["alerted"] = False, None, None
        elif g["active"] and self.now - (g.get("alerted") or g.get("since") or self.now) >= GUARD_REALERT:
            g["alerted"] = self.now
            self.alert("watchdog", "boxguard", f"watchdog: box still under memory pressure (MemAvailable "
                       f"{'unknown' if mem is None else format(mem, '.1f') + ' GiB'}, swap used "
                       f"{'unknown' if swap is None else str(int(swap)) + '%'}); cap stays lowered", key="boxguard_again")
        out = dict(cap)
        if g["active"]:
            out["cap"] = max(CAP_MIN, cap["cap"] - 1)
        return out

    def reason_stage(self, mapped):
        """Classify every lane (first match wins), track it, build lanes.json rows and the escalation alerts."""
        busy = sum(1 for w, a in mapped.items() if w != COORD_WINDOW and a.get("status") == "busy")
        cap = self.cap_out["cap"] if self.cap_out else CAP_MIN
        rs = self.state["reasons"]
        for w, a in sorted(mapped.items()):
            try:
                self._reason_lane(w, a, busy, cap, rs)
            except Exception:
                self.lane_errors += 1
        for w in list(rs["lanes"]):
            if w not in mapped:
                del rs["lanes"][w]

    def _reason_lane(self, w, a, busy, cap, rs):
            pane = self.panes.get(w)
            if w == COORD_WINDOW or pane is None:
                return
            status = a.get("status") or "unknown"
            st = self.lanes.get(w, {})
            idle_s = int(self.now - st["idle_since"]) if "idle_since" in st else 0
            tail = "\n".join(pane.lines[-15:])
            f = reasons.Facts(
                lane=w, status=status, idle_s=idle_s, real_input=bool(pane.real_input and not pane.menu), menu=pane.menu,
                limit_message=bool(_LIMIT.search(tail)), context_full=pane.context_full,
                subagent_quiet_min=self.sub_quiet.get(w), pr={"number": int(pane.pr)} if pane.pr else None,
                cap_reached=status == "idle" and busy >= cap, orphans=self.orphans_by_lane.get(w, []),
                mem=self.mem_facts.get(w), cpu=self.cpu_facts.get(w))
            reason = reasons.classify(f)
            rec = reasons.track(rs, w, reason, self.now)
            n = reason.escalate_after_min
            self.lanes_out.append({"lane": w, "status": status, "code": reason.code, "detail": reason.detail,
                                   "since": rec["since"], "action": reason.action, "owner": reason.owner,
                                   "escalate_at": rec["since"] + n * 60 if n is not None else None})
            if reasons.due(rs, w, reason, self.now) and not (n == 0 and reason.code == OWN_ALERT):
                mins = int((self.now - rec["since"]) // 60)
                self.alert(w, "reason:" + reason.code, f"lane {w}: {reason.code} for {mins} min (owner {reason.owner})",
                           key="reason:" + reason.code)


def _ambiguous_lanes(lanes, dups):
    """Lanes whose root cannot be trusted as one lane's own worktree: a duplicate folder name, a root that is
    neither under a `worktrees` directory nor has a .git of its own, or one that contains (or equals) another lane."""
    out = set(d for d in dups if d in lanes)
    for name, root in lanes.items():
        if "/worktrees/" not in root + "/" and not os.path.exists(os.path.join(root, ".git")):
            out.add(name)
        if any(o != name and (root == r or r.startswith(root.rstrip("/") + "/")) for o, r in lanes.items()):
            out.add(name)
    return out


def _safe_call(fn):
    try:
        return fn() if fn else None
    except Exception:
        return None


def _reading(fn):
    try:
        v = fn()
    except Exception:
        return None
    return v if _num(v) else None


def _agent_list(deps):
    """The agents as a list of dicts, or None when claude failed or said nothing."""
    try:
        got = deps.agents()
    except Exception:
        return None
    got = [a for a in got if isinstance(a, dict)] if isinstance(got, list) else []
    return got or None


def run(coord, deps, dry_run=False, reap=False):
    r = _Run(coord, deps, dry_run)
    windows = [w for w in deps.windows() if isinstance(w, str)]
    agents = _agent_list(deps)
    mapped, dups, error = {}, [], None
    if agents is None:
        r.state["agent_misses"] += 1
        error = "claude agents --json failed or returned nothing"
        if r.state["agent_misses"] >= AGENT_MISSES:
            r.lanes.clear()
            r.alert("watchdog", "agents", f"watchdog: claude agents --json failed or was empty {r.state['agent_misses']} runs in a row")
    else:
        r.state["agent_misses"] = 0
        mapped, dups = _map_windows(windows, agents)
        for w in dups:
            r.alert("watchdog", "dup", f"watchdog: duplicate worktree folder '{w}' (several agents); using one", key="dup:" + w)
        if not mapped:
            r.alert("watchdog", "nolanes", f"watchdog: no lane mapped to a tmux window ({len(windows)} windows, {len(agents)} agents)")
        for w, a in mapped.items():
            try:
                r.lane(w, a, deps.capture)
            except Exception:
                r.lane_errors += 1
        try:
            r.sample(deps, mapped, agents)
        except Exception:
            r.lane_errors += 1
        try:
            r.orphans(deps, windows, mapped, reap, dups, agents)
        except Exception:
            r.lane_errors += 1
        for name, e in list(r.state["entered"].items()):  # a lane gone for good loses its Enter marker
            e["missing"] = 0 if name in mapped else e["missing"] + 1
            if e["missing"] >= ENTERED_FORGET_RUNS:
                del r.state["entered"][name]
        for name in list(r.lanes):  # forget lanes that are gone
            if name not in mapped:
                del r.lanes[name]
    cap = step_cap(r.state.get("cap"), _reading(deps.load5), _reading(deps.mem_gib), r.now)
    r.state["cap"] = cap
    try:
        r.cap_out = r.box_guard(cap, _reading(deps.mem_gib), _reading(deps.swap_used_pct) if deps.swap_used_pct else None)
    except Exception:
        r.lane_errors += 1
        r.cap_out = dict(cap)
    if agents is not None:               # with no agent list the lanes are unknown: keep samples, reasons, lanes.json
        r.lanes_known = True
        try:
            r.reason_stage(mapped)
        except Exception:
            r.lane_errors += 1
        for key in ("mem_samples", "cpu_samples"):
            r.state[key] = {k: v for k, v in r.state[key].items() if k in mapped}
    day_cut = time.strftime("%Y-%m-%d", time.localtime(r.now - KEEP_DAYS * 86400))
    r.state["idle_with_work_min"] = {d: v for d, v in r.state["idle_with_work_min"].items() if d >= day_cut}
    r.state["last_alerts"] = [a["text"] for a in r.alerts]
    report = {"dry_run": dry_run, "lanes": r.health_lanes, "alerts": [a["text"] for a in r.alerts],
              "enters": r.enters, "would": r.would, "cap": {k: r.cap_out[k] for k in CAP_KEYS},
              "coordinator_alert": r.coord_alert, "nudged": False, "error": error,
              "lanes_seen": len(mapped), "unmapped_windows": sorted(w for w in windows if w not in mapped),
              "reaper": r.reaper_counts}
    if dry_run:
        return report
    _persist(r, report)  # before anything slow: a failing delivery must not lose what the run learned
    try:
        _deliver(r, report)
    except Exception as e:
        report["error"] = report["error"] or f"delivery: {type(e).__name__}"
    _persist(r, report)
    return report


def _persist(r, report):
    cap = r.cap_out or r.state["cap"]
    _write(_wd(r.coord, "state.json"), json.dumps(r.state, indent=1))
    _append_log(r)
    _write(_wd(r.coord, "cap.json"), json.dumps({k: cap[k] for k in CAP_KEYS}))
    health = {"last_run": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(r.now)),
              "lanes": r.health_lanes, "lanes_seen": report["lanes_seen"], "unmapped_windows": report["unmapped_windows"],
              "lane_errors": r.lane_errors, "enters": r.enters, "enters_pressed": len(r.enters),
              "alerts": [{"lane": a["lane"], "kind": a["kind"]} for a in r.alerts],
              "cap": report["cap"], "idle_with_work_min": r.state["idle_with_work_min"],
              "idle_minutes_by_reason": reasons.minutes_view(r.state["reasons"])}
    if r.lanes_known:
        _write(_wd(r.coord, "lanes.json"), json.dumps(r.lanes_out, indent=1))
    if r.reaper_counts is not None:
        health["reaper"] = r.reaper_counts
    if report.get("error"):
        health["error"] = report["error"]
    _write(_wd(r.coord, "health.json"), json.dumps(health, indent=1))


def _append_log(r):
    """reaper.log: one line per new orphan event, read-modify-write through the atomic writer (last 2000 lines)."""
    if not r.reaper_log:
        return
    path = _wd(r.coord, "reaper.log")
    try:
        with open(path) as f:
            old = f.read().splitlines()
    except OSError:
        old = []
    _write(path, "\n".join((old + r.reaper_log)[-REAPER_LOG_LINES:]) + "\n")
    r.reaper_log = []


def _unique(path):
    if not os.path.exists(path):
        return path
    root, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(f"{root}-{n}{ext}"):
        n += 1
    return f"{root}-{n}{ext}"


def _deliver(r, report):
    """Rule 7/8: the alert file, one pointer line (at most one per 10 min, also for files still unread), and
    the failure alert (two failed attempts in a row; removed again by the next success)."""
    inbox = os.path.join(r.coord, "inbox")
    st = r.state
    if r.coord_alert:
        _write(os.path.join(inbox, "ALERT-coordinator.md"), f"# Watchdog: coordinator\n\n- {r.coord_alert}\n")
    if r.alerts:
        stamp = time.strftime("%H%M", time.localtime(r.now))
        path = _unique(os.path.join(inbox, f"{stamp}-watchdog.md"))
        body = "\n".join(f"- {a['text']}" for a in r.alerts)
        _write(path, f"# Watchdog alerts {stamp}\n\nThe watchdog only reports; you act.\n\n{body}\n")
        st["pending_files"].append(os.path.basename(path))
    pending = st["pending_files"]
    if not pending:
        return
    if st["last_nudge"] is not None and r.now - st["last_nudge"] < NUDGE_GAP:
        return
    st["last_nudge"] = r.now  # an attempt counts, so a broken delivery is not retried every run
    names = ", ".join(os.path.join(r.coord, "inbox", n) for n in pending[-5:])
    msg = f"Watchdog: new alerts in {names}. Read and act (the watchdog only reports)."
    ok = False
    for _ in range(2):
        try:
            ok = bool(r.deps.nudge(msg))
        except Exception:
            ok = False
        if ok:
            break
        st["delivery_failures"] += 1
    flag = os.path.join(inbox, "ALERT-delivery.md")
    if ok:
        report["nudged"] = True
        st["pending_files"] = []
        st["delivery_failures"] = 0
        if os.path.exists(flag):
            os.remove(flag)
    elif st["delivery_failures"] >= 2:
        _write(flag, f"# Watchdog: delivery failed\n\nThe pointer line to {COORD_WINDOW} was not confirmed "
                     f"({st['delivery_failures']} failed attempts). Unread alert files: {', '.join(pending[-5:])}\n")


# ---- the real world ----

def _tmux(*args):
    """tmux with a timeout (fleetlib.tmux.tmux has none); a hang or a missing binary is a failed call."""
    cmd = ["tmux"]
    sock = os.environ.get("FLEET_TMUX_SOCKET")
    if sock:
        cmd += ["-L", sock]
    try:
        return subprocess.run(cmd + [str(a) for a in args], capture_output=True, text=True, timeout=TMUX_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as e:
        return subprocess.CompletedProcess(cmd, 124, "", str(e))


def load5():
    try:
        return os.getloadavg()[1]
    except OSError:
        return None


def mem_gib():
    """MemAvailable from /proc/meminfo in GiB, None when unreadable."""
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1048576
    except (OSError, ValueError, IndexError):
        pass
    return None


def merged_info(pr, cwd, run=subprocess.run):
    """{"merged_at": epoch} when `gh pr view` says the PR is MERGED and its head branch is the branch checked out
    in `cwd`; None for anything else, any error and any doubt."""
    try:
        r = run(["gh", "pr", "view", str(pr), "--json", "state,mergedAt,headRefName"], cwd=cwd,
                capture_output=True, text=True, timeout=GH_TIMEOUT)
        if r.returncode != 0:
            return None
        d = json.loads(r.stdout)
        g = run(["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True, timeout=GIT_TIMEOUT)
        branch = g.stdout.strip() if g.returncode == 0 else ""
        if d.get("state") != "MERGED" or not branch or branch == "HEAD" or d.get("headRefName") != branch:
            return None
        return {"merged_at": calendar.timegm(time.strptime(d["mergedAt"], "%Y-%m-%dT%H:%M:%SZ"))}
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError):
        return None


def swap_used_pct(path="/proc/meminfo"):
    """Percent of swap in use; 0.0 when there is no swap, None when unreadable."""
    total = free = None
    try:
        with open(path) as f:
            for line in f:
                if line.startswith("SwapTotal:"):
                    total = int(line.split()[1])
                elif line.startswith("SwapFree:"):
                    free = int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    if total is None or free is None:
        return None
    return 0.0 if total <= 0 else (total - free) * 100.0 / total


def real_deps(session=None):
    sess = session or os.environ.get("WATCHDOG_TMUX_SESSION") or "main"

    def target(w):
        return f"={sess}:={w}"

    def agents():
        r = subprocess.run([paths.claude_cmd(), "agents", "--json"], capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            raise RuntimeError("claude agents --json failed")
        d = json.loads(r.stdout)
        return d if isinstance(d, list) else []

    def windows():
        r = _tmux("list-windows", "-t", "=" + sess, "-F", "#{window_name}")
        return [w for w in r.stdout.split("\n") if _WINDOW_OK.match(w)] if r.returncode == 0 else []

    def capture(w):
        r = _tmux("capture-pane", "-p", "-e", "-t", target(w))
        return r.stdout if r.returncode == 0 else ""

    def press_enter(w):
        _tmux("send-keys", "-t", target(w), "Enter")

    def nudge(msg):
        exe = paths.find_bin("nudge-tracks")
        if not exe:
            return False
        try:
            r = subprocess.run([exe, msg, COORD_WINDOW], capture_output=True, text=True, timeout=NUDGE_TIMEOUT)
        except (OSError, subprocess.SubprocessError):
            return False
        return f"{COORD_WINDOW} delivered=yes" in r.stdout

    def mtime(cwd):
        files = transcript.session_files(cwd) if cwd else []
        try:
            return os.path.getmtime(files[-1]) if files else None
        except OSError:
            return None

    def manager_pids():
        """The user's systemd manager (`systemd --user`): orphans are re-parented to it as well as to pid 1."""
        uid = os.getuid()
        try:
            r = subprocess.run(["systemctl", "show", f"user@{uid}.service", "-p", "MainPID", "--value"],
                               capture_output=True, text=True, timeout=10)
            pid = int(r.stdout.strip()) if r.returncode == 0 else 0
        except (OSError, subprocess.SubprocessError, ValueError):
            pid = 0
        return {pid} if pid > 1 else set()

    def pr_merged(lane, pr, cwd):
        return merged_info(pr, cwd)
    coord = os.environ.get("COORD_DIR") or os.path.join(paths.home(), "coord")
    return Deps(agents, windows, capture, press_enter, nudge, load5, mem_gib, mtime, time.sleep, time.time,
                procs=reaper.read_table, read_proc=reaper.read_proc, listening=reaper.listening, kill=os.kill,
                pr_merged=pr_merged, manager_pids=manager_pids, uid=os.getuid(),
                protected_path=os.path.join(coord, "protected.txt"), handle=reaper.open_handle,
                swap_used_pct=swap_used_pct)


def _degraded(coord, now, e):
    health = {"last_run": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)), "lanes": {}, "lanes_seen": 0,
              "unmapped_windows": [], "lane_errors": 0, "enters": [], "enters_pressed": 0, "alerts": [],
              "error": type(e).__name__}
    try:
        _write(_wd(coord, "health.json"), json.dumps(health, indent=1))
    except OSError:
        pass


def main(argv, deps=None):
    args = [a for a in argv if a not in ("--dry-run", "--reap")]
    if args:
        print("usage: fleet-watchdog [--dry-run] [--reap]", file=sys.stderr)
        return 2
    dry = "--dry-run" in argv
    reap = "--reap" in argv and not dry   # signals are sent only with --reap, never in a dry run
    coord = os.environ.get("COORD_DIR") or os.path.join(paths.home(), "coord")
    deps = deps or real_deps()
    try:
        rep = run(coord, deps, dry_run=dry, reap=reap)
    except Exception as e:
        print(f"fleet-watchdog: {type(e).__name__}: {e}", file=sys.stderr)
        if not dry:
            _degraded(coord, time.time(), e)
        return 1
    tag = "[dry-run] " if dry else ""
    for lane, v in sorted(rep["lanes"].items()):
        print(f"{tag}{lane}: {v['state']}" + (f", idle {v['idle_min']} min" if v["state"] == "idle" else ""))
    for line in rep["would"]:
        print(f"{tag}{line}")
    for a in rep["alerts"]:
        print(f"{tag}alert: {a}")
    for e in rep["enters"]:
        print(f"{tag}enter {e['lane']}: {e['result']}")
    if rep.get("error"):
        print(f"{tag}error: {rep['error']}", file=sys.stderr)
    print(f"{tag}cap {rep['cap']['cap']} (load5 {rep['cap']['load5']}, mem {rep['cap']['mem_available_gib']} GiB), {len(rep['alerts'])} alert(s)")
    return 0
