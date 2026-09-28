import json
import os
import stat
import time

from tests.helpers import FleetTestCase
from tests.test_supervisor import wait_for

PROJECT = """\
repo: {repo}
base: main
tracks:
  api: {{ branch: feat-api, brief: briefs/api.md }}
  ui: {{ branch: feat-ui, brief: briefs/ui.md }}
"""

CAP_MSG = "cap reached: 2 nudges to myapp/api in the last hour — tell the human instead"


class SayTests(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import say, supervisor, tmux
        self.say, self.sup, self.tmux = say, supervisor, tmux
        self.repo = os.path.join(self.fleet.home, "repo")
        os.makedirs(self.repo)
        pdir = os.path.join(self.fleet.home, "fleet", "myapp")
        os.makedirs(os.path.join(pdir, "briefs"))
        with open(os.path.join(pdir, "fleet.yaml"), "w") as f:
            f.write(PROJECT.format(repo=self.repo))
        self.inp = os.path.join(self.fleet.home, ".stub", "claude.input")

    def start(self, name="myapp/api"):
        self.sup.register({"name": name, "cwd": self.repo, "prompt": "first"})
        self.sup.sync()
        self.assertTrue(wait_for(lambda: self.tmux.windows().get(name)))
        self.assertTrue(wait_for(lambda: "❯" in self.tmux.capture(name)))

    def lines(self):
        try:
            with open(self.inp) as f:
                return f.read().splitlines()
        except OSError:
            return []

    def wait_lines(self, n):
        self.assertTrue(wait_for(lambda: len(self.lines()) >= n), self.lines())
        return self.lines()

    def cli(self, *args):
        return self.fleet.run(["fleet-say", *args])

    def read_say(self):
        from fleetlib import paths
        try:
            with open(os.path.join(paths.state_dir(), "say.json")) as f:
                return json.load(f)
        except OSError:
            return {}

    def test_no_draft_sends_exactly_the_message(self):
        self.start()
        r = self.cli("myapp/api", "please redo task 3")
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stdout)
        self.assertEqual(self.wait_lines(1), ["please redo task 3"])

    def test_plain_track_name_resolves(self):
        self.start()
        self.assertEqual(self.cli("api", "hi there").returncode, 0)
        self.assertEqual(self.wait_lines(1), ["hi there"])

    def test_draft_is_cleared_and_quoted(self):
        self.start()
        self.tmux.send_literal("myapp/api", "half typed")
        self.assertTrue(wait_for(lambda: self.tmux.input_box(self.tmux.capture("myapp/api")) == "half typed"))
        r = self.cli("myapp/api", "check the tests")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.wait_lines(1), ['(Your unsent draft was: "half typed") / check the tests'])
        self.assertEqual(self.tmux.input_box(self.tmux.capture("myapp/api")), "")

    def test_draft_that_cannot_be_cleared_aborts_without_sending(self):
        d = os.path.join(self.fleet.home, "stuckbin")
        os.makedirs(d)
        exe = os.path.join(d, "claude")
        with open(exe, "w") as f:
            f.write("#!/bin/bash\nprintf '❯ stuck\\n'\nsleep 60\n")
        os.chmod(exe, os.stat(exe).st_mode | stat.S_IXUSR)
        self.tmux.ensure_server()
        self.tmux.new_window("myapp/ui", self.repo, exe)
        self.assertTrue(wait_for(lambda: self.tmux.windows().get("myapp/ui")))
        self.assertTrue(wait_for(lambda: "stuck" in self.tmux.capture("myapp/ui")))
        r = self.cli("myapp/ui", "hello")
        self.assertEqual(r.returncode, 1)
        self.assertIn("could not clear", r.stderr)
        self.assertNotIn("hello", self.tmux.capture("myapp/ui"))
        self.assertNotIn("myapp/ui", self.read_say())

    def test_third_nudge_in_an_hour_is_refused(self):
        self.start()
        for i in (1, 2):
            self.assertEqual(self.cli("myapp/api", f"nudge {i}").returncode, 0)
        self.wait_lines(2)
        r = self.cli("myapp/api", "nudge 3")
        self.assertEqual(r.returncode, 3)
        self.assertIn(CAP_MSG, r.stderr)
        self.assertEqual(self.lines(), ["nudge 1", "nudge 2"])
        self.assertEqual(len(self.read_say()["myapp/api"]), 2)

    def test_cap_is_a_rolling_hour_per_session(self):
        self.start()
        self.start("myapp/ui")
        t = 1_000_000.0
        self.assertEqual(self.say.say("myapp/api", "a", t), (True, ""))
        self.assertEqual(self.say.say("myapp/api", "b", t + 600), (True, ""))
        ok, note = self.say.say("myapp/api", "c", t + 3599)
        self.assertFalse(ok)
        self.assertEqual(note, CAP_MSG)
        self.assertEqual(self.say.say("myapp/ui", "other session", t + 3599), (True, ""))
        self.assertEqual(self.say.say("myapp/api", "d", t + 3601), (True, ""))  # the first one aged out
        self.assertEqual(self.say.say("myapp/api", "e", t + 3602), (False, CAP_MSG))

    def test_no_cap_neither_checks_nor_records(self):
        self.start()
        for i in range(4):
            self.assertEqual(self.cli("myapp/api", f"answer {i}", "--no-cap").returncode, 0)
        self.wait_lines(4)
        self.assertEqual(self.read_say().get("myapp/api", []), [])
        for i in (1, 2):
            self.assertEqual(self.cli("myapp/api", f"nudge {i}").returncode, 0)
        self.assertEqual(self.cli("myapp/api", "answer 5", "--no-cap").returncode, 0)
        self.assertEqual(self.cli("myapp/api", "nudge 3").returncode, 3)

    def test_unknown_target_and_usage(self):
        self.start()
        r = self.cli("nosuch", "hi")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no track named 'nosuch'", r.stderr)
        self.assertEqual(self.cli("myapp/api").returncode, 1)
        self.assertEqual(self.cli().returncode, 1)
        self.assertEqual(self.cli("myapp/api", "hi", "--bogus").returncode, 1)
        self.assertEqual(self.lines(), [])

    def test_down_window_is_refused(self):
        self.start()  # myapp/ui exists in fleet.yaml but has no window
        r = self.cli("myapp/ui", "hi")
        self.assertEqual(r.returncode, 1)
        self.assertIn("myapp/ui is not running", r.stderr)
        self.assertEqual(self.lines(), [])
        self.assertNotIn("myapp/ui", self.read_say())

    def test_governor_target(self):
        self.start("governor")
        self.assertEqual(self.cli("governor", "wake up").returncode, 0)
        self.assertEqual(self.wait_lines(1), ["wake up"])

    def test_special_characters_arrive_intact_on_one_line(self):
        self.start()
        msg = "say \"hi\" $HOME `echo pwned` it's\nsecond ; rm -x"
        self.assertEqual(self.cli("myapp/api", msg).returncode, 0)
        self.assertEqual(self.wait_lines(1), ["say \"hi\" $HOME `echo pwned` it's / second ; rm -x"])

    def test_message_starting_with_a_dash(self):
        self.start()
        self.assertEqual(self.cli("myapp/api", "-n dashed").returncode, 0)
        self.assertEqual(self.wait_lines(1), ["-n dashed"])

    def test_exact_window_match(self):
        # a window named "myapp/api2" must not receive a message meant for "myapp/api"
        self.start("myapp/api2")
        r = self.cli("myapp/api", "hi")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.lines(), [])
        self.assertFalse(self.say.say("myapp/api", "hi", time.time())[0])
        self.assertEqual(self.lines(), [])
