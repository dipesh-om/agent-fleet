import json
import os
import time

from tests.helpers import FleetTestCase
from tests.test_launch import wait_for

FLOW = """\
# my project
repo: {repo}
base: main   # trunk
tracks:
  # first track
  api:
    branch: feat-api   # keep me
    brief: briefs/api.md
    setup: |
      npm ci
      npm run build

  ui: { branch: feat-ui, brief: briefs/ui.md, after: [api] }  # the ui note
  web: { branch: feat-web, brief: briefs/web.md, model: opus }
mergeOrder: [api, ui]
"""

BLOCK_TAIL = """\
    branch: feat-api
    brief: briefs/api.md
    # trailing note about api

  ui:
    branch: feat-ui
    brief: briefs/ui.md
"""


class SetTrackKeyTests(FleetTestCase):
    def edit(self, text, track, key, value):
        from fleetlib import yamledit
        return yamledit.set_track_key(text, track, key, value)

    def doc(self):
        return FLOW.replace("{repo}", "/r")

    def test_flow_add_key_keeps_everything_else_byte_identical(self):
        old = self.doc()
        new = self.edit(old, "ui", "model", "opus")
        self.assertEqual(new, old.replace("after: [api] }  # the ui note",
                                          "after: [api], model: opus }  # the ui note"))

    def test_flow_replace_key(self):
        old = self.doc()
        new = self.edit(old, "web", "model", "sonnet")
        self.assertEqual(new, old.replace("model: opus }", "model: sonnet }"))

    def test_flow_does_not_touch_a_similar_key(self):
        text = "repo: /r\nbase: b\ntracks:\n  ui: { branch: x, brief: y, submodel: haiku }\n"
        new = self.edit(text, "ui", "model", "opus")
        self.assertEqual(new, text.replace("haiku }", "haiku, model: opus }"))

    def test_block_add_key_after_last_property_incl_block_scalar(self):
        old = self.doc()
        new = self.edit(old, "api", "model", "opus")
        self.assertEqual(new, old.replace("      npm run build\n", "      npm run build\n    model: opus\n", 1))

    def test_block_add_key_before_trailing_comment_and_blank(self):
        text = "repo: /r\nbase: b\ntracks:\n  api:\n" + BLOCK_TAIL
        new = self.edit(text, "api", "reviewer", "opus")
        self.assertEqual(new, text.replace("brief: briefs/api.md\n", "brief: briefs/api.md\n    reviewer: opus\n", 1))

    def test_block_replace_key_keeps_trailing_comment(self):
        text = "repo: /r\nbase: b\ntracks:\n  api:\n    branch: x\n    model: sonnet   # cheap\n    brief: y\n"
        new = self.edit(text, "api", "model", "opus")
        self.assertEqual(new, text.replace("model: sonnet   # cheap", "model: opus   # cheap"))

    def test_block_last_track_without_final_newline(self):
        text = "repo: /r\nbase: b\ntracks:\n  api:\n    branch: x\n    brief: y"
        new = self.edit(text, "api", "model", "opus")
        self.assertEqual(new, text + "\n    model: opus")

    def test_block_track_line_with_comment(self):
        text = "repo: /r\nbase: b\ntracks:\n  api:   # main\n    branch: x\n    brief: y\n"
        new = self.edit(text, "api", "model", "opus")
        self.assertEqual(new, text + "    model: opus\n")

    def test_alias_with_brackets_is_quoted_so_it_parses(self):
        import yaml
        old = self.doc()
        for track in ("ui", "api"):
            new = self.edit(old, track, "model", "sonnet[1m]")
            self.assertEqual(yaml.safe_load(new)["tracks"][track]["model"], "sonnet[1m]")

    def test_crlf_is_kept(self):
        text = "repo: /r\r\nbase: b\r\ntracks:\r\n  api:\r\n    branch: x\r\n    brief: y\r\n"
        new = self.edit(text, "api", "model", "opus")
        self.assertEqual(new, text + "    model: opus\r\n")

    def test_quoted_keys_are_replaced_not_duplicated(self):
        import yaml
        for q in ('"', "'"):
            flow = f"repo: /r\nbase: b\ntracks:\n  ui: {{ branch: x, brief: y, {q}model{q}: sonnet }}\n"
            new = self.edit(flow, "ui", "model", "opus")
            self.assertEqual(new, flow.replace("sonnet", "opus"))
            block = f"repo: /r\nbase: b\ntracks:\n  ui:\n    branch: x\n    {q}model{q}: sonnet  # c\n    brief: y\n"
            new = self.edit(block, "ui", "model", "opus")
            self.assertEqual(new, block.replace("sonnet", "opus"))
            self.assertEqual(yaml.safe_load(new)["tracks"]["ui"]["model"], "opus")

    def test_ui_and_ui2_are_different_tracks(self):
        text = ("repo: /r\nbase: b\ntracks:\n  ui2: { branch: a, brief: y }\n  ui: { branch: x, brief: y }\n"
                "  ui22:\n    branch: z\n    brief: y\n")
        new = self.edit(text, "ui", "model", "opus")
        self.assertEqual(new, text.replace("ui: { branch: x, brief: y }", "ui: { branch: x, brief: y, model: opus }"))

    def test_unknown_track_and_tracks_outside_the_tracks_block(self):
        text = "repo: /r\nbase: b\ndefaults:\n  ui:\n    x: 1\ntracks:\n  api: { branch: x, brief: y }\n"
        with self.assertRaises(ValueError):
            self.edit(text, "ui", "model", "opus")
        with self.assertRaises(ValueError):
            self.edit(text, "nope", "model", "opus")

    def test_odd_values_are_quoted_not_interpreted(self):
        import yaml
        for odd in ("a: b", "opus, after: []", "1e3", "x #y", '"q"'):
            new = self.edit(self.doc(), "ui", "model", odd)
            self.assertEqual(yaml.safe_load(new)["tracks"]["ui"]["model"], odd)
            self.assertEqual(yaml.safe_load(new)["tracks"]["ui"]["after"], ["api"])

    def test_multiline_value_is_refused(self):
        with self.assertRaises(ValueError):
            self.edit(self.doc(), "ui", "model", "x\ny")

    def test_unsupported_layout_is_refused(self):
        text = "repo: /r\nbase: b\ntracks: { api: { branch: x, brief: y } }\n"
        with self.assertRaises(ValueError):
            self.edit(text, "api", "model", "opus")

    def test_reparse_must_show_the_value(self):
        # duplicate key: replacing the first leaves the last one winning, so the check must refuse
        text = "repo: /r\nbase: b\ntracks:\n  api:\n    branch: x\n    model: a\n    model: b\n"
        with self.assertRaises(ValueError):
            self.edit(text, "api", "model", "opus")


class SetModelTests(FleetTestCase):
    def setUp(self):
        super().setUp()
        self.pdir = os.path.join(self.fleet.home, "fleet", "myapp")
        os.makedirs(os.path.join(self.pdir, "briefs"))
        self.repo = os.path.join(self.fleet.home, "src")
        for t in ("api", "ui", "web"):
            os.makedirs(os.path.join(self.repo, ".claude", "worktrees", t))
            with open(os.path.join(self.pdir, "briefs", t + ".md"), "w") as f:
                f.write("# " + t + "\n")
        self.fpath = os.path.join(self.pdir, "fleet.yaml")
        self.write(FLOW.replace("{repo}", self.repo))

    def write(self, text):
        with open(self.fpath, "w") as f:
            f.write(text)

    def text(self):
        with open(self.fpath) as f:
            return f.read()

    def sm(self, *args):
        return self.fleet.run(["fleet", "set-model", *args])

    def register(self, track, enabled=True, transcript=True):
        from fleetlib import config, paths, project, supervisor
        from fleetlib.commands import launch
        cfg = config.load_config()
        p = project.load_project("myapp", cfg)
        rec = supervisor.register(launch.track_record(p, p.tracks[track], cfg))
        supervisor.set_enabled(rec["name"], enabled)
        if transcript:
            d = paths.claude_project_dir(rec["cwd"])
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, rec["session_id"] + ".jsonl"), "w") as f:
                f.write("{}\n")
        return rec

    def argv_of(self, track):
        path = os.path.join(self.fleet.home, ".stub", "claude.argv." + track)
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return f.read().splitlines()

    def sessions(self):
        with open(os.path.join(self.fleet.home, ".local/state/fleet/sessions.json")) as f:
            return {s["name"]: s for s in json.load(f)["sessions"]}

    def test_flow_track_unregistered_only_edits_the_file(self):
        before = self.text()
        r = self.sm("ui", "controller", "opus")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.strip(), "ui: controller sonnet \u2192 opus (file only \u2014 track not running)")
        self.assertEqual(self.text(), before.replace("after: [api] }  # the ui note",
                                                     "after: [api], model: opus }  # the ui note"))
        self.assertFalse(os.path.exists(self.fpath + ".tmp"))
        self.assertEqual(self.fleet.tmux("list-windows", "-t", "=fleet").returncode != 0 or
                         "myapp/ui" not in self.fleet.tmux("list-windows", "-t", "=fleet").stdout, True)

    def brief_path(self, t):
        return os.path.join(self.pdir, "briefs", t + ".md")

    def marked_brief(self, t, alias="opus"):
        with open(self.brief_path(t), "w") as f:
            f.write(f"# {t}\nDispatch `model: <!-- fleet:reviewer -->{alias}<!-- /fleet:reviewer -->` now.\nTail.\n")

    def test_block_track_reviewer_edits_yaml_and_brief_without_restart(self):
        import yaml
        self.marked_brief("api")
        before = self.text()
        rec = self.register("api")
        r = self.sm("api", "reviewer", "sonnet")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.strip(), 'api: reviewer opus \u2192 sonnet (brief updated; tell the track: '
                         'fleet-say myapp/api "reviewer model is now sonnet, re-read your brief")')
        self.assertEqual(self.text(), before.replace("      npm run build\n", "      npm run build\n    reviewer: sonnet\n", 1))
        self.assertIn("# keep me", self.text())
        with open(self.brief_path("api")) as f:
            self.assertEqual(f.read(), "# api\nDispatch `model: <!-- fleet:reviewer -->sonnet<!-- /fleet:reviewer -->` now.\nTail.\n")
        self.assertFalse(os.path.exists(self.brief_path("api") + ".tmp"))
        self.assertEqual(self.sessions()["myapp/api"], rec)  # record untouched
        self.assertEqual(self.fleet.tmux("list-windows", "-t", "=fleet").returncode != 0 or
                         "myapp/api" not in self.fleet.tmux("list-windows", "-t", "=fleet", "-F", "#{window_name}").stdout, True)
        self.assertEqual(yaml.safe_load(self.text())["tracks"]["api"]["reviewer"], "sonnet")

    def test_reviewer_without_marker_warns_but_edits_yaml(self):
        with open(self.brief_path("ui")) as f:
            before_brief = f.read()
        r = self.sm("ui", "reviewer", "sonnet")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("brief not updated: no reviewer marker", r.stderr + r.stdout)
        self.assertIn("reviewer: sonnet", self.text())
        with open(self.brief_path("ui")) as f:
            self.assertEqual(f.read(), before_brief)

    def test_reviewer_missing_brief_file_warns_too(self):
        os.unlink(self.brief_path("ui"))
        r = self.sm("ui", "reviewer", "sonnet")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("brief not updated", r.stderr + r.stdout)

    def test_write_failure_removes_the_tmp_file(self):
        from fleetlib.commands import set_model
        import unittest.mock as mock
        before = self.text()
        with mock.patch("os.replace", side_effect=OSError("boom")):
            self.assertEqual(set_model.run(["ui", "controller", "opus"]), 1)
        self.assertEqual(self.text(), before)
        self.assertFalse(os.path.exists(self.fpath + ".tmp"))

    def test_role_to_key_mapping(self):
        self.assertEqual(self.sm("web", "subagents", "haiku").returncode, 0)
        self.assertIn("subagents: haiku", self.text())
        self.assertEqual(self.sm("web", "controller", "sonnet").returncode, 0)
        self.assertIn("model: sonnet", self.text())
        self.assertNotIn("model: opus", self.text())

    def test_bracketed_alias_is_accepted(self):
        r = self.sm("ui", "controller", "sonnet[1m]")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        from fleetlib import project
        self.assertEqual(project.load_project("myapp").tracks["ui"].model, "sonnet[1m]")

    def test_bad_aliases_leave_the_file_byte_identical(self):
        before = self.text()
        for bad in ("claude-opus-5-5", "Opus", "o pus", "", "1x", "opus]", "claude-x[1m]",
                    "yes", "no", "on", "off", "true", "false", "null", "y", "n", "~", "Yes", "NO", "On", "OFF", "NULL"):
            r = self.sm("ui", "controller", bad)
            self.assertEqual(r.returncode, 1, bad)
            self.assertEqual(self.text(), before, bad)
            self.assertFalse(os.path.exists(self.fpath + ".tmp"))
            if bad.startswith("claude-") or bad.lower() in ("yes", "no", "on", "off", "true", "false", "null", "y", "n", "~"):
                self.assertIn("use an alias such as sonnet", r.stderr)

    def test_unknown_track_role_and_usage_leave_the_file_alone(self):
        before = self.text()
        for args in (("nope", "controller", "opus"), ("ui", "planner", "opus"), ("ui", "controller"),
                     ("ui", "controller", "opus", "extra"), ("ui", "controller", "opus", "--bogus")):
            r = self.sm(*args)
            self.assertEqual(r.returncode, 1, args)
            self.assertEqual(self.text(), before)
        self.assertEqual(self.sm("--project", "ghost", "ui", "controller", "opus").returncode, 1)

    def test_registered_track_restarts_with_new_model_and_same_session(self):
        from fleetlib import supervisor
        rec = self.register("ui")
        supervisor.sync()
        self.assertTrue(wait_for(lambda: "sonnet" in self.argv_of("ui")))
        self.assertIn("--resume", self.argv_of("ui"))
        r = self.sm("ui", "controller", "opus")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.strip(), "ui: controller sonnet \u2192 opus (restarted)")
        argv = wait_for(lambda: "opus" in self.argv_of("ui") and self.argv_of("ui"))
        self.assertEqual(argv[argv.index("--model") + 1], "opus")
        self.assertEqual(argv[argv.index("--resume") + 1], rec["session_id"])
        new = self.sessions()["myapp/ui"]
        self.assertEqual(new["model"], "opus")
        self.assertEqual(new["session_id"], rec["session_id"])
        self.assertTrue(new["enabled"])
        self.assertIn("myapp/ui", self.fleet.tmux("list-windows", "-t", "=fleet", "-F", "#{window_name}").stdout.split())

    def test_set_model_during_a_pause_keeps_paused_by(self):
        from fleetlib import pushing, supervisor
        self.register("ui")
        supervisor.update("myapp/ui", {"enabled": False, "paused_by": "usage"})
        r = self.sm("ui", "controller", "opus")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        rec = self.sessions()["myapp/ui"]
        self.assertEqual((rec["model"], rec["enabled"], rec["paused_by"]), ("opus", False, "usage"))
        self.assertEqual(pushing.resume_all(), ["myapp/ui: resumed"])
        self.assertTrue(self.sessions()["myapp/ui"]["enabled"])

    def test_subagents_change_reaches_the_record_env(self):
        self.register("ui")
        r = self.sm("ui", "subagents", "haiku")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.sessions()["myapp/ui"]["env"]["CLAUDE_CODE_SUBAGENT_MODEL"], "haiku")

    def test_registered_but_stopped_track_stays_stopped(self):
        rec = self.register("ui", enabled=False)
        r = self.sm("ui", "controller", "opus")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("(file only \u2014 track not running)", r.stdout)
        new = self.sessions()["myapp/ui"]
        self.assertEqual((new["model"], new["enabled"], new["session_id"]), ("opus", False, rec["session_id"]))
        self.assertNotIn("myapp/ui", self.fleet.tmux("list-windows", "-t", "=fleet", "-F", "#{window_name}").stdout)
