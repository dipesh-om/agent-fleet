import json
import os
import shlex
import subprocess
import sys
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
        from fleetlib import paths, supervisor, tmux
        self.sup, self.tmux, self.paths = supervisor, tmux, paths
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

    def test_register_keeps_paused_by(self):
        self.rec()
        self.sup.update("myapp/api", {"enabled": False, "paused_by": "manual"})
        r = self.rec(model="opus", enabled=False)
        self.assertEqual(r["paused_by"], "manual")
        self.assertEqual(self.sup.get("myapp/api")["paused_by"], "manual")
        self.assertEqual(self.sup.get("myapp/api")["model"], "opus")

    def test_concurrent_writers_lose_nothing(self):
        code = ("import sys\nfrom fleetlib import supervisor\n"
                "for i in range(40):\n"
                "    supervisor.register({'name': 'p/%s%d' % (sys.argv[1], i), 'cwd': '/x'})\n")
        procs = [subprocess.Popen([sys.executable, "-c", code, tag], env=self.fleet.env)
                 for tag in ("a", "b", "c")]
        for pr in procs:
            self.assertEqual(pr.wait(timeout=60), 0)
        self.assertEqual(len(self.sup.all_sessions()), 120)
        state = os.path.dirname(self.paths.sessions_path())
        self.assertEqual([f for f in os.listdir(state) if f.endswith(".tmp")], [])

    def test_writers_refuse_a_corrupt_registry(self):
        self.rec()
        path = self.paths.sessions_path()
        with open(path, "w") as f:
            f.write('{"sessions": [ {"na')
        self.assertEqual(self.sup.all_sessions(), [])  # readers degrade
        for call in (lambda: self.rec(), lambda: self.sup.unregister("myapp/api"),
                     lambda: self.sup.set_enabled("myapp/api", False),
                     lambda: self.sup.update("myapp/api", {"a": 1})):
            with self.assertRaises(self.sup.RegistryError):
                call()
        with open(path) as f:
            self.assertEqual(f.read(), '{"sessions": [ {"na')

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
        odd = os.path.join(self.fleet.home, "it's here")
        os.makedirs(odd)
        prompt = "Read and follow your brief: %s/b.md" % odd
        r = self.sup.register({"name": "odd", "cwd": odd, "prompt": prompt, "rc": "my track's",
                               "env": {"FLEET_X": "a b'c"}})
        out = os.path.join(self.fleet.home, "argv.txt")
        cmd = self.sup.launch_cmd(r).replace("claude", 'sh -c \'printf "%s\\n" "$PWD" "$FLEET_X" "$@" > \'' + shlex.quote(out) + " sh", 1)
        subprocess.run(["bash", "-c", cmd], env=self.fleet.env, check=True)
        with open(out) as f:
            lines = f.read().splitlines()
        self.assertEqual(lines[0], odd)
        self.assertEqual(lines[1], "a b'c")
        self.assertIn("my track's", lines)
        self.assertEqual(lines[-1], prompt)

    def test_resume_with_odd_cwd(self):
        from fleetlib import paths
        odd = os.path.join(self.fleet.home, "it's here")
        os.makedirs(odd)
        r = self.sup.register({"name": "odd", "cwd": odd, "prompt": "p"})
        d = paths.claude_project_dir(odd)
        os.makedirs(d)
        open(os.path.join(d, r["session_id"] + ".jsonl"), "w").close()
        w = self.words(self.sup.launch_cmd(r))
        self.assertEqual(w[-2:], ["--resume", r["session_id"]])
        self.assertNotIn("p", w[-1:])

    def test_exact_window_targets(self):
        self.rec()
        self.sup.sync()
        wait_for(lambda: self.tmux.windows().get("myapp/api"))
        self.tmux.kill_window("myapp")
        self.assertIn("myapp/api", self.tmux.windows())
        self.assertEqual(self.tmux.capture("myapp"), "")
        self.tmux.kill_window("myapp/api")
        self.assertNotIn("myapp/api", self.tmux.windows())

    def test_launch_cmd_effort_only_when_set(self):
        w = self.words(self.sup.launch_cmd(self.rec(model="sonnet", effort="medium")))
        self.assertEqual(w[w.index("--effort") + 1], "medium")
        self.assertEqual(w.index("--effort"), w.index("--model") + 2)
        self.assertNotIn("--effort", self.sup.launch_cmd(self.rec(effort=None)))
        self.assertNotIn("--effort", self.sup.launch_cmd(self.rec()))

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


class SessionUmaskTests(FleetTestCase):
    """Fleet's own files are private (umask 077), but what a session creates is 0644 (bind mounts)."""

    def setUp(self):
        super().setUp()
        from fleetlib import supervisor, tmux
        self.sup, self.tmux = supervisor, tmux
        self.cwd = os.path.join(self.fleet.home, "repo")
        os.makedirs(self.cwd)

    def rec(self, **kw):
        return self.sup.register({"name": "myapp/api", "cwd": self.cwd, "prompt": "Read and follow: /x/b.md", **kw})

    def test_launch_cmd_sets_umask_after_cd(self):
        c = self.sup.launch_cmd(self.rec())
        self.assertTrue(c.startswith("cd %s && umask 022 && claude " % self.tmux.sq(self.cwd)), c)
        c = self.sup.launch_cmd(self.rec(env={"A": "b"}))
        self.assertIn(" && umask 022 && env 'A=b' claude", c)

    def test_session_files_are_0644(self):
        out = os.path.join(self.cwd, "made-by-track")
        self.rec(env={"STUB_TOUCH": out})
        r = self.fleet.run(["fleet-supervisor", "sync"])  # bin/ sets umask 077; tmux inherits it
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(wait_for(lambda: os.path.exists(out)))
        self.assertEqual(os.stat(out).st_mode & 0o777, 0o644)

    def test_relaunched_session_files_0644(self):
        out = os.path.join(self.cwd, "made-after-restart")
        self.rec(env={"STUB_TOUCH": out})
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        self.tmux.ensure_server()
        self.tmux.new_window("myapp/api", self.cwd, "exec bash -l")
        self.assertTrue(wait_for(lambda: "myapp/api" in self.tmux.windows()))
        self.assertEqual(self.sup.sync(), ["myapp/api: restarted"])
        self.assertTrue(wait_for(lambda: os.path.exists(out)))
        self.assertEqual(os.stat(out).st_mode & 0o777, 0o644)

    def test_docs_explain_the_split(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(here, "docs", "concepts.md")) as f:
            t = f.read()
        self.assertIn("## File permissions", t)
        self.assertIn("umask 022", t)
