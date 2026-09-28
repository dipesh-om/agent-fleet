import json
import os
import shlex
import subprocess
import time

from tests.helpers import FleetTestCase


def wait_for(fn, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.1)
    return fn()


class SupervisorTests(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import supervisor, tmux
        self.sup, self.tmux = supervisor, tmux
        self.cwd = os.path.join(self.fleet.home, "repo")
        os.makedirs(self.cwd)

    @staticmethod
    def words(cmd):
        return shlex.split(cmd)

    def rec(self, **kw):
        r = {"name": "myapp/api", "cwd": self.cwd, "prompt": "Read and follow your brief: /x/b.md"}
        r.update(kw)
        return self.sup.register(r)

    def test_register_keeps_session_id(self):
        a = self.rec()
        b = self.rec(rc="api")
        self.assertEqual(a["session_id"], b["session_id"])
        self.assertEqual(self.sup.get("myapp/api")["rc"], "api")
        self.assertEqual(len(self.sup.all_sessions()), 1)
        self.sup.unregister("myapp/api")
        self.assertIsNone(self.sup.get("myapp/api"))

    def test_launch_cmd_new_then_resume(self):
        r = self.rec()
        sid = r["session_id"]
        c = self.sup.launch_cmd(r)
        self.assertEqual(self.words(c)[-3:], ["--session-id", sid, "Read and follow your brief: /x/b.md"])
        from fleetlib import paths
        d = paths.claude_project_dir(self.cwd)
        os.makedirs(d)
        open(os.path.join(d, sid + ".jsonl"), "w").close()
        c = self.sup.launch_cmd(r)
        self.assertEqual(self.words(c)[-2:], ["--resume", sid])
        self.assertNotIn("Read and follow", c)
        self.assertNotIn("--session-id", c)

    def test_launch_cmd_quotes_odd_paths(self):
        cwd = "/tmp/it's here"
        r = self.sup.register({"name": "odd", "cwd": cwd})
        parts = shlex.split(self.sup.launch_cmd(r))
        self.assertEqual(parts[:3], ["cd", cwd, "&&"])

    def test_launch_cmd_env_and_flags(self):
        r = self.rec(env={"CLAUDE_CODE_SUBAGENT_MODEL": "sonnet"}, rc="api",
                     mode="auto", model="sonnet")
        w = self.words(self.sup.launch_cmd(r))
        self.assertIn("CLAUDE_CODE_SUBAGENT_MODEL=sonnet", w)
        for a, b in (("--remote-control", "api"), ("--permission-mode", "auto"), ("--model", "sonnet")):
            self.assertEqual(w[w.index(a) + 1], b)
        plain = self.sup.launch_cmd(self.rec(env={}, rc=None, mode=None, model=None))
        for f in ("--model", "--permission-mode", "--remote-control", "env "):
            self.assertNotIn(f, plain)

    def test_sync_creates_and_restarts(self):
        self.rec()
        self.assertEqual(self.sup.sync(), ["myapp/api: created"])
        self.assertTrue(wait_for(lambda: self.tmux.windows().get("myapp/api")))
        log = wait_for(lambda: self.fleet.stub_log("claude"))
        self.assertIn("--session-id", log[0])
        sid = self.sup.get("myapp/api")["session_id"]
        self.assertEqual(self.sup.state("myapp/api"), "running")
        self.assertEqual(self.sup.sync(), [])
        subprocess.run(["pkill", "-f", "stubs/claude.*" + sid])
        self.assertTrue(wait_for(lambda: self.tmux.windows().get("myapp/api") is False))
        self.assertEqual(self.sup.state("myapp/api"), "exited")
        self.assertEqual(self.sup.sync(), ["myapp/api: restarted"])
        self.assertTrue(wait_for(lambda: self.tmux.windows().get("myapp/api")))
        self.assertEqual(self.sup.sync(), [])

    def test_skip_missing_dir(self):
        self.rec(cwd="/nonexistent/x")
        self.assertEqual(self.sup.sync(), ["myapp/api: SKIP (missing dir)"])

    def test_disabled_not_started(self):
        self.rec()
        self.sup.set_enabled("myapp/api", False)
        self.assertEqual(self.sup.sync(), [])
        self.assertEqual(self.sup.state("myapp/api"), "disabled")
        self.assertNotIn("myapp/api", self.tmux.windows())

    def test_stop_kills_window(self):
        self.rec()
        self.sup.sync()
        wait_for(lambda: self.tmux.windows().get("myapp/api"))
        self.sup.stop("myapp/api")
        self.assertNotIn("myapp/api", self.tmux.windows())
        self.assertEqual(self.sup.state("myapp/api"), "down")

    def test_input_box_and_busy(self):
        pane = "old\n❯ old prompt\nstuff\n❯ typed text\n"
        self.assertEqual(self.tmux.input_box(pane), "typed text")
        self.assertEqual(self.tmux.input_box("nothing"), "")
        self.assertTrue(self.tmux.is_busy("x\nesc to interrupt\n"))
        self.assertFalse(self.tmux.is_busy("idle\n"))

    def test_send_and_capture(self):
        self.rec()
        self.sup.sync()
        wait_for(lambda: self.tmux.windows().get("myapp/api"))
        wait_for(lambda: "❯" in self.tmux.capture("myapp/api"))
        self.tmux.send_literal("myapp/api", "hello there")
        self.tmux.send_keys("myapp/api", "Enter")
        inp = os.path.join(self.fleet.home, ".stub", "claude.input")

        def got():
            try:
                with open(inp) as f:
                    return "hello there" in f.read()
            except OSError:
                return False
        self.assertTrue(wait_for(got))
