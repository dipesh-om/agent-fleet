"""Test harness: isolated HOME, stub claude/gh on PATH, private tmux server."""
import contextlib
import json
import os
import shutil
import sys
import subprocess
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STUBS = os.path.join(REPO, "tests", "stubs")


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
            "PYTHONPATH": os.path.join(REPO, "lib"),
            "LANG": "C.UTF-8",
        }
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def close(self):
        if self.env:
            sock = self.env["FLEET_TMUX_SOCKET"]
            try:
                subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True)
            except OSError:
                pass  # tmux not installed
            try:
                os.unlink(os.path.join(os.environ.get("TMUX_TMPDIR", "/tmp"), "tmux-%d" % os.getuid(), sock))
            except OSError:
                pass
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

    def _teardown(self):
        self._patch.__exit__(None, None, None)
        self.fleet.close()
