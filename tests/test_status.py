import json
import os
import time

from tests.helpers import FleetTestCase
from tests.test_launch import wait_for

YAML = """\
repo: {repo}
base: base
tracks:
  api:
    branch: base-api
    brief: briefs/api.md
    plan: PLAN.md
  types: {{ branch: base-types, brief: briefs/types.md }}
  ui: {{ branch: base-ui, brief: briefs/ui.md, after: [api] }}
"""

PLAN = """\
# Plan
- [x] one
- [x] two
  - [X] three
- [x] four
- [ ] five
- [ ] six
- [ ] seven
- [ ] eight
- [ ] nine
text - [x] not a box
"""

PRS = [
    {"number": 11, "headRefName": "base-api", "state": "CLOSED", "isDraft": False},
    {"number": 12, "headRefName": "base-api", "state": "OPEN", "isDraft": True},
    {"number": 13, "headRefName": "base-types", "state": "OPEN", "isDraft": False},
    {"number": 14, "headRefName": "unrelated", "state": "OPEN", "isDraft": False},
]


class StatusBase(FleetTestCase):
    def setUp(self):
        super().setUp()
        self.repo = os.path.join(self.fleet.home, "src")
        self.pdir = os.path.join(self.fleet.home, "fleet", "myapp")
        self.mkproject("myapp", self.repo)

    def mkproject(self, name, repo):
        d = os.path.join(self.fleet.home, "fleet", name)
        os.makedirs(os.path.join(d, "briefs"), exist_ok=True)
        for t in ("api", "types", "ui"):
            os.makedirs(os.path.join(repo, ".claude", "worktrees", t), exist_ok=True)
            with open(os.path.join(d, "briefs", t + ".md"), "w") as f:
                f.write("# " + t + "\n")
        with open(os.path.join(d, "fleet.yaml"), "w") as f:
            f.write(YAML.format(repo=repo))
        return d

    def load(self, name="myapp"):
        from fleetlib import config, project
        cfg = config.load_config()
        return cfg, project.load_project(name, cfg)

    def register(self, track, enabled=True, mtime=None, text="Opened draft PR #12.", project="myapp"):
        from fleetlib import paths, supervisor, transcript
        from fleetlib.commands import launch
        cfg, p = self.load(project)
        rec = supervisor.register(launch.track_record(p, p.tracks[track], cfg))
        supervisor.set_enabled(rec["name"], enabled)
        if mtime is not None:
            path = transcript.path_for(rec["cwd"], rec["session_id"])
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(json.dumps({"type": "assistant", "message": {
                    "content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}}) + "\n")
            os.utime(path, (mtime, mtime))
        return rec

    def gh(self, prs=PRS, code=0, out=None):
        self.fleet.set_stub("gh", out if out is not None else json.dumps(prs), code=code, when="pr list")


class StatusTests(StatusBase):
    def rows(self, now):
        from fleetlib import status
        return {r["track"]: r for r in status.track_rows(self.load()[1], now=now)}

    def test_rows_for_the_spec_example(self):
        from fleetlib import supervisor
        with open(os.path.join(self.repo, ".claude", "worktrees", "api", "PLAN.md"), "w") as f:
            f.write(PLAN)
        now = time.time()
        self.register("api", mtime=now - 120)
        self.register("types", enabled=False, mtime=now - 3600)
        self.gh()
        supervisor.sync()
        self.assertTrue(wait_for(lambda: "myapp/api" in __import__("fleetlib.tmux", fromlist=["x"]).windows()))
        rows = self.rows(now)
        self.assertEqual(list(rows), ["api", "types", "ui"])
        self.assertEqual(rows["api"], {"track": "api", "state": "running", "tasks": "4/9", "pr": "#12", "last": "2m ago"})
        self.assertEqual(rows["types"], {"track": "types", "state": "stopped", "tasks": "-", "pr": "#13", "last": "1h ago"})
        self.assertEqual(rows["ui"], {"track": "ui", "state": "waiting", "tasks": "-", "pr": "-", "last": "after: api"})

    def test_one_gh_call_per_project(self):
        self.gh()
        self.rows(time.time())
        calls = [c for c in self.fleet.stub_log("gh") if c[:2] == ["pr", "list"]]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][calls[0].index("--state") + 1], "all")
        self.assertEqual(calls[0][calls[0].index("--json") + 1], "number,headRefName,state,isDraft,isCrossRepository")

    def test_gh_failures_give_question_mark_not_a_crash(self):
        for kw in ({"code": 1}, {"out": "garbage"}, {"out": '{"a": 1}'}):
            path = os.path.join(self.fleet.home, ".stub", "gh.replies")
            if os.path.exists(path):
                os.unlink(path)
            self.gh(**kw)
            rows = self.rows(time.time())
            self.assertEqual({r["pr"] for r in rows.values()}, {"?"}, kw)
            self.assertEqual(rows["ui"]["state"], "waiting")

    def test_waiting_ends_when_the_dependency_merged(self):
        merged = PRS + [{"number": 15, "headRefName": "base-api", "state": "MERGED", "isDraft": False}]
        self.gh(merged)
        rows = self.rows(time.time())
        self.assertEqual(rows["ui"]["state"], "down")
        self.assertEqual(rows["ui"]["last"], "-")
        self.assertEqual(rows["api"]["pr"], "#12")  # open PR preferred over merged/closed ones

    def test_registered_without_window_is_down_and_bare_shell_is_exited(self):
        from fleetlib import tmux
        self.gh([])
        self.register("api")
        self.register("types")
        tmux.ensure_server()
        tmux.new_window("myapp/types", self.repo, "exec bash -l")
        self.assertTrue(wait_for(lambda: "myapp/types" in tmux.windows()))
        rows = self.rows(time.time())
        self.assertEqual(rows["api"]["state"], "down")
        self.assertEqual(rows["types"]["state"], "exited")

    def test_state_hook_can_refine_running(self):
        from fleetlib import status, supervisor, tmux
        self.gh([])
        self.assertIsNone(status.STATE_HOOK)
        self.register("api")
        supervisor.sync()
        self.assertTrue(wait_for(lambda: tmux.windows().get("myapp/api")))
        seen = []

        def hook(p, track, rec, info, pane):
            seen.append((p.name, track, rec["name"], info.exists))
            return "coding"
        status.STATE_HOOK = hook
        try:
            self.assertEqual(self.rows(time.time())["api"]["state"], "coding")
            self.assertEqual(seen, [("myapp", "api", "myapp/api", False)])
            status.STATE_HOOK = lambda *a: None
            self.assertEqual(self.rows(time.time())["api"]["state"], "running")
            status.STATE_HOOK = lambda *a: 1 / 0
            self.assertEqual(self.rows(time.time())["api"]["state"], "running")
        finally:
            status.STATE_HOOK = None

    def test_last_formats(self):
        from fleetlib import status
        f = status.ago
        self.assertEqual([f(0), f(59), f(60), f(3599), f(3600), f(86399), f(86400), f(3 * 86400 + 5)],
                         ["just now", "just now", "1m ago", "59m ago", "1h ago", "23h ago", "1d ago", "3d ago"])
        self.assertEqual(f(-5), "just now")

    def test_default_plan_is_newest_plans_file_in_worktree(self):
        wt = os.path.join(self.repo, ".claude", "worktrees", "types")
        for name, boxes, mt in (("old.md", "- [x] a\n", 1000), ("new.md", "- [x] a\n- [ ] b\n- [ ] c\n", 2000)):
            d = os.path.join(wt, "docs", "team", "plans")
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, name), "w") as f:
                f.write(boxes)
            os.utime(os.path.join(d, name), (mt, mt))
        self.gh([])
        self.assertEqual(self.rows(time.time())["types"]["tasks"], "1/3")
        self.assertEqual(self.rows(time.time())["api"]["tasks"], "-")

    def test_plan_without_boxes_or_missing_is_dash(self):
        with open(os.path.join(self.repo, ".claude", "worktrees", "api", "PLAN.md"), "w") as f:
            f.write("nothing here\n")
        self.gh([])
        self.assertEqual(self.rows(time.time())["api"]["tasks"], "-")

    def test_format_table_matches_the_spec_layout(self):
        from fleetlib import status
        rows = [
            {"track": "api", "state": "coding", "tasks": "4/9", "pr": "#12", "last": "2m ago"},
            {"track": "types", "state": "finished", "tasks": "6/6", "pr": "#13", "last": "1h ago"},
            {"track": "ui", "state": "waiting", "tasks": "-", "pr": "-", "last": "after: api"},
        ]
        self.assertEqual(status.format_table(rows).splitlines(), [
            "track  state     tasks  PR   last",
            "api    coding    4/9    #12  2m ago",
            "types  finished  6/6    #13  1h ago",
            "ui     waiting   -      -    after: api",
        ])


class StatusCommandTests(StatusBase):
    def st(self, *args):
        return self.fleet.run(["fleet", "status", *args])

    def test_all_tracks_of_the_only_project(self):
        self.gh()
        r = self.st()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        lines = r.stdout.splitlines()
        self.assertEqual(lines[0].split(), ["track", "state", "tasks", "PR", "last"])
        self.assertEqual([l.split()[0] for l in lines[1:]], ["api", "types", "ui"])
        self.assertIn("waiting", lines[3])

    def test_several_projects_are_grouped_and_project_flag_selects(self):
        other = os.path.join(self.fleet.home, "src2")
        self.mkproject("other", other)
        self.gh()
        r = self.st()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("myapp\n", r.stdout)
        self.assertIn("other\n", r.stdout)
        self.assertEqual(len([c for c in self.fleet.stub_log("gh") if c[:2] == ["pr", "list"]]), 2)
        r = self.st("--project", "other")
        self.assertNotIn("myapp", r.stdout)
        self.assertEqual(r.returncode, 0)

    def test_track_detail_adds_trimmed_last_message_and_pr(self):
        now = time.time()
        self.register("api", mtime=now - 30, text="First line.\n\n" + "word " * 100)
        self.gh()
        r = self.st("api")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = r.stdout.splitlines()
        self.assertEqual(out[0].split(), ["track", "state", "tasks", "PR", "last"])
        self.assertEqual(len(out), 4, r.stdout)
        self.assertTrue(out[2].startswith("last message: First line. word word"))
        self.assertLessEqual(len(out[2]) - len("last message: "), 200)
        self.assertTrue(out[2].endswith("…"))
        self.assertEqual(out[3], "PR: #12 open (draft)")

    def test_track_detail_without_transcript_or_pr(self):
        self.gh([])
        r = self.st("types")
        self.assertIn("last message: -", r.stdout)
        self.assertIn("PR: -", r.stdout)

    def test_unknown_track_is_an_error(self):
        self.gh([])
        r = self.st("nope")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no track named 'nope'", r.stderr)


class StopStartTests(StatusBase):
    def run_cmd(self, *a):
        return self.fleet.run(["fleet", *a])

    def windows(self):
        return set(self.fleet.tmux("list-windows", "-t", "=fleet", "-F", "#{window_name}").stdout.split())

    def sessions(self):
        with open(os.path.join(self.fleet.home, ".local/state/fleet/sessions.json")) as f:
            return {s["name"]: s for s in json.load(f)["sessions"]}

    def start_api(self):
        from fleetlib import supervisor
        rec = self.register("api", mtime=time.time() - 10)
        supervisor.sync()
        self.assertTrue(wait_for(lambda: "myapp/api" in self.windows()))
        return rec

    def test_stop_disables_and_kills_the_window_and_start_resumes_it(self):
        rec = self.start_api()
        r = self.run_cmd("stop", "api")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.strip(), "myapp/api: stopped")
        self.assertNotIn("myapp/api", self.windows())
        self.assertFalse(self.sessions()["myapp/api"]["enabled"])
        argv_path = os.path.join(self.fleet.home, ".stub", "claude.argv.api")
        os.unlink(argv_path)
        r = self.run_cmd("start", "api")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.strip(), "myapp/api: started")
        self.assertTrue(self.sessions()["myapp/api"]["enabled"])
        self.assertTrue(wait_for(lambda: "myapp/api" in self.windows()))
        self.assertTrue(wait_for(lambda: os.path.exists(argv_path) and os.path.getsize(argv_path) > 0))
        with open(argv_path) as f:
            argv = f.read().splitlines()
        self.assertEqual(argv[argv.index("--resume") + 1], rec["session_id"])

    def test_project_slash_track_and_ambiguity(self):
        self.mkproject("other", os.path.join(self.fleet.home, "src2"))
        self.register("api")
        self.register("api", project="other")
        r = self.run_cmd("stop", "api")
        self.assertEqual(r.returncode, 1)
        self.assertIn("myapp/api", r.stderr)
        self.assertIn("other/api", r.stderr)
        self.assertTrue(self.sessions()["myapp/api"]["enabled"])
        self.assertTrue(self.sessions()["other/api"]["enabled"])
        r = self.run_cmd("stop", "other/api")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.sessions()["other/api"]["enabled"])
        self.assertTrue(self.sessions()["myapp/api"]["enabled"])
        r = self.run_cmd("stop", "--project", "myapp", "api")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.sessions()["myapp/api"]["enabled"])

    def test_governor_is_allowed(self):
        from fleetlib import supervisor
        supervisor.register({"name": "governor", "cwd": self.repo, "kind": "governor"})
        r = self.run_cmd("stop", "governor")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.sessions()["governor"]["enabled"])
        r = self.run_cmd("start", "governor")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self.sessions()["governor"]["enabled"])

    def test_errors(self):
        for args in (("stop",), ("start",), ("stop", "nope"), ("start", "nope"), ("stop", "myapp/nope"),
                     ("stop", "ghost/api"), ("stop", "api", "types"), ("stop", "--bogus", "api")):
            self.assertEqual(self.run_cmd(*args).returncode, 1, args)

    def test_track_never_launched(self):
        for cmd in ("stop", "start"):
            r = self.run_cmd(cmd, "types")
            self.assertEqual(r.returncode, 1, cmd)
            self.assertIn("fleet launch", r.stderr)


LONG = os.path.join(os.path.dirname(__file__), "fixtures", "ledger_long.md")


class TaskCountTests(StatusBase):
    def wt(self, t="api"):
        return os.path.join(self.repo, ".claude", "worktrees", t)

    def put(self, rel, text, t="api"):
        path = os.path.join(self.wt(t), rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def tasks(self, track="api"):
        from fleetlib import status
        self.gh([])
        return {r["track"]: r for r in status.track_rows(self.load()[1])}[track]["tasks"]

    def defaults_plan(self, value):
        with open(os.path.join(self.pdir, "fleet.yaml"), "a") as f:
            f.write(f"defaults:\n  plan: {value}\n")

    def test_long_ledger_fixture_is_25_of_25(self):
        with open(LONG) as f:
            self.put("PLAN.md", f.read())
        self.assertEqual(self.tasks(), "25/25")

    def test_headings_without_ledger_are_none_done(self):
        self.put("PLAN.md", "### Task 1: a\n- [x] step\n## Task 2a — b\n# Task 3\n")
        self.assertEqual(self.tasks(), "0/3")

    def test_partial_ledger_and_duplicate_lines(self):
        self.put("PLAN.md", "### Task 1: a\n### Task 2: b\n### Task 3: c\n"
                 "- Task 1 - abc1234 - review: clean\n- Task 1 - abc1234 - review: fixes\n"
                 "- Task 2 — see next commit — review: fixes: long, (notes)\n")
        self.assertEqual(self.tasks(), "2/3")

    def test_each_separator_and_letter_ids(self):
        from fleetlib import tasks
        for sep in ("-", "–", "—", ":"):
            self.assertEqual(tasks.count(f"- Task 12a {sep} abc1234 {sep} review: clean\n"), (1, 1), sep)
        self.assertEqual(tasks.count("Task 4 - abc1234 - review: clean\n"), (1, 1))

    def test_brief_template_ledger_lines_parse(self):
        from fleetlib import tasks
        with open(os.path.join(os.path.dirname(__file__), "..", "templates", "brief.md")) as f:
            lines = [x for x in f.read().splitlines() if x.strip().startswith("- Task 3 - abc1234 - review:")]
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertEqual(tasks.count(line), (1, 1), line)

    def test_checkboxes_count_when_no_task_ids(self):
        self.put("PLAN.md", "- [x] a\n- [ ] b\n")
        self.assertEqual(self.tasks(), "1/2")

    def test_checkbox_steps_under_task_headings_are_ignored(self):
        self.put("PLAN.md", "### Task 1: a\n- [x] s1\n- [x] s2\n### Task 2: b\n- [ ] s\n"
                 "- Task 1 - abc1234 - review: clean\n")
        self.assertEqual(self.tasks(), "1/2")

    def test_defaults_plan_file(self):
        self.put("docs/all.md", "### Task 1: a\n### Task 2: b\n- Task 1 - abc1234 - review: clean\n", "types")
        self.defaults_plan("docs/all.md")
        self.assertEqual(self.tasks("types"), "1/2")
        self.assertEqual(self.tasks("ui"), "-")

    def test_track_plan_beats_defaults_plan(self):
        self.put("PLAN.md", "- [x] a\n- [x] b\n")
        self.put("docs/all.md", "### Task 1: a\n")
        self.defaults_plan("docs/all.md")
        self.assertEqual(self.tasks("api"), "2/2")

    def test_absolute_defaults_plan(self):
        path = os.path.join(self.fleet.home, "elsewhere.md")
        with open(path, "w") as f:
            f.write("### Task 1: a\n### Task 2: b\n")
        self.defaults_plan(path)
        self.assertEqual(self.tasks("ui"), "0/2")

    def test_defaults_plan_folder_picks_the_tracks_file(self):
        for name in ("track-a-api.md", "track-b-types.md", "overview.md", "notes-types.md"):
            self.put("docs/plans/" + name, "### Task 1: a\n### Task 2: b\n" + (
                "- Task 1 - abc1234 - review: clean\n" if name == "track-b-types.md" else ""), "types")
        self.put("docs/plans/overview.md", "### Task 1: a\n", "ui")
        self.defaults_plan("docs/plans")
        self.assertEqual(self.tasks("types"), "1/2")
        self.assertEqual(self.tasks("ui"), "-")

    def test_plan_folder_matching_rules(self):
        from fleetlib import tasks
        d = os.path.join(self.fleet.home, "plans")
        os.makedirs(d)
        for n in ("zz-api-notes.md", "track-b-api.md", "track-a-apix.md", "api.md", "readme.txt"):
            open(os.path.join(d, n), "w").close()
        for name in ("api.md", "track-b-api.md", "zz-api-notes.md"):
            self.assertEqual(os.path.basename(tasks.pick_in_folder(d, "api")), name)
            os.unlink(os.path.join(d, name))
        self.assertIsNone(tasks.pick_in_folder(d, "api"))
        self.assertIsNone(tasks.pick_in_folder(os.path.join(d, "nope"), "api"))

    def test_track_plan_may_be_a_folder(self):
        self.put("plans/track-a-api.md", "### Task 1: a\n")
        p = os.path.join(self.pdir, "fleet.yaml")
        with open(p) as f:
            text = f.read().replace("plan: PLAN.md", "plan: plans")
        with open(p, "w") as f:
            f.write(text)
        self.assertEqual(self.tasks("api"), "0/1")

    def test_folder_prefers_exact_over_suffix_and_words(self):
        from fleetlib import tasks
        d = os.path.join(self.fleet.home, "pl")
        os.makedirs(d)
        for n in ("track-a-api-core.md", "track-b-api.md"):
            open(os.path.join(d, n), "w").close()
        self.assertEqual(os.path.basename(tasks.pick_in_folder(d, "api")), "track-b-api.md")
        os.unlink(os.path.join(d, "track-b-api.md"))
        self.assertEqual(os.path.basename(tasks.pick_in_folder(d, "api")), "track-a-api-core.md")
        d2 = os.path.join(self.fleet.home, "pl2")
        os.makedirs(d2)
        for n in ("api-v2.md", "api.md"):
            open(os.path.join(d2, n), "w").close()
        self.assertEqual(os.path.basename(tasks.pick_in_folder(d2, "api")), "api.md")

    def test_only_clean_or_fixes_reviews_are_done(self):
        from fleetlib import tasks
        for line in ("- Task 5 - abc1234 - review: pending", "Task 6: depends on Task 5 - review: after 5 lands"):
            self.assertIsNone(tasks.count(line + "\n"), line)
        self.assertEqual(tasks.count("- Task 5 - abc1234 - review: fixes\n"), (1, 1))
        self.assertEqual(tasks.count("### Task 5\n- Task 5 - abc1234 - review: pending\n"), (0, 1))

    def test_fenced_blocks_are_ignored(self):
        from fleetlib import tasks
        text = "### Task 1: a\n```\n### Task 2: x\n- Task 1 - abc1234 - review: clean\n```\n~~~md\n- [x] q\n~~~\n"
        self.assertEqual(tasks.count(text), (0, 1))
        self.assertEqual(tasks.count("### Task 1: a\n```\n### Task 2: never closed\n"), (0, 1))

    def test_ids_lowercase_headings_and_list_prefixes(self):
        from fleetlib import tasks
        self.assertEqual(tasks.count("### Task 12a: x\n- Task 12A - abc1234 - review: clean\n"), (1, 1))
        self.assertEqual(tasks.count("## task 3 - x\n"), (0, 1))
        self.assertEqual(tasks.count("- [x] Task 1 - abc1234 - review: clean\n1. Task 2 - abc1234 - review: fixes\n"),
                         (2, 2))

    def test_separator_does_not_span_lines(self):
        from fleetlib import tasks
        self.assertIsNone(tasks.count("Task 1 -\n abc1234 - review: clean\n"))

    def test_plan_must_be_a_string(self):
        from fleetlib import project
        p = os.path.join(self.pdir, "fleet.yaml")
        with open(p) as f:
            text = f.read()
        with open(p, "w") as f:
            f.write(text.replace("plan: PLAN.md", "plan: [a, b]"))
        with self.assertRaises(project.ProjectError) as cm:
            self.load()
        self.assertIn("tracks.api.plan", str(cm.exception))
        with open(p, "w") as f:
            f.write(text + "defaults:\n  plan: 5\n")
        with self.assertRaises(project.ProjectError) as cm:
            self.load()
        self.assertIn("defaults.plan", str(cm.exception))
