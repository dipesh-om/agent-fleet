import os

from tests.helpers import FleetTestCase


class InvCfgTests(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import config, paths, project
        self.config, self.paths, self.project = config, paths, project

    def write(self, text):
        p = self.paths.config_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)

    def test_default_opus(self):
        c = self.config.load_config()
        self.assertEqual(self.config.model_for(c, "investigator"), "opus")
        self.assertIsNone(self.config.effort_for(c, "investigator"))
        self.assertNotIn("investigator", self.config.DEFAULT_FILE)
        self.assertNotIn("investigator", self.config.DEFAULTS["models"])

    def test_config_override(self):
        self.write("models: {investigator: sonnet}\neffort: {investigator: high}\n")
        c = self.config.load_config()
        self.assertEqual(self.config.model_for(c, "investigator"), "sonnet")
        self.assertEqual(self.config.effort_for(c, "investigator"), "high")
        self.assertEqual(self.config.model_for(c, "investigator", {"investigator": "fable"}), "fable")

    def test_pinned_rejected(self):
        self.write("models: {investigator: claude-opus-9}\n")
        with self.assertRaises(self.config.ConfigError):
            self.config.load_config()

    def test_ask_before_ok(self):
        self.write("authority: {ask_before: [investigate]}\n")
        c = self.config.load_config()
        self.assertEqual(self.config.authority_for(c)["ask_before"], ["investigate"])
        self.assertNotIn("investigate", self.config.DEFAULTS["authority"]["ask_before"])

    def test_project_models(self):
        d = os.path.join(self.fleet.home, "fleet", "myapp")
        os.makedirs(d)
        with open(os.path.join(d, "fleet.yaml"), "w") as f:
            f.write("repo: /x\nbase: main\ndefaults: {models: {investigator: sonnet}}\n"
                    "tracks: {a: {branch: b, brief: a.md}}\n")
        p = self.project.load_project("myapp")
        self.assertEqual(p.default_models, {"investigator": "sonnet"})
        self.assertEqual(self.config.model_for(self.config.load_config(), "investigator", p.default_models),
                         "sonnet")
