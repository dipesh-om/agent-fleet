import json
import os
import time

from tests.gitrepo import GitRepo, commit_file
from tests.helpers import FleetTestCase


def wait_for(fn, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.1)
    return fn()


YAML = """\
repo: {repo}
base: base
{head}tracks:
  api:
    branch: base-api
    brief: {api_brief}
{api_extra}  types:
    branch: base-types
    brief: briefs/types.md
{types_extra}  ui: {{ branch: base-ui, brief: briefs/ui.md, after: [api], model: opus }}
"""


class LaunchTests(FleetTestCase):
    def setUp(self):
        super().setUp()
        self.git = GitRepo(os.path.join(self.fleet.home, "src"))
        self.repo = self.git.clone
        self.trust(self.repo)

    def trust(self, repo):
        with open(os.path.join(self.fleet.home, ".claude.json"), "w") as f:
            json.dump({"projects": {repo: {"hasTrustDialogAccepted": True}}}, f)

    def project(self, api_extra="", types_extra="", name="myapp", repo=None, head="", api_brief="briefs/api.md"):
        d = os.path.join(self.fleet.home, "fleet", name)
        os.makedirs(os.path.join(d, "briefs"), exist_ok=True)
        for t in ("api", "types", "ui", "my api"):
            with open(os.path.join(d, "briefs", t + ".md"), "w") as f:
                f.write("# " + t + "\n")
        with open(os.path.join(d, "fleet.yaml"), "w") as f:
            f.write(YAML.format(repo=repo or self.repo, api_extra=api_extra, types_extra=types_extra,
                                   head=head, api_brief=api_brief))
        return d

    def other(self):
        g = GitRepo(os.path.join(self.fleet.home, "src2"))
        self.trust2 = g
        with open(os.path.join(self.fleet.home, ".claude.json"), "w") as f:
            json.dump({"projects": {self.repo: {"hasTrustDialogAccepted": True},
                                    g.clone: {"hasTrustDialogAccepted": True}}}, f)
        self.project(name="other", repo=g.clone)

    def fleet_run(self, *args):
        return self.fleet.run(["fleet", "launch", *args])

    def sessions(self):
        with open(os.path.join(self.fleet.home, ".local/state/fleet/sessions.json")) as f:
            # the governor is covered by test_tick
            return {s["name"]: s for s in json.load(f)["sessions"] if s["name"] != "governor"}

    def windows(self):
        return set(self.fleet.tmux("list-windows", "-t", "=fleet", "-F", "#{window_name}").stdout.split())

    def nothing_merged(self):
        self.fleet.set_stub("gh", "[]", when="pr list")

    def test_launch_creates_worktrees_and_sessions(self):
        self.project()
        self.nothing_merged()
        r = self.fleet_run()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.splitlines(),
                         ["api: started", "types: started", "ui: waiting (after: api)"])
        wt = self.git.worktrees()
        for t in ("api", "types"):
            self.assertIn(os.path.join(self.repo, ".claude", "worktrees", t), wt)
        self.assertNotIn(os.path.join(self.repo, ".claude", "worktrees", "ui"), wt)
        base_sha = self.git.git("rev-parse", "origin/base").stdout.strip()
        self.assertEqual(self.git.git("rev-parse", "base-api").stdout.strip(), base_sha)
        s = self.sessions()
        self.assertEqual(sorted(s), ["myapp/api", "myapp/types"])
        api = s["myapp/api"]
        self.assertEqual(api["rc"], "api")
        self.assertEqual(api["cwd"], os.path.join(self.repo, ".claude", "worktrees", "api"))
        self.assertEqual(api["env"], {"CLAUDE_CODE_SUBAGENT_MODEL": "sonnet", "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "50"})
        self.assertEqual(api["prompt"], "Read and follow your brief: " + os.path.join(
            self.fleet.home, "fleet", "myapp", "briefs", "api.md"))
        self.assertEqual((api["kind"], api["project"], api["track"], api["mode"]), ("track", "myapp", "api", "auto"))
        self.assertTrue(api["enabled"])
        self.assertEqual(wait_for(lambda: self.windows() >= {"myapp/api", "myapp/types"}), True)
        self.assertNotIn("myapp/ui", self.windows())

    def argv_of(self, track):
        path = os.path.join(self.fleet.home, ".stub", "claude.argv." + track)
        self.assertTrue(wait_for(lambda: os.path.exists(path) and os.path.getsize(path) > 0), track)
        with open(path) as f:
            return f.read().splitlines()

    def test_models_reach_the_command_line(self):
        self.project()
        self.fleet.set_stub("gh", '[{"number": 1}]', when="pr list")  # api merged, ui may start
        r = self.fleet_run()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for track, model in (("api", "sonnet"), ("types", "sonnet"), ("ui", "opus")):
            argv = self.argv_of(track)
            self.assertEqual(argv[argv.index("--model") + 1], model, track)
            self.assertFalse(any("claude-" in a for a in argv), argv)
        for argv in self.fleet.stub_log("claude"):
            self.assertFalse(any("claude-" in a for a in argv), argv)
        probe = os.path.join(self.fleet.home, ".stub", "claude.env.api")
        self.assertTrue(wait_for(lambda: os.path.exists(probe)))
        with open(probe) as f:
            env = f.read()
        self.assertIn("CLAUDE_CODE_SUBAGENT_MODEL=sonnet", env)

    def test_effort_reaches_the_command_line(self):
        self.project(head="defaults: { effort: { controller: high } }\n")
        self.nothing_merged()
        self.assertEqual(self.fleet_run("api").returncode, 0)
        argv = self.argv_of("api")
        self.assertEqual(argv[argv.index("--effort") + 1], "high")

    def test_no_effort_flag_when_unset(self):
        self.project()
        self.nothing_merged()
        self.fleet_run("api")
        self.assertNotIn("--effort", self.argv_of("api"))

    def test_existing_local_branch_without_worktree(self):
        self.project()
        self.nothing_merged()
        self.git.git("branch", "base-api", "base")
        self.git.git("checkout", "-q", "base-api")
        sha = commit_file(self.repo, "local.txt", "l\n", "local work")
        self.git.git("checkout", "-q", "base")
        r = self.fleet_run("api")
        self.assertEqual(r.stdout.strip(), "api: started", r.stdout + r.stderr)
        wt = os.path.join(self.repo, ".claude", "worktrees", "api")
        self.assertEqual(self.git.git("-C", wt, "rev-parse", "HEAD").stdout.strip(), sha)

    def test_brief_path_with_space(self):
        self.project(api_brief="briefs/my api.md")
        self.nothing_merged()
        r = self.fleet_run("api")
        self.assertEqual(r.stdout.strip(), "api: started", r.stdout + r.stderr)
        argv = self.argv_of("api")
        self.assertEqual(argv[-1], "Read and follow your brief: " + os.path.join(
            self.fleet.home, "fleet", "myapp", "briefs", "my api.md"))

    def test_gh_failure_means_unknown_merge_state(self):
        self.project()
        self.fleet.set_stub("gh", "", code=1, when="pr list")
        r = self.fleet_run("ui")
        self.assertEqual(r.stdout.strip(), "ui: waiting (after: api; merge state unknown \u2014 gh unavailable)")
        self.assertNotIn("myapp/ui", self.sessions() if os.path.exists(
            os.path.join(self.fleet.home, ".local/state/fleet/sessions.json")) else {})

    def test_gh_garbage_means_unknown_merge_state(self):
        self.project()
        self.fleet.set_stub("gh", "not json", when="pr list")
        r = self.fleet_run("ui")
        self.assertIn("merge state unknown", r.stdout)
        self.assertEqual(r.returncode, 0)

    def test_prunable_worktree_says_prune(self):
        self.project()
        self.nothing_merged()
        wt = os.path.join(self.repo, ".claude", "worktrees", "api")
        self.git.git("worktree", "add", "-b", "base-api", wt, "base")
        import shutil
        shutil.rmtree(wt)
        r = self.fleet_run("api")
        self.assertEqual(r.returncode, 1)
        self.assertIn("run: git worktree prune", r.stdout)

    def test_setup_gets_env(self):
        self.project(types_extra="    setup: echo $FLEET_TRACK $FLEET_PORT_OFFSET > .env-probe\n")
        self.nothing_merged()
        self.assertEqual(self.fleet_run().returncode, 0)
        with open(os.path.join(self.repo, ".claude", "worktrees", "types", ".env-probe")) as f:
            self.assertEqual(f.read().strip(), "types 100")

    def test_setup_lines_are_printed_when_fleet_yaml_changed(self):
        d = self.project(api_extra="    setup: echo one\n", head="checks: [make check]\n")
        self.nothing_merged()
        r = self.fleet_run("api")
        self.assertIn("setup for api: echo one", r.stdout.splitlines())
        self.assertIn("checks for myapp: make check", r.stdout.splitlines())
        self.fleet.run(["fleet", "stop", "myapp/api"])
        r = self.fleet_run("api")
        self.assertNotIn("setup for api", r.stdout)
        self.project(api_extra="    setup: echo two\n", head="checks: [make check]\n")
        self.fleet.run(["fleet", "stop", "myapp/api"])
        r = self.fleet_run("api")
        self.assertIn("setup for api: echo two", r.stdout.splitlines())
        self.assertNotIn("echo one", r.stdout)

    def test_relaunch_is_idempotent(self):
        self.project()
        self.nothing_merged()
        self.fleet_run()
        ids = {k: v["session_id"] for k, v in self.sessions().items()}
        n = len(self.git.worktrees())
        r = self.fleet_run()
        self.assertEqual(r.stdout.splitlines(),
                         ["api: already running", "types: already running", "ui: waiting (after: api)"])
        self.assertEqual({k: v["session_id"] for k, v in self.sessions().items()}, ids)
        self.assertEqual(len(self.git.worktrees()), n)

    def test_relaunch_after_stop_reuses_everything(self):
        self.project()
        self.nothing_merged()
        self.fleet_run()
        before = self.sessions()["myapp/api"]
        from fleetlib import supervisor
        supervisor.set_enabled("myapp/api", False)
        self.fleet.tmux("kill-window", "-t", "=fleet:=myapp/api")
        wt = self.git.worktrees()
        r = self.fleet_run("api")
        self.assertEqual(r.stdout.strip(), "api: started")
        after = self.sessions()["myapp/api"]
        self.assertEqual(after["session_id"], before["session_id"])
        self.assertTrue(after["enabled"])
        self.assertEqual(self.git.worktrees(), wt)
        self.assertTrue(wait_for(lambda: "myapp/api" in self.windows()))

    def test_launch_waiting_track_after_merge(self):
        self.project()
        self.fleet.set_stub("gh", '[{"number": 7}]', when="--head base-api")
        self.nothing_merged()
        r = self.fleet_run("ui")
        self.assertEqual(r.stdout.strip(), "ui: started")
        self.assertIn("myapp/ui", self.sessions())
        self.assertEqual(self.sessions()["myapp/ui"]["model"], "opus")

    def test_existing_remote_branch_is_reused(self):
        self.project()
        self.nothing_merged()
        sha = self.git.push_branch("base-api", "api.txt", "from before\n")
        r = self.fleet_run("api")
        self.assertEqual(r.stdout.strip(), "api: started", r.stderr)
        wt = os.path.join(self.repo, ".claude", "worktrees", "api")
        self.assertEqual(self.git.git("-C", wt, "rev-parse", "HEAD").stdout.strip(), sha)
        self.assertTrue(os.path.exists(os.path.join(wt, "api.txt")))
        self.assertEqual(self.git.git("-C", wt, "rev-parse", "--abbrev-ref", "@{u}").stdout.strip(), "origin/base-api")

    def test_setup_failure_skips_track(self):
        self.project(api_extra="    setup: exit 3\n")
        self.nothing_merged()
        r = self.fleet_run()
        self.assertEqual(r.returncode, 1)
        self.assertIn("api: setup failed (exit 3)", r.stdout.splitlines())
        self.assertIn("types: started", r.stdout.splitlines())
        self.assertNotIn("myapp/api", self.sessions())

    def test_repo_not_trusted(self):
        self.project()
        self.nothing_merged()
        os.unlink(os.path.join(self.fleet.home, ".claude.json"))
        r = self.fleet_run("api")
        self.assertEqual(r.returncode, 1)
        self.assertIn("api: repo not trusted — ask the human to run: fleet-trust " + self.repo, r.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.fleet.home, ".local/state/fleet/sessions.json"))
                         and "myapp/api" in self.sessions())

    def test_stale_directory_at_worktree_path_is_an_error(self):
        self.project()
        self.nothing_merged()
        stale = os.path.join(self.repo, ".claude", "worktrees", "api")
        os.makedirs(stale)
        with open(os.path.join(stale, "keep.txt"), "w") as f:
            f.write("mine\n")
        r = self.fleet_run("api")
        self.assertEqual(r.returncode, 1)
        self.assertIn("api: ", r.stdout)
        self.assertIn("not a worktree", r.stdout)
        self.assertTrue(os.path.exists(os.path.join(stale, "keep.txt")))

    def test_repo_with_spaces_in_path(self):
        g = GitRepo(os.path.join(self.fleet.home, "my src"), clone_name="it's a repo")
        self.trust(g.clone)
        self.project(repo=g.clone)
        self.nothing_merged()
        r = self.fleet_run("api")
        self.assertEqual(r.stdout.strip(), "api: started", r.stdout + r.stderr)
        cwd = os.path.join(g.clone, ".claude", "worktrees", "api")
        self.assertTrue(os.path.isdir(cwd))
        logs = wait_for(lambda: self.fleet.stub_log("claude"))
        self.assertTrue(logs)
        self.assertTrue(wait_for(lambda: "myapp/api" in self.windows()))

    def test_track_name_ambiguous_across_projects(self):
        self.project()
        self.other()
        self.nothing_merged()
        r = self.fleet_run("api")
        self.assertEqual(r.returncode, 1)
        self.assertIn("myapp", r.stderr + r.stdout)
        self.assertIn("other", r.stderr + r.stdout)
        r = self.fleet_run("--project", "other", "api")
        self.assertEqual(r.stdout.strip(), "api: started", r.stdout + r.stderr)

    def test_several_projects_without_project_or_track_is_an_error(self):
        self.project()
        self.other()
        self.nothing_merged()
        r = self.fleet_run()
        self.assertEqual(r.returncode, 1)
        self.assertIn("several projects: use --project <name>", r.stderr)
        self.assertIn("myapp", r.stderr)
        self.assertIn("other", r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertFalse(os.path.exists(os.path.join(self.fleet.home, ".local/state/fleet/sessions.json")))

    def test_unique_track_name_works_without_project(self):
        self.project()
        self.other()
        self.nothing_merged()
        with open(os.path.join(self.fleet.home, "fleet", "other", "fleet.yaml")) as f:
            y = f.read().replace("  types:", "  extra:").replace("base-types", "base-extra")
        with open(os.path.join(self.fleet.home, "fleet", "other", "fleet.yaml"), "w") as f:
            f.write(y)
        r = self.fleet_run("extra")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.strip(), "extra: started")
        self.assertEqual(list(self.sessions()), ["other/extra"])

    def test_track_record_is_pure(self):
        self.project()
        from fleetlib import config, project
        from fleetlib.commands import launch
        cfg = config.load_config()
        p = project.load_project("myapp", cfg)
        rec = launch.track_record(p, p.tracks["ui"], cfg)
        self.assertEqual((rec["name"], rec["model"], rec["rc"], rec["kind"]), ("myapp/ui", "opus", "ui", "track"))
        self.assertEqual(rec["cwd"], project.worktree_path(p, "ui"))
        self.assertFalse(os.path.exists(rec["cwd"]))
        self.assertFalse(os.path.exists(os.path.join(self.fleet.home, ".local/state/fleet/sessions.json")))
