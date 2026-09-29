"""The two-track demo, end to end: launch, status, tick, verify, merge, and the waiting track starts.

Set FLEET_WRITE_SCREENS=1 to write each command's output to examples/demo/screens/.
"""
import json
import os
import re
import shutil
import time

import yaml

from tests.gitrepo import GitRepo, commit_file, git
from tests.helpers import FleetTestCase, REPO

DEMO = os.path.join(REPO, "examples", "demo")
PR = {"number": 1, "headRefName": "demo-core", "isDraft": False, "mergeable": "MERGEABLE",
      "headRefOid": "abc1234", "state": "OPEN"}


def wait_for(fn, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.1)
    return fn()


class DemoE2E(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import paths
        self.paths = paths
        h = self.fleet.home
        self.g = GitRepo(os.path.join(h, "src"), clone_name="slugify", base="main")
        self.repo = self.g.clone
        # base = the demo minus the finished work; the core PR branch adds it
        with open(os.path.join(DEMO, "spec.md")) as f:
            commit_file(self.repo, "spec.md", f.read(), "add spec")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.repo, "checkout", "-q", "-B", "demo-core", "main")
        for sub in ("lib", "tests"):
            for name in sorted(os.listdir(os.path.join(DEMO, sub))):
                full = os.path.join(DEMO, sub, name)
                if os.path.isfile(full):
                    with open(full) as f:
                        commit_file(self.repo, sub + "/" + name, f.read(), "core: " + sub + "/" + name)
        git(self.repo, "push", "-q", "origin", "demo-core")
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "branch", "-q", "-D", "demo-core")
        self.g.make_pr_ref(1, "demo-core")
        with open(os.path.join(h, ".claude.json"), "w") as f:
            json.dump({"projects": {self.repo: {"hasTrustDialogAccepted": True}}}, f)
        # install the project folder (fleet.yaml + briefs) like `fleet plan` would leave it
        self.pdir = os.path.join(h, "fleet", "demo")
        os.makedirs(self.pdir)
        shutil.copytree(os.path.join(DEMO, "briefs"), os.path.join(self.pdir, "briefs"))
        with open(os.path.join(DEMO, "fleet.yaml")) as f:
            text = f.read()
        self.assertRegex(text, r"(?m)^repo: ~/src/slugify\s*(#.*)?$")
        with open(os.path.join(self.pdir, "fleet.yaml"), "w") as f:
            f.write(re.sub(r"(?m)^repo:.*$", "repo: " + self.repo, text))
        self.screens = {}

    # -- helpers
    def gh(self, stdout):
        try:
            os.unlink(os.path.join(self.fleet.home, ".stub", "gh.replies"))
        except OSError:
            pass
        self.fleet.set_stub("gh", stdout)

    def show(self, name, r):
        """Record a command's real output as a screen (paths shown relative to ~)."""
        text = (r.stdout + r.stderr).replace(self.repo, "~/src/slugify").replace(self.fleet.home, "~")
        text = re.sub(r"\(([0-9a-f]{7})[0-9a-f]*\)", r"(\1)", text)
        text = re.sub(r"\[event \d\d:\d\d\]", "[event 09:14]", text)  # the clock is not the point
        self.screens[name] = text
        if os.environ.get("FLEET_WRITE_SCREENS") == "1":
            d = os.path.join(DEMO, "screens")
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, name + ".txt"), "w") as f:
                f.write("$ " + self.cmds[name] + "\n" + text)
        else:
            with open(os.path.join(DEMO, "screens", name + ".txt")) as f:
                self.assertEqual("$ " + self.cmds[name] + "\n" + text, f.read(), name)

    def run_cmd(self, name, *cmd, code=0):
        if not hasattr(self, "cmds"):
            self.cmds = {}
        self.cmds[name] = " ".join(cmd)
        r = self.fleet.run(list(cmd))
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        self.show(name, r)
        return r

    def windows(self):
        return set(self.fleet.tmux("list-windows", "-t", "=fleet", "-F", "#{window_name}").stdout.split())

    def sessions(self):
        with open(os.path.join(self.fleet.home, ".local/state/fleet/sessions.json")) as f:
            return {s["name"]: s for s in json.load(f)["sessions"]}

    def finish_core(self):
        rec = self.sessions()["demo/core"]
        d = self.paths.claude_project_dir(rec["cwd"])
        os.makedirs(d, exist_ok=True)
        f = os.path.join(d, rec["session_id"] + ".jsonl")
        with open(f, "w") as h:
            h.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "text", "text": "All done. Draft PR #1 is open."}], "stop_reason": "end_turn"}}) + "\n")
        t = time.time() - 5 * 60
        os.utime(f, (t, t))

    def test_readme_embeds_the_screens(self):
        with open(os.path.join(DEMO, "README.md")) as f:
            blocks = re.findall(r"(?ms)^```console\n(.*?)^```$", f.read())
        d = os.path.join(DEMO, "screens")
        names = sorted(n for n in os.listdir(d) if n.endswith(".txt"))
        self.assertEqual(names, ["launch-1.txt", "launch-2.txt", "status-1.txt", "status-2.txt",
                                 "tick-dry.txt", "verify.txt"])
        for n in names:
            with open(os.path.join(d, n)) as f:
                self.assertIn(f.read(), blocks, n + " is not embedded in README.md as is")

    # -- the demo files
    def test_demo_files_and_plan(self):
        for rel in ("README.md", "spec.md", "fleet.yaml", "briefs/core.md", "briefs/cli.md",
                    "lib/slugify.py", "tests/test_slugify.py"):
            self.assertTrue(os.path.isfile(os.path.join(DEMO, rel)), rel)
        with open(os.path.join(DEMO, "fleet.yaml")) as f:
            y = yaml.safe_load(f)
        self.assertEqual(y["checks"], ["python3 -m unittest -q"])
        self.assertEqual(list(y["tracks"]), ["core", "cli"])
        self.assertEqual(y["tracks"]["cli"]["after"], ["core"])
        self.assertNotIn("after", y["tracks"]["core"])
        self.assertEqual(y["tracks"]["core"]["stopAfter"], "Task 1")
        self.assertEqual(y["tracks"]["cli"]["stopAfter"], "Task 2")
        for t in ("core", "cli"):
            self.assertEqual(y["tracks"][t]["brief"], "briefs/%s.md" % t)

    def test_two_track_walkthrough(self):
        # 1. launch: core starts, cli waits
        self.gh("[]")
        r = self.run_cmd("launch-1", "fleet", "launch")
        self.assertEqual(r.stdout.splitlines(), ["checks for demo: python3 -m unittest -q", "core: started", "cli: waiting (after: core)"])
        self.assertTrue(wait_for(lambda: "demo/core" in self.windows()))
        self.assertNotIn("demo/cli", self.windows())
        self.assertNotIn("demo/cli", self.sessions())
        wts = self.g.worktrees()
        self.assertIn(os.path.join(self.repo, ".claude", "worktrees", "core"), wts)
        self.assertNotIn(os.path.join(self.repo, ".claude", "worktrees", "cli"), wts)

        # 2. status (once the stub session shows its prompt, so the state is stable)
        self.assertTrue(wait_for(lambda: re.search(r"(?m)^core\s+idle", self.fleet.run(["fleet", "status"]).stdout)))
        r = self.run_cmd("status-1", "fleet", "status")
        self.assertRegex(r.stdout, r"(?m)^\s*core\s+\S+.*")
        self.assertRegex(r.stdout, r"(?m)^\s*cli\s+waiting\b.*after: core")

        # 3. a first tick records the (empty) PR list; then core finishes and opens PR #1
        r = self.fleet.run(["fleet-tick"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.finish_core()
        self.gh(json.dumps([PR]))
        r = self.run_cmd("tick-dry", "fleet-tick", "--dry-run")
        self.assertRegex(r.stdout, r"- demo/core: PR #1 opened")
        self.assertRegex(r.stdout, r'- demo/core: finished: "All done\. Draft PR #1 is open\."')
        self.assertNotIn("demo/cli", r.stdout)

        # 4. verify: trial merge, checks pass
        r = self.run_cmd("verify", "fleet-verify", "1")
        self.assertIn("✓ python3 -m unittest -q", r.stdout)
        self.assertNotIn("✗", r.stdout)
        self.assertIn("lib/slugify.py", r.stdout)

        # 5. the human merges (gh reports it), and launch starts cli
        self.gh(json.dumps([dict(PR, state="MERGED")]))
        r = self.run_cmd("status-2", "fleet", "status")
        self.assertNotRegex(r.stdout, r"(?m)^\s*cli\s+waiting\b")
        r = self.run_cmd("launch-2", "fleet", "launch")
        self.assertEqual(r.stdout.splitlines(), ["core: already running", "cli: started"])
        self.assertTrue(wait_for(lambda: "demo/cli" in self.windows()))
        self.assertIn("demo/cli", self.sessions())
        self.assertIn(os.path.join(self.repo, ".claude", "worktrees", "cli"), self.g.worktrees())
        self.assertEqual(len(self.g.worktrees()), 3)  # repo + two tracks, never a second core
