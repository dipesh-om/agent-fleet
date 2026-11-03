"""Orphan reaper for fleet-watchdog: a node, nest or next process left behind in a lane worktree.

Detection (`find_orphans`) is pure over an injected process table. Acting (`act`) only ever signals explicit pids,
re-verifies each one right before every signal, and fails closed: any doubt is a skip with a fixed reason code.
Nothing here is reached unless the watchdog was started with `--reap`; otherwise it only reports.

Only pid, age, RSS, the worktree folder name and a reason code ever leave this module. Command lines are read for
the safety checks and are never stored, logged or returned.
"""
import os
import re
import signal
import time

MIN_AGE = 6 * 3600           # an orphan is at least this old ...
MERGED_MIN_AGE = 3600        # ... or this old when its lane's PR is merged
TERM_WAIT = 10               # seconds between TERM and KILL
KINDS = ("node", "nest", "next")
_MAX_ANCESTORS = 64


class Proc:
    """One row of the process table. `start_ticks` (from /proc stat) is the identity check against pid reuse."""

    def __init__(self, pid, ppid, uid, start, start_ticks, rss_kib, comm, cwd, cmdline, cgroup, cpu_ticks=0):
        self.pid, self.ppid, self.uid, self.start, self.start_ticks = pid, ppid, uid, start, start_ticks
        self.rss_kib, self.comm, self.cwd, self.cmdline, self.cgroup = rss_kib, comm, cwd, cmdline, cgroup
        self.cpu_ticks = cpu_ticks    # utime + stime, clock ticks


class Orphan:
    def __init__(self, proc, kind, lane, worktree, age_s, merged, skip):
        self.pid, self.ppid, self.cwd, self.start_ticks = proc.pid, proc.ppid, proc.cwd, proc.start_ticks
        self.kind, self.lane, self.worktree, self.age_s, self.merged, self.skip = kind, lane, worktree, age_s, merged, skip
        self.rss_mib = proc.rss_kib // 1024


# ---- pure detection ----

# The comm values of the processes we may ever touch (exact match). Next.js servers show a truncated title.
_COMMS = {"node": "node", "nest": "nest", "next": "next", "next-server": "next", "next-server (v1": "next",
          "next-router-worker": "next"}
_USER_MANAGER = re.compile(r"^user@\d+\.service$")


def _kind(comm):
    return _COMMS.get(comm)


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


def _service_cgroup(cgroup):
    """True when any path segment is a systemd service other than the user manager itself."""
    for line in (cgroup or "").splitlines():
        path = line.split(":", 2)[-1]
        for seg in path.split("/"):
            if seg.endswith(".service") and not _USER_MANAGER.match(seg):
                return True
    return False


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
            pid, _, ticks = entry[4:].partition("@")
            if pid.strip() == str(p.pid) and (not ticks or ticks.strip() == str(p.start_ticks)):
                return "protected"
        elif entry.startswith("/"):
            if _within(p.cwd or "", entry) or entry in (p.cmdline or ""):
                return "protected"
        elif entry in text or entry == p.comm:
            return "protected"
    return None


def _ancestor_exclusion(p, procs, protected, stop):
    """The first exclusion code that hits the process itself or any ancestor (up to pid 1 / the user manager)."""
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


def _children_map(procs):
    kids = {}
    for p in procs.values():
        kids.setdefault(p.ppid, []).append(p.pid)
    return kids


def _descendants(pid, kids, procs):
    out, todo = [], list(kids.get(pid, []))
    seen = {pid}
    while todo:
        c = todo.pop()
        if c in seen or c not in procs:
            continue
        seen.add(c)
        out.append(c)
        todo.extend(kids.get(c, []))
    return out


def _agent_tree(agent_pids, kids, procs):
    tree = {a for a in agent_pids if _valid_pid(a)}      # a bogus pid (0, 1) must never make everything an agent
    for a in list(tree):
        tree.update(_descendants(a, kids, procs))
    return tree


def vet(p, procs, kids, protected, stop, agent_pids):
    """The static safety checks, shared by detection and the re-check before each signal: a skip code or None."""
    if protected is None:
        return "protected_unreadable"
    if not (p.cmdline or "").strip():
        return "cmdline_unknown"
    if not (p.cgroup or "").strip():
        return "cgroup_unknown"
    if _service_cgroup(p.cgroup):
        return "systemd_service"
    code = _ancestor_exclusion(p, procs, protected, stop)
    if code:
        return code
    if p.pid in _agent_tree(agent_pids, kids, procs):
        return "agent_tree"
    for c in _descendants(p.pid, kids, procs):
        if _own_exclusion(procs[c], protected):
            return "child_protected"
    return None


def _safe(fn, *a):
    try:
        return fn(*a)
    except Exception:
        return None


def _merged_at(info):
    v = info.get("merged_at") if isinstance(info, dict) else None
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def find_orphans(procs, now, *, lanes, manager_pids, uid, listening, lane_idle, pr_merged, protected, lane_quiet,
                 agent_pids=(), ambiguous=()):
    """Orphans in lane worktrees: [Orphan], each with `.skip` None (may be reaped) or a reason code.

    procs {pid: Proc}; lanes {lane: worktree path}; protected: list of entries, or None when unreadable;
    pr_merged(lane) -> {"merged_at": epoch} or None; ambiguous: lanes whose root is not trustworthy."""
    stop = {1} | set(manager_pids)
    kids = _children_map(procs)
    out = []
    for p in procs.values():
        kind = _kind(p.comm)
        if not kind or p.uid != uid or p.ppid not in stop or p.pid in stop:
            continue
        lane = _lane_of(p.cwd, lanes)
        if lane is None:
            continue
        age = now - p.start
        merged_at = _merged_at(_safe(pr_merged, lane)) if age >= MERGED_MIN_AGE else None
        merged = merged_at is not None and p.start < merged_at
        if age < (MERGED_MIN_AGE if merged else MIN_AGE):
            continue
        listens = _safe(listening, p.pid)
        if listens is True and not merged:
            continue
        skip = (vet(p, procs, kids, protected, stop, agent_pids)
                or _skip(p, procs, kids, lane, listens, merged, ambiguous, listening, lane_idle, lane_quiet))
        out.append(Orphan(p, kind, lane, os.path.basename(lanes[lane].rstrip("/")), age, merged, skip))
    return sorted(out, key=lambda o: o.pid)


def _skip(p, procs, kids, lane, listens, merged, ambiguous, listening, lane_idle, lane_quiet):
    if lane in ambiguous:
        return "lane_ambiguous"
    if listens is None:
        return "listening_unknown"
    if listens is True:
        return "merged_listening"      # only reachable under the merged rule: alert only, never signalled
    for c in _descendants(p.pid, kids, procs):
        if _safe(listening, c) is not False:
            return "child_listening"
    idle = _safe(lane_idle, lane)
    if idle is False:
        return "lane_busy"
    if idle is not True:
        return "lane_unknown"
    quiet = _safe(lane_quiet, lane)
    if quiet is False:
        return "lane_active"
    return None if quiet is True else "lane_unknown"


def read_protected(path):
    """Entries of the protected list (one per line, # comments), or None when it cannot be read or understood.

    `~`, `$HOME` and `${HOME}` are expanded. An entry that looks like a path (has a `/`, or starts with `~` or `$`)
    must be absolute after that, and a `pid:` entry must be `pid:N` or `pid:N@startticks`; anything else means None,
    so nothing is reaped."""
    if not path:
        return None
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    home = os.path.expanduser("~")
    out = []
    for raw in lines:
        e = raw.strip()
        if not e or e.startswith("#"):
            continue
        if e.startswith("pid:"):
            pid, _, ticks = e[4:].partition("@")
            if not pid.strip().isdigit() or (ticks and not ticks.strip().isdigit()):
                return None
            out.append(e)
        elif "/" in e or e.startswith(("~", "$")):
            x = os.path.expanduser(e.replace("${HOME}", home).replace("$HOME", home))
            if not x.startswith("/") or "/../" in x + "/" or "$" in x:
                return None
            out.append(os.path.normpath(x))
        else:
            out.append(e)
    return out


# ---- acting ----

def default_guard(pid, *, getpid=os.getpid, getppid=os.getppid, getpgrp=os.getpgrp, getpgid=os.getpgid):
    """True when this pid must never be signalled: the watchdog itself, its parent, its process group."""
    try:
        return pid in (getpid(), getppid(), getpgrp()) or getpgid(pid) == getpgrp()
    except Exception:
        return True


class _Handle:
    def __init__(self, fd):
        self.fd = fd

    def send(self, sig):
        signal.pidfd_send_signal(self.fd, sig)

    def close(self):
        os.close(self.fd)


def open_handle(pid):
    """A pidfd for the pid (it pins the process we verify), or None where the kernel or Python lacks it."""
    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        return None
    return _Handle(os.pidfd_open(pid))


def _valid_pid(pid):
    return isinstance(pid, int) and not isinstance(pid, bool) and pid > 1


def _recheck(o, c, idle):
    """None when the process is still exactly what we vetted, else a skip code (without the `skip_` prefix)."""
    try:
        cur = c["read_proc"](o.pid)
        if cur is None:
            return "gone"
        if (cur.uid != c["uid"] or cur.start_ticks != o.start_ticks or cur.ppid != o.ppid or cur.cwd != o.cwd
                or _kind(cur.comm) != o.kind):
            return "changed"
        procs = c["table"]()
        p = procs.get(o.pid)
        if p is None:
            return "gone"
        kids = _children_map(procs)
        stop = {1} | set(c["manager_pids"])
        code = vet(p, procs, kids, c["protected"](), stop, c["agent_pids"])
        if code:
            return code
        if c["listening"](o.pid) is not False:
            return "changed"
        for ch in _descendants(o.pid, kids, procs):
            if c["listening"](ch) is not False:
                return "child_listening"
        i = idle(o.lane)
        if i is not True:
            return "lane_busy" if i is False else "lane_unknown"
        q = c["lane_quiet"](o.lane)
        if q is not True:
            return "lane_active" if q is False else "lane_unknown"
    except Exception:
        return "changed"
    return None


def _signal(o, sig, c, idle):
    """None when sent, 'gone' when it was already gone, else a skip code. The pidfd is opened first, then the
    final re-read, then the signal goes through the pidfd (or kill when none)."""
    h = None
    if c["handle"]:
        try:
            h = c["handle"](o.pid)
        except ProcessLookupError:
            return "gone"
        except Exception:
            h = None
    try:
        why = _recheck(o, c, idle)
        if why:
            return why
        try:
            (h.send if h else (lambda s: c["kill"](o.pid, s)))(sig)
        except ProcessLookupError:
            return "exited"
        except Exception:
            return "signal_failed"
        return None
    finally:
        if h:
            try:
                h.close()
            except Exception:
                pass


def act(orphans, *, enabled, read_proc, table, protected, agent_pids, listening, lane_idle, lane_quiet, kill, sleep,
        manager_pids, uid, lane_idle_fresh=None, handle=None, guard=default_guard):
    """{pid: code}. Codes: would_reap, reaped (gone after TERM), killed (needed KILL), skip_<reason>.

    `protected` is a callable (the list is read again before each signal); `lane_idle` may be cached, the check
    before KILL uses `lane_idle_fresh` when given."""
    c = dict(read_proc=read_proc, table=table, protected=protected, agent_pids=agent_pids, listening=listening,
             lane_quiet=lane_quiet, kill=kill, manager_pids=manager_pids, uid=uid, handle=handle)
    res, sent = {}, []
    for o in orphans:
        if o.skip:
            res[o.pid] = "skip_" + o.skip
        elif not enabled:
            res[o.pid] = "would_reap"
        elif not _valid_pid(o.pid) or _safe_guard(guard, o.pid):
            res[o.pid] = "skip_pid_guard"
        else:
            r = _signal(o, signal.SIGTERM, c, lane_idle)
            if r is None:
                sent.append(o)
            else:
                res[o.pid] = "reaped" if r == "exited" else "skip_" + r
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
        r = _signal(o, signal.SIGKILL, c, lane_idle_fresh or lane_idle)
        res[o.pid] = "killed" if r is None else "reaped" if r == "exited" else "skip_" + r
    return res


def _safe_guard(guard, pid):
    try:
        return bool(guard(pid))
    except Exception:
        return True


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
        cpu = int(rest[11]) + int(rest[12])
        uid = os.stat(d).st_uid
    except (OSError, ValueError, IndexError):
        return None

    def text(name):
        try:
            return _read(os.path.join(d, name)).decode("utf-8", "replace").replace("\0", " ").strip()
        except OSError:
            return None     # unknown, not empty: the safety checks skip such a process
    try:
        cwd = os.readlink(os.path.join(d, "cwd"))
    except OSError:
        cwd = None
    return Proc(pid, ppid, uid, btime + ticks / clk_tck, ticks, pages * page_size // 1024, comm, cwd,
                text("cmdline"), text("cgroup"), cpu)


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
    """Inodes of sockets that count as listening: TCP in LISTEN state, UDP with a bound port, unix sockets in
    state 01 (v4 and v6 tables). OSError when any table is unreadable."""
    out = set()
    for name in ("tcp", "tcp6", "udp", "udp6", "unix"):
        lines = _read(os.path.join(root, "net", name)).decode("ascii", "replace").splitlines()[1:]
        for line in lines:
            f = line.split()
            if name == "unix":
                if len(f) > 6 and f[5] == "01":
                    out.add(int(f[6]))
            elif len(f) > 9:
                if name.startswith("tcp"):
                    hit = f[3] == "0A"
                else:
                    hit = int(f[1].rsplit(":", 1)[-1], 16) != 0
                if hit:
                    out.add(int(f[9]))
    return out


def listening(pid, root="/proc"):
    """True/False: does the process hold a listening socket (TCP, bound UDP, unix). None when that cannot be told,
    including any fd link that cannot be read (other than one that closed meanwhile)."""
    try:
        inodes = listening_inodes(root)
        d = os.path.join(root, str(pid), "fd")
        names = os.listdir(d)
    except (OSError, ValueError):
        return None
    for n in names:
        try:
            link = os.readlink(os.path.join(d, n))
        except FileNotFoundError:
            continue
        except OSError:
            return None
        if link.startswith("socket:[") and link.endswith("]") and link[8:-1].isdigit() and int(link[8:-1]) in inodes:
            return True
    return False
