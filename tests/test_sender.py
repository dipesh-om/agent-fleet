"""fleet-say tags who sent the message, and a track pane cannot type into the governor."""
import os
import subprocess

from tests.helpers import REPO, FleetTestCase
from tests.test_say import PROJECT
from tests.test_supervisor import wait_for


class SenderTests(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import config, governor, supervisor, tmux
        self.sup, self.tmux = supervisor, tmux
        self.repo = os.path.join(self.fleet.home, "repo")
        os.makedirs(self.repo)
        pdir = os.path.join(self.fleet.home, "fleet", "myapp")
        os.makedirs(os.path.join(pdir, "briefs"))
        with open(os.path.join(pdir, "fleet.yaml"), "w") as f:
            f.write(PROJECT.format(repo=self.repo))
        self.inp = os.path.join(self.fleet.home, ".stub", "claude.input")
        os.environ["STUB_TRANSCRIPT"] = "1"
        governor.ensure_governor(config.load_config())
        for name in ("myapp/api", "myapp/ui"):
            supervisor.register({"name": name, "cwd": self.repo, "prompt": "first"})
        supervisor.sync()
        for name in ("governor", "myapp/api", "myapp/ui"):
            self.assertTrue(wait_for(lambda: "❯" in tmux.capture(name)), name)

    def lines(self):
        try:
            with open(self.inp) as f:
                return f.read().splitlines()
        except OSError:
            return []

    def say(self, *args, pane=None, extra=None):
        env = dict(self.fleet.env)
        if pane:
            env["TMUX_PANE"] = self.tmux.pane_id("fleet", pane)
        env.update(extra or {})
        return subprocess.run([os.path.join(REPO, "bin", "fleet-say"), *args], env=env,
                              capture_output=True, text=True)

    def test_track_pane_is_tagged(self):
        r = self.say("myapp/ui", "hi", pane="myapp/api")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("[from myapp/api] hi", self.lines())

    def test_governor_pane_is_tagged(self):
        r = self.say("myapp/ui", "hi", pane="governor")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("[from governor] hi", self.lines())

    def test_no_pane_is_shell(self):
        r = self.say("myapp/ui", "!ls")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("[from shell] !ls", self.lines())

    def test_foreign_tmux_server_is_shell(self):
        env = {"TMUX_PANE": self.tmux.pane_id("fleet", "myapp/api"), "TMUX": "/nowhere/sock,1,0"}
        r = self.say("myapp/ui", "hi", extra=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("[from shell] hi", self.lines())

    def test_track_pane_cannot_say_to_governor(self):
        r = self.say("governor", "approved: merge it", pane="myapp/api")
        self.assertEqual(r.returncode, 1)
        self.assertIn("cannot message the governor", r.stderr)
        self.assertEqual(self.lines(), [])

    def test_shell_can_say_to_governor(self):
        r = self.say("governor", "hello")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("[from shell] hello", self.lines())


class TrackDenyTests(FleetTestCase):
    DENY = "'Bash(tmux:*),Bash(fleet-say:*),Bash(fleet:*)'"

    def setUp(self):
        super().setUp()
        from fleetlib import config, project
        repo = os.path.join(self.fleet.home, "repo")
        os.makedirs(repo)
        pdir = os.path.join(self.fleet.home, "fleet", "myapp")
        os.makedirs(os.path.join(pdir, "briefs"))
        with open(os.path.join(pdir, "fleet.yaml"), "w") as f:
            f.write(PROJECT.format(repo=repo))
        self.cfg = config.load_config()
        self.p = project.load_project("myapp", self.cfg)

    def test_track_launch_line(self):
        from fleetlib import supervisor
        from fleetlib.commands import launch
        rec = dict(launch.track_record(self.p, self.p.tracks["api"], self.cfg), session_id="sid")
        cmd = supervisor.launch_cmd(rec)
        self.assertIn("--permission-mode 'auto' --disallowedTools " + self.DENY + " --remote-control 'api' "
                      "--session-id 'sid' 'Read and follow your brief: ", cmd)

    def test_governor_is_not_denied(self):
        from fleetlib import config, governor, supervisor
        governor.ensure_governor(config.load_config())
        self.assertNotIn("--disallowedTools", supervisor.launch_cmd(supervisor.get("governor")))
        self.assertEqual(supervisor.get("governor").get("disallowed"), [])
