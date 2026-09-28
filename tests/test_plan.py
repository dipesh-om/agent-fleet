import os
import re
import shutil
import subprocess

import yaml

from tests.gitrepo import GitRepo
from tests.helpers import FleetTestCase, REPO

SKILL = os.path.join(REPO, "skills", "fleet-planner", "SKILL.md")


def read_skill():
    with open(SKILL) as f:
        return f.read()


class PlanTests(FleetTestCase):
    def setUp(self):
        super().setUp()
        self.repo = GitRepo(os.path.join(self.fleet.home, "work"), clone_name="myapp").clone
        os.makedirs(os.path.join(self.repo, "docs"))
        self.spec = os.path.join(self.repo, "docs", "spec.md")
        with open(self.spec, "w") as f:
            f.write("# spec\n")
        self.proj = os.path.join(self.fleet.home, "fleet", "myapp")

    def plan(self, *args):
        return self.fleet.run(["fleet", "plan", *args], input="")

    def argv(self):
        return self.fleet.stub_log("claude")[-1]

    def test_default_planner_model_and_prompt(self):
        r = self.plan(self.spec)
        self.assertEqual(r.returncode, 0, r.stderr)
        argv = self.argv()
        self.assertEqual(argv[:2], ["--model", "opus"])
        self.assertNotIn("--effort", argv)
        self.assertNotIn("--remote-control", argv)
        self.assertFalse([a for a in argv if "permission" in a])
        self.assertEqual(len(argv), 3)
        prompt = argv[-1]
        self.assertIn("fleet-planner", prompt)
        self.assertIn(os.path.realpath(self.spec), prompt)
        self.assertIn(os.path.join(self.fleet.home, "fleet", "myapp"), prompt)
        self.assertIn("Write " + os.path.join(self.fleet.home, "fleet", "myapp", "fleet.yaml")
                      + " and " + os.path.join(self.fleet.home, "fleet", "myapp", "briefs") + "/", prompt)
        self.assertIn("(the project folder, not the repo)", prompt)
        self.assertIn("Ask me before writing.", prompt)

    def test_runs_in_repo_root(self):
        self.plan(self.spec)
        self.assertTrue(os.path.exists(os.path.join(self.fleet.home, ".stub", "claude.argv.myapp")))

    def test_runs_in_repo_root_when_started_elsewhere(self):
        r = subprocess.run([os.path.join(REPO, "bin", "fleet"), "plan", self.spec], cwd=self.fleet.home,
                           env=self.fleet.env, input="", capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.exists(os.path.join(self.fleet.home, ".stub", "claude.argv.myapp")))

    def test_config_planner_model_and_effort(self):
        os.makedirs(os.path.join(self.fleet.home, ".config", "fleet"))
        with open(os.path.join(self.fleet.home, ".config", "fleet", "config.yaml"), "w") as f:
            f.write("models: { planner: sonnet }\neffort: { planner: high }\n")
        self.plan(self.spec)
        self.assertEqual(self.argv()[:4], ["--model", "sonnet", "--effort", "high"])

    def test_creates_briefs_dir(self):
        self.plan(self.spec)
        self.assertTrue(os.path.isdir(os.path.join(self.proj, "briefs")))

    def test_project_option(self):
        self.plan(self.spec, "--project", "other")
        self.assertTrue(os.path.isdir(os.path.join(self.fleet.home, "fleet", "other", "briefs")))
        self.assertIn(os.path.join("fleet", "other"), self.argv()[-1])

    def test_refuses_when_already_planned(self):
        os.makedirs(self.proj)
        with open(os.path.join(self.proj, "fleet.yaml"), "w") as f:
            f.write("repo: x\n")
        r = self.plan(self.spec)
        self.assertEqual(r.returncode, 1)
        self.assertIn("already planned — edit it or pass --force", r.stderr)
        self.assertEqual(self.fleet.stub_log("claude"), [])

    def test_force_replans(self):
        os.makedirs(self.proj)
        with open(os.path.join(self.proj, "fleet.yaml"), "w") as f:
            f.write("repo: x\n")
        r = self.plan(self.spec, "--force")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.fleet.stub_log("claude")), 1)

    def test_spec_outside_repo(self):
        d = os.path.join(self.fleet.home, "loose")
        os.makedirs(d)
        spec = os.path.join(d, "spec.md")
        with open(spec, "w") as f:
            f.write("x")
        r = self.plan(spec)
        self.assertEqual(r.returncode, 1)
        self.assertIn("not in a git repository", r.stderr)
        self.assertEqual(self.fleet.stub_log("claude"), [])
        self.assertFalse(os.path.exists(os.path.join(self.fleet.home, "fleet", "loose")))

    def test_bad_project_names_rejected(self):
        for bad in ("../x", "a/b", "governor", "--force", "-x", "Up"):
            r = self.plan(self.spec, "--project", bad)
            self.assertEqual(r.returncode, 1, bad)
            self.assertIn("project name", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.fleet.home, "fleet")))
        self.assertEqual(self.fleet.stub_log("claude"), [])

    def test_default_name_sanitised(self):
        repo = GitRepo(os.path.join(self.fleet.home, "w2"), clone_name="My App").clone
        spec = os.path.join(repo, "s.md")
        open(spec, "w").close()
        r = self.plan(spec)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.isdir(os.path.join(self.fleet.home, "fleet", "my-app", "briefs")))

    def test_default_name_unusable(self):
        repo = GitRepo(os.path.join(self.fleet.home, "w3"), clone_name="governor").clone
        spec = os.path.join(repo, "s.md")
        open(spec, "w").close()
        r = self.plan(spec)
        self.assertEqual(r.returncode, 1)
        self.assertIn("--project", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.fleet.home, "fleet")))

    def test_claude_missing(self):
        bindir = os.path.join(self.fleet.home, "onlygit")
        os.makedirs(bindir)
        os.symlink(shutil.which("git"), os.path.join(bindir, "git"))
        env = dict(self.fleet.env, PATH=bindir)
        r = subprocess.run(["/usr/bin/python3", os.path.join(REPO, "bin", "fleet"), "plan", self.spec],
                           env=env, input="", capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("fleet plan: claude not found on PATH", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.fleet.home, "fleet")))

    def test_odd_characters_in_paths(self):
        repo = GitRepo(os.path.join(self.fleet.home, "we ird"), clone_name="it's app").clone
        spec = os.path.join(repo, "my spec.md")
        open(spec, "w").close()
        r = self.plan(spec)
        self.assertEqual(r.returncode, 0, r.stderr)
        argv = self.argv()
        self.assertEqual(len(argv), 3)
        self.assertIn("Spec: " + os.path.realpath(spec) + ".", argv[-1])
        self.assertIn("Repo: " + os.path.realpath(repo) + ".", argv[-1])
        self.assertTrue(os.path.isdir(os.path.join(self.fleet.home, "fleet", "it-s-app", "briefs")))

    def test_missing_spec(self):
        r = self.plan(os.path.join(self.repo, "nope.md"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("not found", r.stderr)
        self.assertEqual(self.fleet.stub_log("claude"), [])


class SkillTests(FleetTestCase):
    def test_frontmatter(self):
        m = re.match(r"---\n(.*?)\n---\n", read_skill(), re.S)
        self.assertTrue(m)
        fm = yaml.safe_load(m.group(1))
        self.assertEqual(fm["name"], "fleet-planner")
        self.assertIn("fleet", fm["description"])
        self.assertIn("spec", fm["description"])

    def test_body_mentions(self):
        body = read_skill()
        self.assertIn("NOT the code repo", body)
        self.assertIn("relative to the project folder", body)
        self.assertIn("bin/fleet-brief", body)
        for word in ("after", "mergeOrder", "checks", "forbidden", "fleet-brief", "fleet:reviewer",
                     "Nothing launches until `fleet launch`"):
            self.assertIn(word, body)

    def test_names_every_placeholder_left_for_the_skill(self):
        with open(os.path.join(REPO, "templates", "brief.md")) as f:
            tpl = f.read()
        left = set(re.findall(r"\{\{(\w+)\}\}", self._rendered(tpl)))
        self.assertEqual(left, {"builds", "owns", "read_first"})
        body = read_skill()
        for k in left:
            self.assertIn("{{" + k + "}}", body)

    def _rendered(self, tpl):
        from fleetlib import project
        p = project.Project.__new__(project.Project)
        fake_t = type("T", (), {"name": "api", "stop_after": None, "reviewer_model": "opus"})()
        p.name, p.base, p.forbidden, p.checks = "myapp", "main", [], []
        return project.render_brief(p, fake_t, tpl)
