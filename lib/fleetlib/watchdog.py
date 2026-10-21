"""fleet-watchdog: report on stuck lanes; the coordinator (wb-watch) acts.

It never answers dialogs, types text, clears, restarts or kills anything. The only key it ever sends is
Enter, once, into an idle lane whose input box holds real (non-dim) text that has not moved for 2 minutes.
Everything outside the process (claude, tmux, nudge-tracks, the clock, the load) comes in through `Deps`,
so `run()` is testable without the real thing. `--dry-run` computes and prints; it writes nothing.

Files under COORD_DIR (default ~/coord): watchdog/state.json, watchdog/cap.json, watchdog/health.json
(counts and lane names only), inbox/<HHMM>-watchdog.md, inbox/ALERT-coordinator.md, inbox/ALERT-delivery.md.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import time

from . import paths, say, tmux, transcript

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
CAP_LEVELS = ((16, 16), (28, 8), (40, 3))  # (load below, cap); 40 itself still gets 3
CAP_TOP = 16
CAP_MIN = 1

_SUB = re.compile(r"^\s*◯\s+(\S+)\s+(.+?)\s+((?:\d+[hms]\s+){0,2}\d+[hms])\s*(?:·|$)")
_DUR = re.compile(r"(\d+)([hms])")
_PCT = re.compile(r"(<)?\s*(\d+)%\s+until auto-compact")
_CLEAR = re.compile(r"/clear to save\s+([\d.]+)k tokens")
_PR = re.compile(r"\bPR #(\d+)")


class Deps:
    """Everything outside the process. Tests pass fakes; `real_deps()` passes the real thing."""

    def __init__(self, agents, windows, capture, press_enter, nudge, load, transcript_mtime, sleep, clock):
        self.agents, self.windows, self.capture, self.press_enter = agents, windows, capture, press_enter
        self.nudge, self.load, self.transcript_mtime, self.sleep, self.clock = nudge, load, transcript_mtime, sleep, clock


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
        m = _PR.findall("\n".join(self.lines[-6:]))
        self.pr = m[-1] if m else None
        self.subagents = parse_subagents(self.plain)
        self.context_full = _context_full(self.plain)

    @property
    def real_input(self):
        return bool(self.text) and not self.dim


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

def cap_from_load(load):
    for below, cap in CAP_LEVELS:
        if load < below or (below == 40 and load <= 40):
            return cap
    return CAP_MIN


def step_cap(prev, load, now):
    """Lower at once; raise only after 2 consecutive runs whose target is higher (to the lower of the two targets)."""
    target = cap_from_load(load)
    if not prev:
        return {"cap": target, "load": round(load, 2), "since": now, "pending": None, "pending_runs": 0}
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
    return {"cap": cap, "load": round(load, 2), "since": since, "pending": pending, "pending_runs": runs}


# ---- files ----

def _read_json(path, default):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, type(default)) else default
    except (OSError, ValueError):
        return default


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def _wd(coord, name):
    return os.path.join(coord, "watchdog", name)


def last_alerts(coord):
    """The alert lines of the most recent run."""
    return list(_read_json(_wd(coord, "state.json"), {}).get("last_alerts", []))


# ---- the run ----

def _digest(text):
    return hashlib.sha1(text.encode()).hexdigest()[:12]


def _map_windows(windows, agents):
    """window -> agent record (by worktree folder name; the coordinator by its known folder names)."""
    out = {}
    for w in windows:
        names = COORD_CWD_NAMES if w == COORD_WINDOW else (w,)
        hits = [a for a in agents if os.path.basename((a.get("cwd") or "").rstrip("/")) in names]
        if hits:
            out[w] = next((a for a in hits if a.get("status") != "idle"), hits[0])
    return out


class _Run:
    def __init__(self, coord, deps, dry):
        self.coord, self.deps, self.dry = coord, deps, dry
        self.now = deps.clock()
        self.state = _read_json(_wd(coord, "state.json"), {})
        self.lanes = self.state.setdefault("lanes", {})
        self.alerts, self.enters, self.would, self.health_lanes = [], [], [], {}
        self.coord_alert = None

    def alert(self, lane, kind, text, key=None):
        """Queue an alert unless the same one went out within the cooldown."""
        st = self.lanes.setdefault(lane, {})
        seen = st.setdefault("alerts", {})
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
            st.setdefault("busy_since", self.now)
        idle_min = int((self.now - st["idle_since"]) // 60) if "idle_since" in st else 0
        self.health_lanes[lane] = {"state": status, "idle_min": idle_min}
        return st, idle_min

    def undelivered(self, lane, st, pane, raw_again):
        """Rule 2/7. Enter once for real text that sat unchanged; re-check; alert when it is still there."""
        inp = st.get("input")
        if pane.idx is None or pane.menu or pane.busy or not pane.real_input:
            st.pop("input", None)
            return
        h = _digest(pane.text)
        if not inp or inp.get("h") != h:
            st["input"] = {"h": h, "since": self.now, "entered": False}
            return
        if inp.get("entered") or self.now - inp["since"] < INPUT_STABLE:
            return
        if self.dry:
            self.would.append(f"{lane}: would press Enter (input unchanged {int((self.now - inp['since']) // 60)} min)")
            return
        self.deps.press_enter(lane)
        inp["entered"] = True
        self.deps.sleep(RECHECK_SECONDS)
        after = parse_pane(raw_again(lane))
        if after.idx is not None and not after.menu and after.real_input:
            self.enters.append({"lane": lane, "result": "still-there"})
            self.alert(lane, "undelivered", f"lane {lane}: input typed but undelivered (Enter pressed, text still in the box)")
        else:
            self.enters.append({"lane": lane, "result": "delivered"})
            st.pop("input", None)

    def lane(self, name, agent, raw_again):
        status = agent.get("status") or "unknown"
        coordinator = name == COORD_WINDOW
        st, idle_min = self.track_state(name, status)
        pane = parse_pane(raw_again(name))
        if status == "idle":
            self.undelivered(name, st, pane, raw_again)
        else:
            st.pop("input", None)
        if coordinator:
            busy_min = (self.now - st["busy_since"]) // 60 if "busy_since" in st else 0
            mt = self.deps.transcript_mtime(agent.get("cwd"))
            if status != "idle" and busy_min * 60 >= COORD_BUSY and mt is not None and self.now - mt >= COORD_BUSY:
                if self.alert(name, "coordinator-stuck", f"coordinator: busy {int(busy_min)} min with no transcript growth"):
                    self.coord_alert = self.alerts.pop()["text"]
            return
        if status == "idle" and idle_min >= IDLE_WORK_MIN:
            pr = f"PR #{pane.pr}" if pane.pr else "no PR in footer"
            self.alert(name, "idle", f"lane {name}: idle {idle_min} min (last {pr})")
            counted = st.get("counted_to", st["idle_since"])
            add = int((self.now - counted) // 60)
            if add > 0:
                day = time.strftime("%Y-%m-%d", time.localtime(self.now))
                d = self.state.setdefault("idle_with_work_min", {}).setdefault(day, {})
                d[name] = d.get(name, 0) + add
                st["counted_to"] = self.now
        if status == "idle" and pane.context_full:
            self.alert(name, "context", f"lane {name}: context nearly full; ask for a handover then /clear")
        mt = None
        for _agent, desc, mins in pane.subagents:
            if mins < SUB_MIN:
                continue
            if mt is None:
                mt = self.deps.transcript_mtime(agent.get("cwd")) or 0
            if mt and self.now - mt >= SUB_QUIET:
                self.alert(name, "hung-subagent", f"lane {name}: subagent '{desc}' looks hung ({mins}m, transcript quiet)",
                           key="hung:" + desc)


def run(coord, deps, dry_run=False):
    r = _Run(coord, deps, dry_run)
    agents = deps.agents()
    mapped = _map_windows(deps.windows(), agents)
    raw_again = deps.capture
    for w, a in mapped.items():
        r.lane(w, a, raw_again)
    cap = step_cap(r.state.get("cap"), deps.load(), r.now)
    r.state["cap"] = cap
    for name in list(r.lanes):  # forget lanes that are gone
        if name not in mapped:
            del r.lanes[name]
    day_cut = time.strftime("%Y-%m-%d", time.localtime(r.now - KEEP_DAYS * 86400))
    iwm = r.state.get("idle_with_work_min", {})
    r.state["idle_with_work_min"] = {d: v for d, v in iwm.items() if d >= day_cut}
    r.state["last_run_ts"] = r.now
    r.state["last_alerts"] = [a["text"] for a in r.alerts]
    report = {"dry_run": dry_run, "lanes": r.health_lanes, "alerts": [a["text"] for a in r.alerts],
              "enters": r.enters, "would": r.would, "cap": {k: cap[k] for k in ("cap", "load", "since")},
              "coordinator_alert": r.coord_alert, "nudged": False}
    if dry_run:
        return report
    _deliver(r, report)
    _write(_wd(coord, "state.json"), json.dumps(r.state, indent=1))
    _write(_wd(coord, "cap.json"), json.dumps({k: cap[k] for k in ("cap", "load", "since")}))
    health = {"last_run": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(r.now)),
              "lanes": r.health_lanes, "enters": r.enters, "enters_pressed": len(r.enters),
              "alerts": [{"lane": a["lane"], "kind": a["kind"]} for a in r.alerts],
              "cap": {k: cap[k] for k in ("cap", "load", "since")},
              "idle_with_work_min": r.state["idle_with_work_min"]}
    _write(_wd(coord, "health.json"), json.dumps(health, indent=1))
    return report


def _unique(path):
    if not os.path.exists(path):
        return path
    root, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(f"{root}-{n}{ext}"):
        n += 1
    return f"{root}-{n}{ext}"


def _deliver(r, report):
    """Rule 7/8: the alert file, one pointer line (at most one per 10 min), and the failure alert."""
    inbox = os.path.join(r.coord, "inbox")
    if r.coord_alert:
        _write(os.path.join(inbox, "ALERT-coordinator.md"), f"# Watchdog: coordinator\n\n- {r.coord_alert}\n")
    if not r.alerts:
        return
    stamp = time.strftime("%H%M", time.localtime(r.now))
    path = _unique(os.path.join(inbox, f"{stamp}-watchdog.md"))
    body = "\n".join(f"- {a['text']}" for a in r.alerts)
    _write(path, f"# Watchdog alerts {stamp}\n\nThe watchdog only reports; you act.\n\n{body}\n")
    pending = r.state.setdefault("pending_files", [])
    pending.append(os.path.basename(path))
    if r.now - r.state.get("last_nudge", -NUDGE_GAP - 1) < NUDGE_GAP:
        return
    r.state["last_nudge"] = r.now  # an attempt counts, so a broken delivery is not retried every run
    names = ", ".join(os.path.join(r.coord, "inbox", n) for n in pending[-5:])
    msg = f"Watchdog: new alerts in {names}. Read and act (the watchdog only reports)."
    for _ in range(2):
        if r.deps.nudge(msg):
            report["nudged"] = True
            r.state["pending_files"] = []
            return
    _write(os.path.join(inbox, "ALERT-delivery.md"),
           f"# Watchdog: delivery failed\n\nThe pointer line to {COORD_WINDOW} was not confirmed twice. "
           f"Unread alert files: {', '.join(pending[-5:])}\n")


# ---- the real world ----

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
        r = tmux.tmux("list-windows", "-t", "=" + sess, "-F", "#{window_name}")
        return r.stdout.split("\n")[:-1] if r.returncode == 0 else []

    def capture(w):
        r = tmux.tmux("capture-pane", "-p", "-e", "-t", target(w))
        return r.stdout if r.returncode == 0 else ""

    def press_enter(w):
        tmux.tmux("send-keys", "-t", target(w), "Enter")

    def nudge(msg):
        exe = paths.find_bin("nudge-tracks")
        if not exe:
            return False
        try:
            r = subprocess.run([exe, msg, COORD_WINDOW], capture_output=True, text=True, timeout=600)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return f"{COORD_WINDOW} delivered=yes" in r.stdout

    def mtime(cwd):
        files = transcript.session_files(cwd) if cwd else []
        try:
            return os.path.getmtime(files[-1]) if files else None
        except OSError:
            return None
    return Deps(agents, windows, capture, press_enter, nudge, lambda: os.getloadavg()[0], mtime, time.sleep, time.time)


def main(argv, deps=None):
    args = [a for a in argv if a != "--dry-run"]
    if args:
        print("usage: fleet-watchdog [--dry-run]", file=sys.stderr)
        return 2
    dry = "--dry-run" in argv
    coord = os.environ.get("COORD_DIR") or os.path.join(paths.home(), "coord")
    try:
        rep = run(coord, deps or real_deps(), dry_run=dry)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as e:
        print(f"fleet-watchdog: {e}", file=sys.stderr)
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
    print(f"{tag}cap {rep['cap']['cap']} (load {rep['cap']['load']}), {len(rep['alerts'])} alert(s)")
    return 0
