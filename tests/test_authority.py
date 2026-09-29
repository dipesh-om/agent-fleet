"""Standing human rules: config authority, project override, state.md header, and no-merge guard."""
import os
import re

import yaml

from tests.helpers import REPO, FleetTestCase

FIXTURE = os.path.join(REPO, "tests", "fixtures", "projects", "myapp", "fleet.yaml")
HEADING = "## Human rules (read first)"


class AuthorityConfigTests(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import config, paths
        self.config, self.paths = config, paths

    def write(self, text):
        p = self.paths.config_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)

    def test_default(self):
        a = self.config.authority_for(self.config.load_config())
        self.assertEqual(a, {"ask_before": ["rebase", "launch", "restart", "set_model"], "may_merge": False})

    def test_default_file_carries_authority(self):
        d = yaml.safe_load(self.config.DEFAULT_FILE)
        self.assertEqual(d["authority"], {"ask_before": ["rebase", "launch", "restart", "set_model"],
                                          "may_merge": False})

    def test_config_override_replaces_list(self):
        self.write("authority: { ask_before: [stop], may_merge: true }\n")
        a = self.config.authority_for(self.config.load_config())
        self.assertEqual(a, {"ask_before": ["stop"], "may_merge": True})

    def test_project_override(self):
        a = self.config.authority_for(self.config.load_config(), {"ask_before": ["push"]})
        self.assertEqual(a, {"ask_before": ["push"], "may_merge": False})

    def test_result_is_a_copy(self):
        c = self.config.load_config()
        self.config.authority_for(c)["ask_before"].append("stop")
        self.assertNotIn("stop", self.config.authority_for(c)["ask_before"])

    def test_unknown_action_gets_hint(self):
        self.write("authority: { ask_before: [rebas] }\n")
        with self.assertRaises(self.config.ConfigError) as cm:
            self.config.load_config()
        self.assertIn("did you mean 'rebase'", str(cm.exception))

    def test_bad_types_rejected(self):
        for bad in ("authority: { may_merge: yes-please }", "authority: { ask_before: rebase }",
                    "authority: { may_merge: 1 }", "authority: { nope: 1 }", "authority: [a]"):
            self.write(bad + "\n")
            with self.assertRaises(self.config.ConfigError, msg=bad):
                self.config.load_config()

    def test_project_authority_validated(self):
        with self.assertRaises(self.config.ConfigError):
            self.config.authority_for(self.config.load_config(), {"may_merge": "no"})


class AuthorityProjectTests(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import project
        self.project = project
        self.dir = os.path.join(self.fleet.home, "fleet", "myapp")
        os.makedirs(self.dir)
        with open(FIXTURE) as f:
            self.text = f.read()

    def load(self, defaults_extra):
        text = self.text.replace("defaults: {", "defaults: { " + defaults_extra + ", ", 1)
        with open(os.path.join(self.dir, "fleet.yaml"), "w") as f:
            f.write(text)
        return self.project.load_project("myapp")

    def test_defaults_authority(self):
        p = self.load("authority: { ask_before: [stop], may_merge: false }")
        self.assertEqual(p.authority, {"ask_before": ["stop"], "may_merge": False})

    def test_no_authority_is_none(self):
        with open(os.path.join(self.dir, "fleet.yaml"), "w") as f:
            f.write(self.text)
        self.assertIsNone(self.project.load_project("myapp").authority)

    def test_invalid_authority(self):
        with self.assertRaises(self.project.ProjectError) as cm:
            self.load("authority: { ask_before: [lanch] }")
        self.assertIn("defaults.authority", str(cm.exception))
        self.assertIn("launch", str(cm.exception))


class HumanRulesHeaderTests(FleetTestCase):
    def state(self):
        return os.path.join(self.fleet.home, "fleet", "governor", "state.md")

    def ensure(self):
        from fleetlib import config, governor
        governor.ensure_governor(config.load_config())

    def test_created_state_starts_with_rules(self):
        self.ensure()
        with open(self.state()) as f:
            text = f.read()
        self.assertTrue(text.startswith(HEADING + "\n"), text[:80])
        block = text.split("\n## ", 1)[0] if "\n## " in text[len(HEADING):] else text
        self.assertIn("ask before: rebase, launch, restart, set_model", text)
        self.assertIn("may merge PRs: no", text)
        self.assertEqual(text.count(HEADING), 1)

    def test_config_change_shows_in_new_state(self):
        from fleetlib import paths
        os.makedirs(os.path.dirname(paths.config_path()), exist_ok=True)
        with open(paths.config_path(), "w") as f:
            f.write("authority: { ask_before: [stop, push], may_merge: true }\n")
        self.ensure()
        with open(self.state()) as f:
            text = f.read()
        self.assertIn("ask before: stop, push", text)
        self.assertIn("may merge PRs: yes", text)

    def test_existing_state_never_overwritten(self):
        os.makedirs(os.path.dirname(self.state()))
        with open(self.state(), "w") as f:
            f.write("mine\n")
        self.ensure()
        with open(self.state()) as f:
            self.assertEqual(f.read(), "mine\n")

    def test_empty_ask_before_says_nothing_to_ask(self):
        from fleetlib import paths
        os.makedirs(os.path.dirname(paths.config_path()), exist_ok=True)
        with open(paths.config_path(), "w") as f:
            f.write("authority: { ask_before: [] }\n")
        self.ensure()
        with open(self.state()) as f:
            self.assertIn("ask before: (nothing listed)", f.read())


class NoMergeCodeTests(FleetTestCase):
    def test_no_code_path_merges_a_pr(self):
        """Nothing in lib/ or bin/ may call `gh pr merge` or the merge API."""
        bad = []
        for root in ("lib", "bin"):
            for dp, _dn, files in os.walk(os.path.join(REPO, root)):
                for fn in files:
                    if fn.endswith((".pyc", ".swp")):
                        continue
                    path = os.path.join(dp, fn)
                    with open(path, errors="replace") as f:
                        for n, line in enumerate(f, 1):
                            if re.search(r"\bpr\W{1,6}merge\b|/merge\b|\bpulls/", line):
                                bad.append(f"{path}:{n}: {line.strip()}")
        self.assertEqual(bad, [])

    def test_gh_calls_never_use_merge(self):
        """Every gh invocation's arguments, scanned statically, exclude 'merge' as a subcommand."""
        offenders = []
        for root in ("lib", "bin"):
            for dp, _dn, files in os.walk(os.path.join(REPO, root)):
                for fn in files:
                    path = os.path.join(dp, fn)
                    if fn.endswith(".pyc"):
                        continue
                    with open(path, errors="replace") as f:
                        text = f.read()
                    for m in re.finditer(r"gh_json\(([^)]*)\)|\[\s*\"gh\"\s*,([^\]]*)\]", text):
                        args = m.group(1) or m.group(2) or ""
                        if re.search(r"[\"']merge[\"']", args):
                            offenders.append(path)
        self.assertEqual(offenders, [])
