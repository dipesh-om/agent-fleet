import os
import re

from tests.helpers import REPO, FleetTestCase

PLANNER = os.path.join(REPO, "skills", "fleet-planner", "SKILL.md")


class ModeValidationTests(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import config, project
        self.project, self.config = project, config
        self.dir = os.path.join(self.fleet.home, "fleet", "myapp")
        os.makedirs(os.path.join(self.dir, "briefs"))

    def write(self, defaults="", track=""):
        with open(os.path.join(self.dir, "fleet.yaml"), "w") as f:
            f.write("repo: /tmp/x\nbase: main\n%stracks:\n  api: { branch: feat-api, brief: b.md%s }\n"
                    % (defaults, track))

    def cfg(self, text):
        p = os.path.join(self.fleet.home, ".config", "fleet")
        os.makedirs(p, exist_ok=True)
        with open(os.path.join(p, "config.yaml"), "w") as f:
            f.write(text)

    def load(self):
        return self.project.load_project("myapp")

    def test_allowed_modes_load(self):
        for m in ("auto", "acceptEdits", "plan", "manual"):
            self.write(track=", mode: " + m)
            self.assertEqual(self.load().tracks["api"].mode, m)
            self.write(defaults="defaults: { mode: %s }\n" % m)
            self.assertEqual(self.load().tracks["api"].mode, m)

    def test_unknown_mode_is_rejected(self):
        for track, defaults in ((", mode: yolo", ""), ("", "defaults: { mode: yolo }\n"), (", mode: 3", "")):
            self.write(defaults=defaults, track=track)
            with self.assertRaises(self.project.ProjectError) as cm:
                self.load()
            self.assertIn("mode", str(cm.exception))

    def test_unsafe_modes_need_the_machine_opt_in(self):
        for m in ("bypassPermissions", "dontAsk"):
            self.write(track=", mode: " + m)
            with self.assertRaises(self.project.ProjectError) as cm:
                self.load()
            self.assertIn("allow_unsafe_modes", str(cm.exception))
            self.write(defaults="defaults: { mode: %s }\n" % m)
            with self.assertRaises(self.project.ProjectError):
                self.load()
        self.cfg("allow_unsafe_modes: false\n")
        with self.assertRaises(self.project.ProjectError):
            self.load()
        self.cfg("allow_unsafe_modes: true\n")
        for m in ("bypassPermissions", "dontAsk"):
            self.write(track=", mode: " + m)
            self.assertEqual(self.load().tracks["api"].mode, m)

    def test_allow_unsafe_modes_config(self):
        self.assertIs(self.config.load_config()["allow_unsafe_modes"], False)
        self.cfg("allow_unsafe_modes: yes please\n")
        with self.assertRaises(self.config.ConfigError) as cm:
            self.config.load_config()
        self.assertIn("allow_unsafe_modes", str(cm.exception))

    def test_demo_and_template_still_load(self):
        for rel in ("examples/demo", "templates/fleet.yaml"):
            path = os.path.join(REPO, rel)
            p = self.project.load_project(path)
            self.assertTrue(p.tracks)


class PlannerSkillTests(FleetTestCase):
    def test_planner_shows_yaml_and_needs_an_explicit_yes(self):
        text = open(PLANNER).read()
        flat = re.sub(r"\s+", " ", text)
        self.assertIn("show the human the exact proposed `fleet.yaml`", flat)
        self.assertIn("`mode`, every `setup` command and every `checks` command", flat)
        self.assertIn("explicit yes", flat)
        self.assertIn("Never `bypassPermissions` or `dontAsk`", flat)
