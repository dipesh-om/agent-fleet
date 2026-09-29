import contextlib
import io
import os
import re
import shutil
import tempfile

from tests.helpers import FleetTestCase, REPO

FIXTURE = os.path.join(REPO, "tests", "fixtures", "projects", "myapp", "fleet.yaml")


class ProjectTests(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import project, config
        self.project, self.config = project, config
        self.dir = os.path.join(self.fleet.home, "fleet", "myapp")
        os.makedirs(self.dir)
        with open(FIXTURE) as f:
            self.base_text = f.read()
        self.write(self.base_text)

    def write(self, text):
        with open(os.path.join(self.dir, "fleet.yaml"), "w") as f:
            f.write(text)

    def load(self, text=None):
        if text is not None:
            self.write(text)
        return self.project.load_project("myapp")

    def edit(self, old, new):
        self.assertIn(old, self.base_text)
        return self.load(self.base_text.replace(old, new))

    def test_check_project_name(self):
        pe = self.project.ProjectError
        self.assertEqual(self.project.check_project_name("my-app_2"), "my-app_2")
        for bad in ("", "governor", "../x", "a/b", "-x", "My", "a" * 41, "a b"):
            with self.assertRaises(pe, msg=bad):
                self.project.check_project_name(bad)

    def test_load_project_rejects_bad_folder_name(self):
        for bad in ("governor", "My App"):
            d = os.path.join(self.fleet.home, "fleet", bad)
            os.makedirs(d)
            with open(os.path.join(d, "fleet.yaml"), "w") as f:
                f.write(self.base_text)
            with self.assertRaises(self.project.ProjectError):
                self.project.load_project(d)

    def err(self, text):
        with self.assertRaises(self.project.ProjectError) as cm:
            self.load(text)
        return str(cm.exception)

    def test_spec_example(self):
        p = self.load()
        self.assertEqual(p.name, "myapp")
        self.assertEqual(p.dir, self.dir)
        self.assertEqual(p.base, "v3")
        self.assertEqual(p.merge_order, ["api", "types", "ui"])
        self.assertEqual(list(p.tracks), ["api", "types", "ui"])
        self.assertEqual([t.port_offset for t in p.tracks.values()], [0, 100, 200])
        self.assertEqual(p.tracks["ui"].after, ["api"])
        self.assertEqual(p.tracks["api"].stop_after, "Task 6")
        self.assertIsNone(p.tracks["types"].stop_after)
        self.assertEqual(p.tracks["api"].setup, "./scripts/track-db.sh up")
        self.assertEqual(p.tracks["api"].mode, "auto")
        self.assertEqual(p.tracks["api"].compact_at, 50)
        self.assertEqual(p.tracks["api"].brief, os.path.join(self.dir, "briefs", "api.md"))
        self.assertEqual(p.forbidden, ["the production database", "apps/*/.env*"])
        self.assertEqual(p.notes, [])
        self.assertEqual(self.project.worktree_path(p, p.tracks["ui"]),
                         "/tmp/myapp-does-not-need-to-exist/.claude/worktrees/ui")

    def test_load_by_path_and_folder(self):
        a = self.project.load_project(os.path.join(self.dir, "fleet.yaml"))
        b = self.project.load_project(self.dir)
        self.assertEqual(a.name, "myapp")
        self.assertEqual(b.name, "myapp")

    def test_repo_tilde_expanded(self):
        p = self.edit("/tmp/myapp-does-not-need-to-exist", "~/work/myapp")
        self.assertEqual(p.repo, os.path.join(self.fleet.home, "work", "myapp"))

    def test_models(self):
        p = self.load()
        self.assertEqual(p.tracks["ui"].model, "opus")
        self.assertEqual(p.tracks["api"].model, "sonnet")
        self.assertEqual(p.tracks["api"].subagent_model, "sonnet")
        self.assertEqual(p.tracks["api"].reviewer_model, "opus")

    def test_track_overrides(self):
        p = self.edit("brief: briefs/types.md }", "brief: briefs/types.md, subagents: opus, reviewer: sonnet }")
        self.assertEqual(p.tracks["types"].subagent_model, "opus")
        self.assertEqual(p.tracks["types"].reviewer_model, "sonnet")
        self.assertEqual(p.tracks["api"].reviewer_model, "opus")

    def test_defaults_reviewer_and_controller(self):
        p = self.edit("reviewer: opus }", "reviewer: sonnet, controller: haiku }")
        self.assertEqual(p.tracks["api"].reviewer_model, "sonnet")
        self.assertEqual(p.tracks["ui"].reviewer_model, "sonnet")
        self.assertEqual(p.tracks["types"].model, "haiku")
        self.assertEqual(p.tracks["ui"].model, "opus")

    def test_effort(self):
        p = self.load()
        self.assertTrue(all(t.effort is None for t in p.tracks.values()))
        p = self.edit("compactAt: 50 }", "compactAt: 50, effort: { controller: low } }")
        self.assertEqual(p.tracks["api"].effort, "low")
        p = self.edit("model: opus }", "model: opus, effort: high }")
        self.assertEqual(p.tracks["ui"].effort, "high")
        self.assertIn("tracks.ui.effort", self.err(self.base_text.replace("model: opus }", "effort: turbo }")))

    def test_pinned_ids_rejected(self):
        self.assertIn("tracks.ui.model", self.err(self.base_text.replace("model: opus", "model: claude-opus-5-5")))
        self.assertIn("tracks.api.reviewer", self.err(
            self.base_text.replace("stopAfter", "reviewer: claude-opus-5-5\n    stopAfter")))
        msg = self.err(self.base_text.replace("reviewer: opus", "reviewer: claude-opus-5-5"))
        self.assertIn("defaults.models.reviewer", msg)
        self.assertIn("alias", msg)

    def test_launch_order(self):
        p = self.load()
        self.assertEqual(self.project.launch_order(p), ["api", "types", "ui"])
        p = self.edit("branch: v3-types, brief: briefs/types.md }", "branch: v3-types, brief: briefs/types.md, after: [ui] }")
        self.assertEqual(self.project.launch_order(p), ["api", "ui", "types"])

    def test_validation_errors(self):
        for key in ("repo", "base"):
            text = "\n".join(l for l in self.base_text.splitlines() if not l.startswith(key + ":"))
            self.assertIn(key, self.err(text))
        self.assertIn("tracks", self.err("repo: /x\nbase: b\n"))
        self.assertIn("tracks.api.branch", self.err(self.base_text.replace("branch: v3-api\n    ", "")))
        self.assertIn("tracks.types.brief", self.err(self.base_text.replace(", brief: briefs/types.md", "")))
        self.assertIn("tracks.ui.after", self.err(self.base_text.replace("after: [api]", "after: [nope]")))
        self.assertIn("mergeOrder", self.err(self.base_text.replace("[api, types, ui]", "[api, nope]")))
        self.assertIn("tracks.Bad", self.err(self.base_text.replace("  types:", "  Bad:")))
        self.assertIn("v3-api", self.err(self.base_text.replace("v3-types", "v3-api")))

    def test_unknown_keys_rejected_with_hint(self):
        m = self.err(self.base_text.replace("mergeOrder:", "mergeorder:"))
        self.assertIn("mergeorder", m)
        self.assertIn("mergeOrder", m)
        m = self.err(self.base_text.replace("compactAt: 50 }", "compactAt: 50, modle: x }"))
        self.assertIn("defaults.modle", m)
        m = self.err(self.base_text.replace("brief: briefs/types.md", "brief: briefs/types.md, stopafter: x"))
        self.assertIn("tracks.types.stopafter", m)
        self.assertIn("stopAfter", m)
        self.assertIn("tracks.types.zzz", self.err(self.base_text.replace(
            "brief: briefs/types.md", "brief: briefs/types.md, zzz: 1")))

    def test_track_branch_not_base_or_main(self):
        self.assertIn("tracks.types.branch", self.err(self.base_text.replace("v3-types", "v3")))
        self.assertIn("tracks.types.branch", self.err(self.base_text.replace("v3-types", "main")))

    def test_names_full_match(self):
        self.assertIn("tracks.", self.err(self.base_text.replace("  types:", '  "types\\n":')))
        with self.assertRaises(self.project.ProjectError):
            self.project.check_project_name("myapp\n")

    def test_shipped_yaml_files_valid(self):
        for rel in ("examples/demo/fleet.yaml", "templates/fleet.yaml"):
            with open(os.path.join(REPO, rel)) as f:
                text = f.read()
            self.write(text.replace("~/src/slugify", "/tmp/x").replace("~/work/myapp", "/tmp/x"))
            self.project.load_project("myapp")

    def test_cycle(self):
        text = self.base_text.replace("stopAfter", "after: [ui]\n    stopAfter")
        self.assertIn("after cycle: api → ui → api", self.err(text))

    def test_list_projects_skips_broken_and_governor(self):
        os.makedirs(os.path.join(self.fleet.home, "fleet", "governor"))
        shutil.copy(FIXTURE, os.path.join(self.fleet.home, "fleet", "governor", "fleet.yaml"))
        os.makedirs(os.path.join(self.fleet.home, "fleet", "broken"))
        with open(os.path.join(self.fleet.home, "fleet", "broken", "fleet.yaml"), "w") as f:
            f.write("repo: x\n")
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            names = [p.name for p in self.project.list_projects()]
        self.assertEqual(names, ["myapp"])
        self.assertIn("broken", buf.getvalue())

    def test_mode_compact_plan_notes(self):
        p = self.edit("mode: auto, models", "mode: acceptEdits, models").tracks
        self.assertEqual(p["api"].mode, "acceptEdits")
        p = self.edit("compactAt: 50 }", "compactAt: 40 }").tracks
        self.assertEqual(p["api"].compact_at, 40)
        p = self.edit("model: opus }", "model: opus, compactAt: 30, mode: manual, plan: docs/plans/ui.md }").tracks
        self.assertEqual((p["ui"].compact_at, p["ui"].mode, p["ui"].plan), (30, "manual", "docs/plans/ui.md"))
        self.assertIsNone(p["api"].plan)
        self.assertEqual(self.edit("base: v3", "base: v3\nnotes: [docs/STATUS.md]").notes, ["docs/STATUS.md"])

    def test_template_fleet_yaml_parses(self):
        tmp = tempfile.mkdtemp(prefix="fleet-tpl-")
        self.addCleanup(shutil.rmtree, tmp, True)
        d = os.path.join(tmp, "tplproj")
        os.makedirs(d)
        with open(os.path.join(REPO, "templates", "fleet.yaml")) as f:
            text = f.read().replace("~/work/myapp", tmp)
        with open(os.path.join(d, "fleet.yaml"), "w") as f:
            f.write(text)
        p = self.project.load_project(d)
        self.assertEqual(list(p.tracks), ["api", "types", "ui"])

    def test_template_sections(self):
        with open(os.path.join(REPO, "templates", "brief.md")) as f:
            text = f.read()
        for h in ("Files you own", "Scope and stop point", "How to work", "Rules", "When you finish", "When unsure"):
            self.assertIn("## " + h, text)

    def test_render_brief(self):
        p = self.load()
        out = self.project.render_brief(p, p.tracks["api"])
        self.assertIn("model: <!-- fleet:reviewer -->opus<!-- /fleet:reviewer -->", out)
        self.assertIn("no model override", out.lower())
        self.assertIn("Task 6", out)
        self.assertIn("- npm run lint", out)
        self.assertIn("- the production database", out)
        for ph in ("{{track}}", "{{project}}", "{{base}}", "{{stop_after}}", "{{forbidden}}", "{{checks}}",
                   "{{reviewer_model}}"):
            self.assertNotIn(ph, out)
        self.assertIn("{{builds}}", out)
        self.assertIn("{{owns}}", out)
        self.assertIn("{{read_first}}", out)
        t = self.project.render_brief(p, p.tracks["types"])
        self.assertIn("(none — build the whole plan)", t)
        p = self.edit("brief: briefs/types.md }", "brief: briefs/types.md, reviewer: sonnet }")
        out = self.project.render_brief(p, p.tracks["types"])
        self.assertIn("model: <!-- fleet:reviewer -->sonnet<!-- /fleet:reviewer -->", out)
        self.assertEqual(out.count("<!-- fleet:reviewer -->"), 1)
        self.assertEqual(out.count("<!-- /fleet:reviewer -->"), 1)

    def test_brief_ledger_line_is_exact_and_parses(self):
        from fleetlib import quality
        p = self.load()
        out = self.project.render_brief(p, p.tracks["api"])
        self.assertIn("- Task 3 - abc1234 - review: fixes - <note>", out)
        self.assertIn("- Task 3 - abc1234 - review: clean", out)
        self.assertTrue(quality.LEDGER_RE.match("- Task 3 - abc1234 - review: fixes - <note>"))
        self.assertFalse(quality.LEDGER_RE.match("- Task 3 - abc1234 - review: clean"))

    def test_brief_markers_are_not_in_a_code_span(self):
        p = self.load()
        out = self.project.render_brief(p, p.tracks["api"])
        self.assertEqual(out.count("<!-- fleet:reviewer -->"), 1)
        for span in re.findall(r"`[^`\n]*`", out):
            self.assertNotIn("fleet:reviewer", span)

    def test_fleet_brief_command(self):
        r = self.fleet.run(["fleet-brief", "myapp", "api"])
        self.assertEqual(r.returncode, 0, r.stderr)
        p = self.load()
        self.assertEqual(r.stdout, self.project.render_brief(p, p.tracks["api"]))
        r = self.fleet.run(["fleet-brief", "myapp", "nope"])
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        self.assertIn("nope", r.stderr)
        r = self.fleet.run(["fleet-brief", "ghost", "api"])
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        self.assertIn("ghost", r.stderr)
