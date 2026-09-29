"""The Human rules section of the governor's state.md: creation, refresh, preservation."""
import os

from tests.helpers import REPO, FleetTestCase

FIXTURE = os.path.join(REPO, "tests", "fixtures", "projects", "myapp", "fleet.yaml")
HEADING = "## Human rules (read first)"
BEGIN, END = "<!-- fleet:rules -->", "<!-- /fleet:rules -->"


class RulesBase(FleetTestCase):
    def state(self):
        return os.path.join(self.fleet.home, "fleet", "governor", "state.md")

    def read(self):
        with open(self.state()) as f:
            return f.read()

    def write_state(self, text):
        os.makedirs(os.path.dirname(self.state()), exist_ok=True)
        with open(self.state(), "w") as f:
            f.write(text)

    def config(self, text):
        from fleetlib import paths
        os.makedirs(os.path.dirname(paths.config_path()), exist_ok=True)
        with open(paths.config_path(), "w") as f:
            f.write(text)

    def project_override(self, extra):
        d = os.path.join(self.fleet.home, "fleet", "myapp")
        os.makedirs(d, exist_ok=True)
        with open(FIXTURE) as f:
            text = f.read().replace("defaults: {", "defaults: { " + extra + ", ", 1)
        with open(os.path.join(d, "fleet.yaml"), "w") as f:
            f.write(text)

    def ensure(self):
        from fleetlib import config, governor
        governor.ensure_governor(config.load_config())

    pass


class RulesTests(RulesBase):
    def test_created_with_rules_first(self):
        self.ensure()
        text = self.read()
        self.assertTrue(text.startswith(HEADING + "\n" + BEGIN + "\n- ask before: rebase, launch, restart, set_model\n"),
                        text[:120])
        self.assertEqual(text.count(HEADING), 1)
        sec = text[text.index(HEADING):]
        self.assertIn("- may merge PRs: no (only the human merges)\n" + END, sec)
        self.assertLess(text.index(BEGIN), text.index("# Governor state"))
        self.assertLess(text.index(HEADING), text.index("## Project:"))

    def test_no_template_path_puts_rules_first_too(self):
        from unittest import mock
        from fleetlib import config, governor
        with mock.patch.object(governor, "_header", return_value=governor.DEFAULT_HEADER):
            governor.ensure_governor(config.load_config())
        text = self.read()
        self.assertTrue(text.startswith(HEADING + "\n" + BEGIN), text[:80])
        self.assertTrue(text.rstrip().endswith("# Governor state"), text)

    def test_may_merge_yes_does_not_claim_only_human(self):
        self.config("authority: { ask_before: [stop, push], may_merge: true }\n")
        self.ensure()
        text = self.read()
        self.assertIn("- ask before: stop, push", text)
        self.assertIn("- may merge PRs: yes (the human allowed it in config.yaml)", text)
        self.assertNotIn("only the human merges", text)

    def test_empty_ask_before(self):
        self.config("authority: { ask_before: [] }\n")
        self.ensure()
        self.assertIn("- ask before: (nothing listed)", self.read())

    def test_null_authority_is_empty(self):
        from fleetlib import config
        self.config("authority:\n")
        a = config.authority_for(config.load_config())
        self.assertEqual(a, {"ask_before": ["rebase", "launch", "restart", "set_model"], "may_merge": False})

    def test_project_override_line(self):
        self.project_override("authority: { ask_before: [stop], may_merge: false }")
        self.ensure()
        self.assertIn("- myapp: ask before stop, may merge: no", self.read())

    def test_refresh_updates_only_the_auto_lines(self):
        self.ensure()
        text = self.read()
        edited = text.replace("## Project: <name>", "## Project: <name>\nMY NOTE\n")
        self.write_state(edited)
        self.config("authority: { ask_before: [stop] }\n")
        self.ensure()
        now = self.read()
        self.assertIn("- ask before: stop\n", now)
        self.assertNotIn("rebase, launch", now)
        self.assertEqual(now.replace("- ask before: stop\n", "- ask before: rebase, launch, restart, set_model\n"),
                         edited)

    def test_refresh_follows_a_new_project_override(self):
        self.ensure()
        self.assertNotIn("myapp", self.read())
        self.project_override("authority: { may_merge: true }")
        self.ensure()
        self.assertIn("- myapp: ask before rebase, launch, restart, set_model, may merge: yes", self.read())

    def test_standing_rules_subsection_preserved(self):
        self.ensure()
        text = self.read().replace(END + "\n", END + "\n\n### Standing rules from chat\n- never touch billing\n")
        self.write_state(text)
        self.config("authority: { ask_before: [push] }\n")
        self.ensure()
        now = self.read()
        self.assertIn("### Standing rules from chat\n- never touch billing\n", now)
        self.assertIn("- ask before: push", now)

    def test_unchanged_file_is_not_rewritten(self):
        self.ensure()
        before = os.stat(self.state()).st_mtime_ns
        self.ensure()
        self.assertEqual(os.stat(self.state()).st_mtime_ns, before)

    def test_existing_heading_without_markers_gets_markers_only(self):
        self.write_state("# Governor state\n\n" + HEADING + "\n- my own rule\n\n## Project: x\n")
        self.ensure()
        now = self.read()
        self.assertEqual(now.count(HEADING), 1)
        self.assertIn("- my own rule\n", now)
        self.assertIn(BEGIN, now)
        self.assertIn("## Project: x\n", now)

    def test_old_state_without_heading_gains_the_section(self):
        self.write_state("# Governor state\n\nnotes\n")
        self.ensure()
        now = self.read()
        self.assertTrue(now.startswith(HEADING + "\n" + BEGIN), now)
        self.assertTrue(now.endswith("# Governor state\n\nnotes\n"), now)

    def test_template_that_has_the_heading_is_not_duplicated(self):
        from fleetlib import governor
        text = governor.refresh_rules("# T\n\n" + HEADING + "\n### Standing rules from chat\n- a\n\n## P\n",
                                      __import__("fleetlib.config", fromlist=["x"]).load_config())
        self.assertEqual(text.count(HEADING), 1)
        self.assertIn("### Standing rules from chat\n- a\n", text)
        self.assertLess(text.index(BEGIN), text.index("### Standing rules"))


class RulesRepairTests(RulesBase):
    """Damaged or moved markers, races, modes, unreadable projects."""

    def refresh(self, text):
        from fleetlib import config, governor
        return governor.refresh_rules(text, config.load_config())

    def check_one(self, text):
        self.assertEqual(text.count(BEGIN), 1, text)
        self.assertEqual(text.count(END), 1, text)
        self.assertEqual(text.count(HEADING), 1, text)
        self.assertLess(text.index(HEADING), text.index(BEGIN))
        self.assertLess(text.index(BEGIN), text.index(END))

    def test_end_marker_deleted(self):
        text = self.refresh("# T\n\n" + HEADING + "\n" + BEGIN + "\n- old\n\nkeep me\n")
        self.check_one(text)
        self.assertNotIn("- old", text)
        self.assertIn("keep me\n", text)

    def test_begin_marker_deleted(self):
        text = self.refresh("# T\n\n" + HEADING + "\n- old\n" + END + "\nkeep me\n")
        self.check_one(text)
        self.assertIn("keep me\n", text)

    def test_heading_deleted_markers_kept(self):
        text = self.refresh("# T\n" + BEGIN + "\n- old\n" + END + "\nkeep me\n")
        self.check_one(text)
        self.assertNotIn("- old", text)
        self.assertIn("keep me\n", text)

    def test_heading_moved_below_the_markers(self):
        text = self.refresh(BEGIN + "\n- old\n" + END + "\n\n# T\n\n" + HEADING + "\n\n## P\n")
        self.check_one(text)
        self.assertIn("## P\n", text)

    def test_duplicated_spans_collapse_to_one(self):
        span = BEGIN + "\n- old\n" + END + "\n"
        text = self.refresh(HEADING + "\n" + span + "\nx\n" + span + "y\n")
        self.check_one(text)
        self.assertIn("x\n", text)
        self.assertIn("y\n", text)

    def test_refresh_is_idempotent_on_a_repaired_file(self):
        once = self.refresh(BEGIN + "\n- old\n\n# T\n")
        self.assertEqual(self.refresh(once), once)

    def test_changed_while_reading_is_retried(self):
        from unittest import mock
        from fleetlib import config, governor
        self.ensure()
        cfg = config.load_config()
        real = governor.refresh_rules
        calls = []

        def racing(text, c):
            if not calls:
                calls.append(1)
                with open(self.state(), "a") as f:
                    f.write("LATE EDIT\n")
                os.utime(self.state(), ns=(1, 1))
            return real(text, c)
        self.config("authority: { ask_before: [stop] }\n")
        cfg = config.load_config()
        with mock.patch.object(governor, "refresh_rules", racing):
            governor.ensure_governor(cfg)
        now = self.read()
        self.assertIn("LATE EDIT\n", now)
        self.assertIn("- ask before: stop\n", now)

    def test_mode_is_kept(self):
        self.ensure()
        os.chmod(self.state(), 0o600)
        self.config("authority: { ask_before: [stop] }\n")
        self.ensure()
        self.assertEqual(os.stat(self.state()).st_mode & 0o777, 0o600)

    def test_failed_write_leaves_no_temp_file(self):
        from unittest import mock
        self.ensure()
        self.config("authority: { ask_before: [stop] }\n")
        from fleetlib import config, governor
        with mock.patch("os.replace", side_effect=OSError("disk")):
            self.assertFalse(governor.update_state(self.state(), config.load_config()))
        self.assertEqual([f for f in os.listdir(os.path.dirname(self.state())) if f.endswith(".tmp")], [])

    def test_unreadable_project_keeps_a_line(self):
        d = os.path.join(self.fleet.home, "fleet", "myapp")
        os.makedirs(d)
        with open(os.path.join(d, "fleet.yaml"), "w") as f:
            f.write("tracks: [not a mapping\n")
        self.ensure()
        self.assertIn("- myapp: fleet.yaml unreadable, ask before everything\n", self.read())
