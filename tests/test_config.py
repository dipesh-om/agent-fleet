import os

from tests.helpers import FleetTestCase


class ConfigTests(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import config, paths
        self.config, self.paths = config, paths

    def write(self, text):
        p = self.paths.config_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)

    def test_config_defaults(self):
        c = self.config.load_config()
        self.assertEqual(c["timezone"], "UTC")
        self.assertEqual(c["digest"], ["10:00", "18:00"])
        self.assertEqual(c["usage"], {"warn": 80, "pause": 95})
        self.assertEqual(c["compactAt"], 50)
        self.assertEqual(c["projects"], os.path.join(self.fleet.home, "fleet"))

    def test_config_merge(self):
        self.write("usage: {warn: 70}\nprojects: ~/work\n")
        c = self.config.load_config()
        self.assertEqual(c["usage"], {"warn": 70, "pause": 95})
        self.assertEqual(c["projects"], os.path.join(self.fleet.home, "work"))

    def test_models_defaults(self):
        c = self.config.load_config()
        for r in ("controller", "subagents", "governor"):
            self.assertEqual(self.config.model_for(c, r), "sonnet")
        self.assertEqual(self.config.model_for(c, "planner"), "opus")
        self.assertEqual(self.config.model_for(c, "reviewer"), "opus")
        self.assertEqual(self.config.effort_for(c, "governor"), "medium")
        self.assertIsNone(self.config.effort_for(c, "controller"))

    def test_model_resolution_order(self):
        c = self.config.load_config()
        pm = {"controller": "haiku", "subagents": "haiku"}
        self.assertEqual(self.config.model_for(c, "controller", pm), "haiku")
        self.assertEqual(self.config.model_for(c, "controller", pm, "opus"), "opus")
        self.assertEqual(self.config.model_for(c, "subagents", pm), "haiku")
        self.assertEqual(self.config.model_for(c, "governor", pm), "sonnet")
        pm["reviewer"] = "sonnet"
        self.assertEqual(self.config.model_for(c, "reviewer"), "opus")
        self.assertEqual(self.config.model_for(c, "reviewer", pm), "sonnet")
        self.assertEqual(self.config.model_for(c, "reviewer", pm, "haiku"), "haiku")

    def test_non_string_model_rejected(self):
        for bad in (5, ["sonnet"], None):
            with self.assertRaises(self.config.ConfigError):
                self.config.check_model(bad, "models.controller")
        self.write("models: {controller: 5}\n")
        with self.assertRaises(self.config.ConfigError):
            self.config.load_config()

    def test_no_default_effort_is_max(self):
        self.assertEqual(self.config.DEFAULTS["effort"], {"governor": "medium"})
        self.assertNotIn("max", repr(self.config.DEFAULTS))
        code = [ln for ln in self.config.DEFAULT_FILE.splitlines() if not ln.lstrip().startswith("#")]
        self.assertNotIn("max", "\n".join(code).split("#")[0])
        self.assertTrue(all("max" not in ln.split("#")[0] for ln in code))

    def test_effort_resolution_order(self):
        c = self.config.load_config()
        self.assertIsNone(self.config.effort_for(c, "reviewer"))
        self.assertEqual(self.config.effort_for(c, "reviewer", {"reviewer": "high"}), "high")
        self.assertEqual(self.config.effort_for(c, "reviewer", {"reviewer": "high"}, "xhigh"), "xhigh")
        self.assertEqual(self.config.effort_for(c, "governor", None, "low"), "low")
        with self.assertRaises(self.config.ConfigError):
            self.config.effort_for(c, "reviewer", {"reviewer": "turbo"})
        with self.assertRaises(self.config.ConfigError):
            self.config.effort_for(c, "reviewer", None, "turbo")

    def test_pinned_id_rejected(self):
        self.write("models: {controller: claude-sonnet-5-5}\n")
        with self.assertRaises(self.config.ConfigError) as cm:
            self.config.load_config()
        self.assertIn("models.controller", str(cm.exception))
        self.assertIn("use an alias such as sonnet", str(cm.exception))
        self.write("models: {controller: 'opus[1m]', planner: sonnet}\n")
        self.assertEqual(self.config.load_config()["models"]["controller"], "opus[1m]")
        c = self.config.load_config()
        with self.assertRaises(self.config.ConfigError):
            self.config.model_for(c, "controller", {"controller": "claude-opus-5"})
        with self.assertRaises(self.config.ConfigError):
            self.config.model_for(c, "controller", None, "claude-opus-5")

    def test_bad_effort_rejected(self):
        self.write("effort: {governor: turbo}\n")
        with self.assertRaises(self.config.ConfigError) as cm:
            self.config.load_config()
        self.assertIn("effort.governor", str(cm.exception))
        self.write("effort: {planner: max}\n")
        self.assertEqual(self.config.effort_for(self.config.load_config(), "planner"), "max")

    def test_write_default_config_once(self):
        self.assertTrue(self.config.write_default_config())
        self.assertFalse(self.config.write_default_config())
        with open(self.paths.config_path()) as f:
            text = f.read()
        self.assertIn("models:", text)
        self.assertIn("effort:", text)
        self.assertEqual(self.config.load_config()["models"]["planner"], "opus")

    def test_share_dir(self):
        import shutil
        root = os.path.join(self.fleet.home, "pfx")
        pkg = os.path.join(root, "lib", "agent-fleet", "fleetlib")
        os.makedirs(pkg)
        shutil.copy(self.paths.__file__, pkg)
        import importlib.util
        spec = importlib.util.spec_from_file_location("p2", os.path.join(pkg, "paths.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(self.paths.__file__))))
        self.assertEqual(self.paths.share_dir(), repo)
        os.makedirs(os.path.join(root, "share", "agent-fleet"))
        self.assertEqual(m.share_dir(), os.path.join(root, "share", "agent-fleet"))
