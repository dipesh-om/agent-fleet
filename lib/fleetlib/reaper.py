"""Orphan reaper for fleet-watchdog: a node, nest or next process left behind in a lane worktree.

Detection (`find_orphans`) is pure over an injected process table. Acting (`act`) only ever signals explicit pids,
re-verifies each one right before every signal, and fails closed: any doubt is a skip with a fixed reason code.
Nothing here is reached unless the watchdog was started with `--reap`; otherwise it only reports.

Only pid, age, RSS, the worktree folder name and a reason code ever leave this module. Command lines are read for
the safety checks and are never stored, logged or returned.
"""
import os
import signal
import time

MIN_AGE = 6 * 3600           # an orphan is at least this old ...
MERGED_MIN_AGE = 3600        # ... or this old when its lane's PR is merged
TERM_WAIT = 10               # seconds between TERM and KILL
KINDS = ("node", "nest", "next")
_MAX_ANCESTORS = 64


class Proc:
    """One row of the process table. `start_ticks` (from /proc stat) is the identity check against pid reuse."""

    def __init__(self, pid, ppid, uid, start, start_ticks, rss_kib, comm, cwd, cmdline, cgroup):
        self.pid, self.ppid, self.uid, self.start, self.start_ticks = pid, ppid, uid, start, start_ticks
        self.rss_kib, self.comm, self.cwd, self.cmdline, self.cgroup = rss_kib, comm, cwd, cmdline, cgroup


class Orphan:
    def __init__(self, proc, kind, lane, worktree, age_s, merged, skip):
        self.pid, self.ppid, self.cwd, self.start_ticks = proc.pid, proc.ppid, proc.cwd, proc.start_ticks
        self.kind, self.lane, self.worktree, self.age_s, self.merged, self.skip = kind, lane, worktree, age_s, merged, skip
        self.rss_mib = proc.rss_kib // 1024


# ---- pure detection ----

def _kind(comm):
    c = (comm or "").lower()
    return next((k for k in KINDS if c.startswith(k)), None)


def _within(path, root):
    root = root.rstrip("/")
    return bool(root) and (path == root or path.startswith(root + "/"))


def _lane_of(cwd, lanes):
    if not cwd:
        return None
    best = None
    for name, root in lanes.items():
        if _within(cwd, root) and (best is None or len(root) > len(lanes[best])):
            best = name
    return best


def _own_exclusion(p, protected):
    text = (p.cmdline or "") + "\n" + (p.cwd or "")
    if "wb-live" in text:
        return "wb_live"
    low = text.lower()
    if "snapshot-build" in low or "snapshot_build" in low:
        return "snapshot_builder"
    if "Runner.Worker" in text or "actions-runner" in text or (p.comm or "") == "Runner.Worker":
        return "runner"
    if "heavy-run" in text or "heavy/queue.mjs" in text or "heavy-run" in (p.cgroup or ""):
        return "heavy_run"
    for entry in protected:
        if entry.startswith("pid:"):
            if entry[4:].strip() == str(p.pid):
                return "protected"
        elif entry.startswith("/"):
            if _within(p.cwd or "", entry) or entry in (p.cmdline or ""):
                return "protected"
        elif entry in text or entry == p.comm:
            return "protected"
    return None


def _exclusion(p, procs, protected, stop):
    """The first exclusion code that hits the process or any of its ancestors (up to pid 1 / the user manager)."""
    seen = set()
    cur = p
    for _ in range(_MAX_ANCESTORS):
        code = _own_exclusion(cur, protected)
        if code:
            return code
        if cur.ppid in stop or cur.ppid in seen or cur.ppid not in procs:
            return None
        seen.add(cur.pid)
        cur = procs[cur.ppid]
    return "ancestry_unclear"


def _safe(fn, *a):
    try:
        return fn(*a)
    except Exception:
        return None


def find_orphans(procs, now, *, lanes, manager_pids, uid, listening, lane_idle, pr_merged, protected):
    """Orphans in lane worktrees: [Orphan], each with `.skip` None (may be reaped) or a reason code.

    procs {pid: Proc}; lanes {lane: worktree path}; protected: list of entries, or None when unreadable."""
    stop = {1} | set(manager_pids)
    kids = {}
    for p in procs.values():
        kids.setdefault(p.ppid, []).append(p.pid)
    out = []
    for p in procs.values():
        kind = _kind(p.comm)
        if not kind or p.uid != uid or p.ppid not in stop or p.pid in stop:
            continue
        lane = _lane_of(p.cwd, lanes)
        if lane is None:
            continue
        age = now - p.start
        merged = age >= MERGED_MIN_AGE and _safe(pr_merged, lane) is True
        if age < (MERGED_MIN_AGE if merged else MIN_AGE):
            continue
        listens = _safe(listening, p.pid)
        if listens is True and not merged:
            continue
        out.append(Orphan(p, kind, lane, os.path.basename(lanes[lane].rstrip("/")), age, merged,
                          _skip(p, procs, kids, lane, listens, merged, protected, stop, listening, lane_idle)))
    return sorted(out, key=lambda o: o.pid)


def _skip(p, procs, kids, lane, listens, merged, protected, stop, listening, lane_idle):
    if protected is None:
        return "protected_unreadable"
    code = _exclusion(p, procs, protected, stop)
    if code:
        return code
    if listens is None:
        return "listening_unknown"
    if not merged:
        todo, seen = list(kids.get(p.pid, [])), set()
        while todo:
            c = todo.pop()
            if c in seen or c not in procs:
                continue
            seen.add(c)
            if _safe(listening, c) is not False:
                return "child_listening"
            todo.extend(kids.get(c, []))
    idle = _safe(lane_idle, lane)
    if idle is False:
        return "lane_busy"
    if idle is not True:
        return "lane_unknown"
    return None


def read_protected(path):
    """Entries of the protected list (one per line, # comments), or None when it cannot be read: reap nothing."""
    if not path:
        return None
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    return [l.strip() for l in lines if l.strip() and not l.strip().startswith("#")]


# ---- acting ----

def _still(o, cur, listening, lane_idle, merged_ok):
    """None when `cur` is still the process we vetted, else a skip code."""
    if cur is None:
        return "gone"
    if cur.start_ticks != o.start_ticks or cur.ppid != o.ppid or cur.cwd != o.cwd:
        return "changed"
    l = _safe(listening, o.pid)
    if l is not False and not (l is True and merged_ok):
        return "changed"
    idle = _safe(lane_idle, o.lane)
    if idle is False:
        return "lane_busy"
    return None if idle is True else "lane_unknown"


def act(orphans, *, enabled, read_proc, listening, lane_idle, kill, sleep, manager_pids, uid):
    """{pid: code}. Codes: would_reap, reaped (gone after TERM), killed (needed KILL), skip_<reason>."""
    res, sent = {}, []
    for o in orphans:
        if o.skip:
            res[o.pid] = "skip_" + o.skip
        elif not enabled:
            res[o.pid] = "would_reap"
        else:
            why = _recheck(o, read_proc, listening, lane_idle, uid)
            if why:
                res[o.pid] = "skip_" + why
                continue
            try:
                kill(o.pid, signal.SIGTERM)
                sent.append(o)
            except ProcessLookupError:
                res[o.pid] = "reaped"
            except Exception:
                res[o.pid] = "skip_signal_failed"
    if not sent:
        return res
    sleep(TERM_WAIT)
    for o in sent:
        try:
            cur = read_proc(o.pid)
        except Exception:
            res[o.pid] = "skip_changed"
            continue
        if cur is None or cur.start_ticks != o.start_ticks:
            res[o.pid] = "reaped"       # gone, or the number now belongs to something else: never signalled again
            continue
        why = _recheck(o, read_proc, listening, lane_idle, uid, cur)
        if why:
            res[o.pid] = "skip_" + why
            continue
        try:
            kill(o.pid, signal.SIGKILL)
            res[o.pid] = "killed"
        except ProcessLookupError:
            res[o.pid] = "reaped"
        except Exception:
            res[o.pid] = "skip_signal_failed"
    return res


def _recheck(o, read_proc, listening, lane_idle, uid, cur=None):
    try:
        cur = cur or read_proc(o.pid)
    except Exception:
        return "changed"
    if cur is not None and cur.uid != uid:
        return "changed"
    return _still(o, cur, listening, lane_idle, o.merged)


def describe(o, code):
    """The alert line. Fixed words, numbers and the lane name only."""
    shown = {"would_reap": "would reap", "reaped": "reaped", "killed": "reaped"}.get(code)
    if shown is None:
        shown = "skipped: " + code[len("skip_"):] if code.startswith("skip_") else "skipped: " + code
    return (f"lane {o.lane}: orphan {o.kind} pid {o.pid} age {int(o.age_s // 3600)}h "
            f"rss {o.rss_mib} MiB ({shown})")


def log_line(o, code, now):
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now))
    return f"{stamp} pid={o.pid} age_h={int(o.age_s // 3600)} rss_mib={o.rss_mib} worktree={o.worktree} action={code}"


# ---- the real /proc ----

def _read(path):
    with open(path, "rb") as f:
        return f.read()


def _btime(root):
    for line in _read(os.path.join(root, "stat")).decode("ascii", "replace").splitlines():
        if line.startswith("btime "):
            return int(line.split()[1])
    raise OSError("no btime")


def _one(pid, root, btime, clk_tck, page_size):
    d = os.path.join(root, str(pid))
    try:
        raw = _read(os.path.join(d, "stat")).decode("utf-8", "replace")
        rest = raw[raw.rindex(")") + 2:].split()
        comm = raw[raw.index("(") + 1:raw.rindex(")")]
        ppid, ticks, pages = int(rest[1]), int(rest[19]), int(rest[21])
        uid = os.stat(d).st_uid
    except (OSError, ValueError, IndexError):
        return None

    def text(name):
        try:
            return _read(os.path.join(d, name)).decode("utf-8", "replace").replace("\0", " ").strip()
        except OSError:
            return ""
    try:
        cwd = os.readlink(os.path.join(d, "cwd"))
    except OSError:
        cwd = None
    return Proc(pid, ppid, uid, btime + ticks / clk_tck, ticks, pages * page_size // 1024, comm, cwd,
                text("cmdline"), text("cgroup"))


def _units(clk_tck, page_size):
    return clk_tck or os.sysconf("SC_CLK_TCK"), page_size or os.sysconf("SC_PAGE_SIZE")


def read_table(root="/proc", clk_tck=None, page_size=None):
    """{pid: Proc} for every readable process; OSError when the boot time is unreadable."""
    clk_tck, page_size = _units(clk_tck, page_size)
    btime = _btime(root)
    out = {}
    for name in os.listdir(root):
        if name.isdigit():
            p = _one(int(name), root, btime, clk_tck, page_size)
            if p:
                out[p.pid] = p
    return out


def read_proc(pid, root="/proc", clk_tck=None, page_size=None):
    """One process, or None when it is gone."""
    clk_tck, page_size = _units(clk_tck, page_size)
    return _one(pid, root, _btime(root), clk_tck, page_size)


def listening_inodes(root="/proc"):
    """Inodes of TCP sockets in LISTEN state (v4 and v6). OSError when either table is unreadable."""
    out = set()
    for name in ("tcp", "tcp6"):
        lines = _read(os.path.join(root, "net", name)).decode("ascii", "replace").splitlines()[1:]
        for line in lines:
            f = line.split()
            if len(f) > 9 and f[3] == "0A":
                out.add(int(f[9]))
    return out


def listening(pid, root="/proc"):
    """True/False: does the process hold a listening TCP socket. None when that cannot be told."""
    try:
        inodes = listening_inodes(root)
        d = os.path.join(root, str(pid), "fd")
        names = os.listdir(d)
    except (OSError, ValueError):
        return None
    for n in names:
        try:
            link = os.readlink(os.path.join(d, n))
        except OSError:
            continue
        if link.startswith("socket:[") and link.endswith("]") and link[8:-1].isdigit() and int(link[8:-1]) in inodes:
            return True
    return False
