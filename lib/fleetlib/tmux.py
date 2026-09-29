"""Thin tmux layer. Uses a private server when $FLEET_TMUX_SOCKET is set."""
import json
import os
import re
import shutil
import subprocess
import time

from . import paths


def sq(s):
    return "'" + s.replace("'", "'\\''") + "'"


def session():
    return os.environ.get("FLEET_TMUX_SESSION") or "fleet"


def tmux(*args):
    cmd = ["tmux"]
    sock = os.environ.get("FLEET_TMUX_SOCKET")
    if sock:
        cmd += ["-L", sock]
    return subprocess.run(cmd + [str(a) for a in args], capture_output=True, text=True)


_TARGET_RE = re.compile(r"^([^:=\s.]+):([^:=\s.][^:\s.]*)$")


def parse_target(text):
    """(session, window) for a well-formed `session:window`, else None."""
    m = _TARGET_RE.match(text) if isinstance(text, str) else None
    return m.groups() if m else None


def exact_target(sess, window):
    return f"={sess}:={window}"


def _adopted():
    """[(record name, exact target, window id or None)] of every adopted record."""
    try:
        with open(paths.sessions_path()) as f:
            recs = json.load(f)["sessions"]
        return [(s["name"], s["tmux_target"], s.get("window_id")) for s in recs
                if s.get("adopted") and s.get("tmux_target")]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []


def adopted_target(name):
    """The stored tmux target of an adopted record, else None."""
    return next((t for n, t, _ in _adopted() if n == name), None)


def _target(name):
    # "=" forces exact matching; plain names match by prefix (myapp -> myapp/api).
    # An adopted session lives wherever it already was. Its record stores the window id, which no
    # rename or same-named replacement can inherit; without one (older record) the exact name is used.
    for n, target, wid in _adopted():
        if n == name:
            # "=<session>:@N": tmux refuses the id if that window is not in that session
            return f"={target.replace('=', '').partition(':')[0]}:{wid}" if wid and ":" in target else wid or target
    return f"={session()}:={name}"


def server_up():
    return tmux("has-session", "-t", "=" + session()).returncode == 0


def ensure_server():
    if server_up():
        return
    args = ["new-session", "-d", "-s", session()]
    if os.environ.get("FLEET_TMUX_SOCKET") or not shutil.which("systemd-run"):
        tmux(*args)
    else:
        # Own scope, or a oneshot systemd unit's cgroup cleanup kills the server.
        r = subprocess.run(["systemd-run", "--user", "--scope", "--quiet", "tmux", *args],
                           capture_output=True, text=True)
        if r.returncode != 0:
            tmux(*args)
    end = time.time() + 3
    while time.time() < end and not server_up():
        time.sleep(0.05)


def proc_tree():
    """pid -> (ppid, comm) for every process, plus a children index."""
    r = subprocess.run(["ps", "-eo", "pid=,ppid=,comm="], capture_output=True, text=True)
    kids, comm = {}, {}
    for line in r.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        comm[pid] = parts[2].strip()
        kids.setdefault(ppid, []).append(pid)
    return kids, comm


def has_claude(pane_pid, kids, comm):
    """Is Claude running anywhere under this pane?

    pane_current_command reports the pane's own process, which for windows
    created as `bash -lc '<cmd>; exec bash -l'` is bash -- Claude is its
    child. Checking only that command reports a perfectly healthy session
    as exited.
    """
    stack, seen = [pane_pid], set()
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        if "claude" in comm.get(pid, ""):
            return True
        stack.extend(kids.get(pid, []))
    return False


def windows():
    """window name -> True if Claude is alive in it."""
    r = tmux("list-windows", "-t", "=" + session(), "-F", "#{window_name}\t#{pane_pid}")
    adopted = _adopted()
    if r.returncode != 0 and not adopted:
        return {}
    kids, comm = proc_tree()
    out = {}
    for line in (r.stdout.strip().splitlines() if r.returncode == 0 else []):
        if "\t" not in line:
            continue
        n, pid = line.split("\t", 1)
        try:
            out[n] = has_claude(int(pid), kids, comm)
        except ValueError:
            out[n] = False
    for n, target, wid in adopted:  # windows of other tmux sessions, found by their stored target
        out.pop(n, None)
        state, row = adopted_window(target, wid)
        if state == "ok":
            out[n] = has_claude(row[0], kids, comm)
    return out


def _rows(sess):
    r = tmux("list-windows", "-t", "=" + sess, "-F", "#{window_name}\t#{pane_pid}\t#{window_panes}\t#{window_id}")
    if r.returncode != 0:
        return None
    out = []
    for line in r.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 4 and parts[1].strip().isdigit() and parts[2].strip().isdigit():
            out.append((parts[0], int(parts[1]), int(parts[2]), parts[3].strip()))
    return out


def window_matches(sess, window):
    """[(pane pid, pane count, window id)] of every window with exactly this name in that tmux session.

    Matched in Python: tmux target syntax falls back to prefix matching for some commands."""
    return [(pid, panes, wid) for n, pid, panes, wid in (_rows(sess) or []) if n == window]


def adopted_window(target, wid):
    """("ok", (pid, panes, id)) | ("changed", None) | ("gone", None) for an adopted record's window.

    With a stored window id only that very window counts; a same-named replacement is "changed"."""
    sess, _, win = target.replace("=", "").partition(":")
    rows = _rows(sess)
    if rows is None:
        return "gone", None
    if wid:
        for n, pid, panes, i in rows:
            if i == wid:
                return "ok", (pid, panes, i)
        return ("changed" if any(n == win for n, *_ in rows) else "gone"), None
    hits = [(pid, panes, i) for n, pid, panes, i in rows if n == win]
    return ("ok", hits[0]) if hits else ("gone", None)


def window_state(name):
    """None for a normal record; "ok", "changed" or "gone" for an adopted one."""
    for n, target, wid in _adopted():
        if n == name:
            return adopted_window(target, wid)[0]
    return None


def window_pid(sess, window):
    """Pane pid of the window with exactly this name in that tmux session, else None."""
    m = window_matches(sess, window)
    return m[0][0] if m else None


def pane_id(sess, window):
    """The pane id (%N) of the window with exactly this name, else None."""
    r = tmux("list-windows", "-t", "=" + sess, "-F", "#{window_name}\t#{pane_id}")
    if r.returncode != 0:
        return None
    for line in r.stdout.splitlines():
        n, _, pid = line.partition("\t")
        if n == window:
            return pid.strip() or None
    return None


def window_of_pane(sess, pane):
    """The name of the window holding pane id `pane` (e.g. %3) in the fleet tmux server, else None.

    A caller inside some other tmux server ($TMUX names a different socket) is not one of ours: pane
    ids repeat between servers."""
    if not pane:
        return None
    theirs = (os.environ.get("TMUX") or "").split(",")[0]
    if theirs:
        mine = tmux("display-message", "-p", "#{socket_path}")
        if mine.returncode != 0 or mine.stdout.strip() != theirs:
            return None
    r = tmux("list-panes", "-s", "-t", "=" + sess, "-F", "#{pane_id}\t#{window_name}")
    if r.returncode != 0:
        return None
    for line in r.stdout.splitlines():
        pid, _, name = line.partition("\t")
        if pid == pane:
            return name or None
    return None


def capture(name, lines=200, escapes=False):
    """Pane text; with escapes=True it keeps the SGR attributes (dim, colours)."""
    r = tmux("capture-pane", "-p", *(["-e"] if escapes else []), "-S", f"-{int(lines)}", "-t", _target(name))
    return r.stdout if r.returncode == 0 else ""


def send_literal(name, text):
    return tmux("send-keys", "-t", _target(name), "-l", "--", text)


def send_keys(name, *keys):
    return tmux("send-keys", "-t", _target(name), *keys)


def kill_window(name):
    if adopted_target(name):
        return  # never kill a window fleet did not create
    tmux("kill-window", "-t", _target(name))


def new_window(name, cwd, command):
    tmux("new-window", "-d", "-t", "=" + session() + ":", "-n", name, "-c", cwd, "bash", "-lc", command)


def input_box(pane):
    """Text sitting unsent in the prompt, so we never clobber it."""
    # The LAST prompt line is the live input box. Earlier ones are replayed
    # transcript -- after `claude --resume` the pane is full of old prompts,
    # and matching the first one reports unsent text that is not there.
    last = ""
    for line in pane.splitlines():
        t = line.strip()
        if t.startswith("❯"):
            last = t[1:].strip()
    return last


def is_busy(pane):
    return "esc to interrupt" in "\n".join(pane.splitlines()[-15:])
