"""Test harness: isolated HOME, stub claude/gh on PATH, private tmux server."""
import contextlib
import json
import os
import shutil
import signal
import sys
import subprocess
import tempfile
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STUBS = os.path.join(REPO, "tests", "stubs")
FAKECLOCK = os.path.join(REPO, "tests", "fakeclock")


def _fake_clock():
    """FLEET_TEST_NOW_UTC=2026-10-22T10:17:00 runs the suite as if it were that UTC time, in this process and in every
    process the tests start, so a time-of-day dependency shows up on any day: `FLEET_TEST_NOW_UTC=... python3 -m unittest`."""
    want = os.environ.get("FLEET_TEST_NOW_UTC")
    if want and "FLEET_TEST_OFFSET" not in os.environ:
        from datetime import datetime, timezone
        os.environ["FLEET_TEST_OFFSET"] = repr(datetime.fromisoformat(want).replace(tzinfo=timezone.utc).timestamp() - time.time())
    off = float(os.environ.get("FLEET_TEST_OFFSET") or 0)
    if off and not getattr(time, "_fleet_faked", False):
        real = time.time
        time.time = lambda: real() + off
        time._fleet_faked = True
    return off


# PyYAML may sit in the user site (pip install --user), which the tests' temporary HOME hides from subprocesses
_YAML_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__import__("yaml").__file__)))
_REAL_TIME = time.time  # the unshifted clock, for comparing with file times
_FAKE_OFFSET = _fake_clock()


class FleetEnv:
    def __init__(self):
        self.home = None
        self.env = {}
        self._tmp = None

    def __enter__(self):
        self._tmp = tempfile.mkdtemp(prefix="fleet-home-")
        self.home = os.path.realpath(self._tmp)
        self.env = {
            "HOME": self.home,
            "PATH": STUBS + ":/usr/bin:/bin",
            "FLEET_TMUX_SOCKET": "fleet-test-%d" % os.getpid(),
            "FLEET_TMUX_SESSION": "fleet",
            "PYTHONPATH": os.path.join(REPO, "lib") + os.pathsep + _YAML_DIR,
            "LANG": "C.UTF-8",
        }
        if _FAKE_OFFSET:
            self.env["PYTHONPATH"] += os.pathsep + FAKECLOCK
            self.env["FLEET_TEST_OFFSET"] = repr(_FAKE_OFFSET)
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def _pane_pids(self):
        """Pane processes of the private tmux server and all their descendants."""
        sock = self.env["FLEET_TMUX_SOCKET"]
        try:
            out = subprocess.run(["tmux", "-L", sock, "list-panes", "-a", "-F", "#{pane_pid}"],
                                 capture_output=True, text=True).stdout.split()
            ps = subprocess.run(["ps", "-eo", "pid=,ppid="], capture_output=True, text=True).stdout
        except OSError:
            return []
        kids = {}
        for line in ps.splitlines():
            parts = line.split()
            if len(parts) == 2:
                kids.setdefault(int(parts[1]), []).append(int(parts[0]))
        found, stack = [], [int(x) for x in out if x.isdigit()]
        while stack:
            pid = stack.pop()
            if pid not in found:
                found.append(pid)
                stack.extend(kids.get(pid, []))
        return found

    @staticmethod
    def _alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        try:  # a zombie is as good as gone
            with open("/proc/%d/stat" % pid) as f:
                return f.read().rsplit(")", 1)[1].split()[0] != "Z"
        except (OSError, IndexError):
            return True

    def close(self):
        if self.env:
            sock = self.env["FLEET_TMUX_SOCKET"]
            pids = self._pane_pids()
            try:
                subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True)
            except OSError:
                pass  # tmux not installed
            try:
                os.unlink(os.path.join(os.environ.get("TMUX_TMPDIR", "/tmp"), "tmux-%d" % os.getuid(), sock))
            except OSError:
                pass
            end = time.time() + 3
            while time.time() < end and any(self._alive(p) for p in pids):
                time.sleep(0.05)
            for pid in pids:
                if self._alive(pid):
                    for kill in (lambda: os.getpgid(pid) != os.getpgrp() and os.killpg(os.getpgid(pid), signal.SIGKILL),
                                 lambda: os.kill(pid, signal.SIGKILL)):
                        try:
                            kill()
                            break
                        except OSError:
                            continue
            end = time.time() + 2
            while time.time() < end and any(self._alive(p) for p in pids):
                time.sleep(0.05)
        if self._tmp:
            shutil.rmtree(self._tmp, ignore_errors=True)
            self._tmp = None

    @contextlib.contextmanager
    def patch(self):
        saved = dict(os.environ)
        os.environ.update(self.env)
        lib = os.path.join(REPO, "lib")
        added = lib not in sys.path
        if added:
            sys.path.insert(0, lib)
        try:
            yield self
        finally:
            if added and lib in sys.path:
                sys.path.remove(lib)
            os.environ.clear()
            os.environ.update(saved)

    def run(self, cmd, input=None):
        cmd = list(cmd)
        if os.sep not in cmd[0]:
            cmd[0] = os.path.join(REPO, "bin", cmd[0])
        return subprocess.run(cmd, env=self.env, input=input, capture_output=True, text=True)

    def _stub_dir(self):
        d = os.path.join(self.home, ".stub")
        os.makedirs(d, exist_ok=True)
        return d

    def stub_log(self, name):
        try:
            with open(os.path.join(self._stub_dir(), name + ".log")) as f:
                return [json.loads(x) for x in f.read().splitlines() if x]
        except OSError:
            return []

    def set_stub(self, name, stdout="", code=0, when=None):
        with open(os.path.join(self._stub_dir(), name + ".replies"), "a") as f:
            f.write(json.dumps({"when": when, "stdout": stdout, "code": code}) + "\n")

    def tmux(self, *args):
        return subprocess.run(["tmux", "-L", self.env["FLEET_TMUX_SOCKET"], *args],
                              env=self.env, capture_output=True, text=True)


class FleetTestCase(unittest.TestCase):
    """Base class: self.fleet is a FleetEnv (also patched into os.environ)."""

    def setUp(self):
        self.fleet = FleetEnv().__enter__()
        self._patch = self.fleet.patch()
        self._patch.__enter__()
        self.addCleanup(self._teardown)

    def digests_off(self):
        """Write a config with `digest: []`: the default digests (10:00 and 18:00 UTC) add an event to any tick run in those hours."""
        from fleetlib import paths
        os.makedirs(os.path.dirname(paths.config_path()), exist_ok=True)
        with open(paths.config_path(), "w") as f:
            f.write("digest: []\n")

    def _teardown(self):
        self._patch.__exit__(None, None, None)
        self.fleet.close()
