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
    """(record name, exact target) of every adopted record."""
    try:
        with open(paths.sessions_path()) as f:
            recs = json.load(f)["sessions"]
        return [(s["name"], s["tmux_target"]) for s in recs if s.get("adopted") and s.get("tmux_target")]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []


def adopted_target(name):
    """The stored tmux target of an adopted record, else None."""
    return dict(_adopted()).get(name)


def _target(name):
    # "=" forces exact matching; plain names match by prefix (myapp -> myapp/api).
    # An adopted session lives wherever it already was: its record stores the target.
    return adopted_target(name) or f"={session()}:={name}"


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
    for n, target in adopted:  # windows of other tmux sessions, found by their stored target
        out.pop(n, None)
        pid = window_pid(*target.replace("=", "").split(":", 1))
        if pid is not None:
            out[n] = has_claude(pid, kids, comm)
    return out


def window_matches(sess, window):
    """[(pane pid, pane count)] of every window with exactly this name in that tmux session.

    Matched in Python: tmux target syntax falls back to prefix matching for some commands."""
    r = tmux("list-windows", "-t", "=" + sess, "-F", "#{window_name}\t#{pane_pid}\t#{window_panes}")
    if r.returncode != 0:
        return []
    out = []
    for line in r.stdout.splitlines():
        n, _, rest = line.partition("\t")
        pid, _, panes = rest.partition("\t")
        if n == window and pid.strip().isdigit() and panes.strip().isdigit():
            out.append((int(pid), int(panes)))
    return out


def window_pid(sess, window):
    """Pane pid of the window with exactly this name in that tmux session, else None."""
    m = window_matches(sess, window)
    return m[0][0] if m else None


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
