"""The agent-fleet board: render sections, safety of publish, CSV hygiene, tick contract. No real remote, no real gh."""
import csv
import io
import json
import os
import shutil
import subprocess
import tempfile
from unittest import mock

from tests.gitrepo import IDENT
from tests.helpers import FleetTestCase

SSH = "git" + "@github.com:x/agent-fleet-board.git"
NOW = 1_792_000_000  # 2026-10-14, a fixed instant
SECRET = "sk-FAKE-SECRET-0123456789abcdef"


class BoardBase(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib.pool import board, config, queue
        self.board, self.queue = board, queue
        self.db = queue.open_db()
        self.cfg = config.load()
        self.cfg["lanes"] = {"ux-ds2": {"repos": ["workflow-builder"]}, "ce-o7": {"repos": ["workflow-builder"]}}
        self.cfg["cap_file"] = os.path.join(self.fleet.home, "nocap.json")
        self.cfg["baseline_file"] = os.path.join(self.fleet.home, "health.json")
        p = mock.patch("fleetlib.pool.lanes.states", return_value={})
        p.start()
        self.addCleanup(p.stop)

    def add(self, id, title="A task", state="todo", **kw):
        self.queue.upsert_task(self.db, id, "PLAN", kw.pop("repo", "workflow-builder"), title, "/p.md", "h", kw.pop("deps", []))
        fields = {"state": state, "updated": NOW, **kw}
        self.queue.set_state(self.db, id, **fields)


class RenderTest(BoardBase):
    def test_board_sections_present(self):
        self.add("T1")
        text = self.board.render(self.db, self.cfg, NOW)
        for s in ("## Dispatcher", "## Lanes", "## Queue", "## Reviews", "## Events", "## Pilot", "## Chart"):
            self.assertIn(s, text)
        self.assertIn("LIVE", text)
        self.assertNotIn("SHADOW", text)
        self.assertIn("SHADOW", self.board.render(self.db, self.cfg, NOW, shadow=True))

    def test_lease_minutes_left(self):
        from fleetlib.pool.lanes import LaneState
        self.add("T1", state="claimed", owner="ce-o7", lease_until=NOW + 17 * 60 + 30)
        states = {"ce-o7": LaneState("ce-o7", "busy", idle_s=0), "ux-ds2": LaneState("ux-ds2", "idle", idle_s=720)}
        text = self.board.render(self.db, self.cfg, NOW, states=states)
        row = next(l for l in text.splitlines() if l.startswith("| ce-o7"))
        self.assertIn("| T1 | claimed | 17 |", row)
        self.assertIn("| 12 |", next(l for l in text.splitlines() if l.startswith("| ux-ds2")))

    def test_pilot_targets_marked(self):
        with open(self.cfg["baseline_file"], "w") as f:
            json.dump({"2026-10-14": {"other": {"idle_with_work": 100, "tasks_merged": 1}}}, f)
        for i in range(10):  # 10 idle-with-ready minutes in the one (lane, day) pair that has samples (baseline 100)
            self.queue.log_event(self.db, NOW - 60 * i, "", "ux-ds2", "lane_idle", "ready")
        self.queue.log_event(self.db, NOW - 10, "T1", "ce-o7", "deliver", "card lost")
        rows = {m[0]: m for m in self.board.pilot_measures(self.db, self.cfg, NOW)}
        self.assertEqual(rows["idle-with-ready minutes per lane-day"][4], "PASS")
        self.assertEqual(rows["deliveries without a result"][3:], ("0", "MISS"))
        self.assertEqual(rows["dispatch interventions (7 days)"][4], "PASS")
        for i in range(10, 600):  # now far above 20% of the baseline
            self.queue.log_event(self.db, NOW - 60 * i, "", "ux-ds2", "lane_idle", "ready")
        rows = {m[0]: m for m in self.board.pilot_measures(self.db, self.cfg, NOW)}
        self.assertEqual(rows["idle-with-ready minutes per lane-day"][4], "MISS")
        text = self.board.render(self.db, self.cfg, NOW)
        self.assertIn("| MISS |", text)

    def test_no_pane_text_in_output(self):
        self.add("T1", state="blocked", note="pane: " + SECRET)
        self.queue.log_event(self.db, NOW - 5, "T1", "ce-o7", "deliver", "card " + SECRET)
        self.queue.log_event(self.db, NOW - 4, "T1", "ce-o7", "stall", SECRET)
        self.queue.log_event(self.db, NOW - 3, "T1", "ce-o7", "review", "CHANGES " + SECRET)
        text = self.board.render(self.db, self.cfg, NOW)
        self.assertNotIn(SECRET, text)
        self.assertNotIn(SECRET, self.board.queue_csv(self.db))
        self.board.append_series(self.db, NOW)
        with open(os.path.join(self.queue.pool_dir(), "series.csv")) as f:
            self.assertNotIn(SECRET, f.read())

    def test_titles_truncated_and_cells_safe(self):
        self.add("T1", title="x" * 100 + "|<b>")
        text = self.board.render(self.db, self.cfg, NOW)
        self.assertIn("x" * 57 + "...", text)
        self.assertNotIn("x" * 58, text)

    def test_pilot_is_n_a_without_samples(self):
        rows = {m[0]: m for m in self.board.pilot_measures(self.db, self.cfg, NOW)}
        self.assertEqual(rows["idle-with-ready minutes per lane-day"][4], "n/a")
        self.assertEqual(rows["deliveries without a result"][4], "n/a")
        pilot = self.board.render(self.db, self.cfg, NOW).split("## Pilot")[1].split("## Chart")[0]
        self.assertEqual([l.split("|")[-2].strip() for l in pilot.splitlines() if l.startswith("| ") and "measure" not in l],
                         ["n/a", "n/a", "n/a", "n/a", "PASS"])  # only the zero interventions may read PASS

    def test_pilot_day_uses_the_cfg_timezone(self):
        self.cfg["timezone"] = "Pacific/Kiritimati"  # UTC+14: NOW is already the next local day
        self.queue.log_event(self.db, NOW - 60, "", "ux-ds2", "lane_idle", "ready")
        rows = {m[0]: m for m in self.board.pilot_measures(self.db, self.cfg, NOW, days=1)}
        self.assertEqual(rows["idle-with-ready minutes per lane-day"][1], "1.0")

    def test_render_uses_the_given_lane_states_and_never_asks_for_them(self):
        from fleetlib.pool.lanes import LaneState
        with mock.patch("fleetlib.pool.lanes.states", side_effect=AssertionError("claude agents called")):
            text = self.board.render(self.db, self.cfg, NOW, states={"ce-o7": LaneState("ce-o7", "idle", idle_s=60)})
        self.assertIn("| ce-o7 | idle |", text)

    def test_markdown_in_titles_is_escaped(self):
        self.add("T1", title="[click](http://evil) ![x](y)")
        text = self.board.render(self.db, self.cfg, NOW)
        row = next(l for l in text.splitlines() if l.startswith("| T1 |"))
        self.assertNotIn("](", row.replace("\\]\\(", ""))
        self.assertIn("\\[click\\]\\(", row)

    def test_mermaid_block_parses(self):
        import re
        for i in range(3):
            self.board.append_series(self.db, NOW - 3600 * i)
        text = self.board.render(self.db, self.cfg, NOW)
        m = re.search(r"```mermaid\n(xychart-beta\n.*?)\n```", text, re.S)
        self.assertTrue(m)
        self.assertEqual(len(re.findall(r"^    line \[", m.group(1), re.M)), 2)
        node, mmdc = shutil.which("node"), shutil.which("mmdc")
        if not (node and mmdc):
            self.skipTest("node or mermaid (mmdc) not installed")
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        src = os.path.join(d, "c.mmd")
        with open(src, "w") as f:
            f.write(m.group(1))
        r = subprocess.run([mmdc, "-i", src, "-o", os.path.join(d, "c.svg")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


class CsvTest(BoardBase):
    def test_csv_injection_and_quoting(self):
        self.add("T1", title="t", state="claimed", owner='=HYPERLINK("x")', plan="@SUM(1)")
        self.add("T2", state="claimed", owner="+1,2", plan='a"b')
        out = self.board.queue_csv(self.db)
        rows = {r[0]: r for r in csv.reader(io.StringIO(out))}
        self.assertEqual(rows["T1"][4], "'=HYPERLINK(\"x\")")
        self.assertEqual(rows["T1"][1], "'@SUM(1)")
        self.assertEqual(rows["T2"][4], "'+1,2")
        self.assertEqual(rows["T2"][1], 'a"b')
        self.assertEqual(self.board.csv_safe("-5 cmd"), "'-5 cmd")
        self.assertEqual(self.board.csv_safe(7), "7")

    def test_csv_strips_leading_space_and_fullwidth_formula_chars(self):
        for bad in ("  =1+1", "\u3000=1", "\uff1d1", "\uff0b1", "\uff0d1", "\uff20x", "\u00a0@x", "\t=1"):
            self.assertTrue(self.board.csv_safe(bad).startswith("'"), repr(bad))
        self.assertEqual(self.board.csv_safe("fine = ok"), "fine = ok")

    def test_queue_csv_plan_is_a_basename(self):
        self.queue.upsert_task(self.db, "T9", "/home/someone/plans/p9.md", "wb", "t", "/x", "h", [])
        rows = {r[0]: r for r in csv.reader(io.StringIO(self.board.queue_csv(self.db)))}
        self.assertEqual(rows["T9"][1], "p9.md")

    def test_series_appended_and_pruned(self):
        self.add("T1")
        self.add("T2", state="claimed", owner="ce-o7")
        self.board.append_series(self.db, NOW - 80 * 3600)
        self.board.append_series(self.db, NOW)
        self.assertEqual(self.board.read_series(), [(NOW, 1, 1)])


class PublishTest(BoardBase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.origin = os.path.join(self.tmp, "agent-fleet-board.git")
        env = dict(os.environ, **IDENT)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.origin], check=True, env=env)
        self.cfg["board_repo"] = self.origin
        self.cfg["board_clone"] = os.path.join(self.tmp, "clone")
        self.env = mock.patch.dict(os.environ, IDENT)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.add("T1")

    def log(self):
        return subprocess.run(["git", "-C", self.origin, "log", "--format=%s"], capture_output=True, text=True).stdout.split("\n")[:-1]

    def test_publish_pushes_new_commits_without_force(self):
        self.assertEqual(self.board.publish(self.cfg, NOW), "pushed")
        self.assertEqual(self.board.publish(self.cfg, NOW + 60), "unchanged")  # only the Updated line differs
        self.add("T2")
        self.assertEqual(self.board.publish(self.cfg, NOW + 120), "pushed")
        self.assertEqual(len(self.log()), 2)  # history kept: a second commit on top of the first
        files = subprocess.run(["git", "-C", self.origin, "ls-tree", "--name-only", "main"], capture_output=True, text=True).stdout.split()
        self.assertEqual(sorted(files), ["README.md", "queue.csv", "series.csv"])

    def test_heartbeat_republishes_when_readme_is_old(self):
        self.board.publish(self.cfg, NOW)
        self.assertEqual(self.board.publish(self.cfg, NOW + 16 * 60), "pushed")

    def test_publish_targets_only_board_repo(self):
        calls = []
        real = subprocess.run

        def spy(argv, *a, **k):
            calls.append(list(argv))
            return real(argv, *a, **k)
        with mock.patch("fleetlib.pool.board.subprocess.run", side_effect=spy):
            self.board.publish(self.cfg, NOW)
        self.assertTrue(calls)
        pushes = [c for c in calls if "push" in c]
        self.assertEqual(len(pushes), 1)
        self.assertNotIn("--force", pushes[0] + [""])
        self.assertFalse([c for c in calls if any(a in ("-f", "--force", "--force-with-lease", "rebase", "--amend") for a in c)])
        remotes = [a for c in calls for a in c if "fleet-board" in a]
        self.assertTrue(remotes)
        self.assertTrue(all(os.path.basename(r.rstrip("/")).startswith("agent-fleet-board") or "agent-fleet-board" in r for r in remotes))
        self.assertFalse([a for c in calls for a in c if a.endswith("/fleet-board") or a.endswith("/fleet-board.git")])

    def test_refuses_fleet_board_and_other_repos(self):
        for bad in ("dipesh-om/fleet-board", "https://github.com/dipesh-om/fleet-board.git", "git" + "@github.com:dipesh-om/fleet-board.git",
                    "/srv/fleet-board", "/srv/fleet-board.git/", "other/agent-fleet-board", "dipesh-om/agent-fleet", "", None,
                    "https://github.com/dipesh-om/fleet-board-agent-fleet-board2"):
            cfg = dict(self.cfg, board_repo=bad)
            with mock.patch("fleetlib.pool.board.subprocess.run") as run:
                res = self.board.publish(cfg, NOW)
            self.assertTrue(res.startswith("push failed"), (bad, res))
            run.assert_not_called()
        self.assertEqual(self.board.check_repo("dipesh-om/agent-fleet-board"), "https://github.com/dipesh-om/agent-fleet-board.git")
        self.assertEqual(self.board.check_repo(SSH), SSH)

    def test_refuses_a_clone_whose_origin_is_not_the_board(self):
        other = os.path.join(self.tmp, "fleet-board.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", other], check=True)
        subprocess.run(["git", "clone", "-q", other, self.cfg["board_clone"]], check=True, capture_output=True)
        res = self.board.publish(self.cfg, NOW)
        self.assertTrue(res.startswith("push failed"), res)
        self.assertEqual(subprocess.run(["git", "-C", other, "log"], capture_output=True, text=True).stdout, "")

    def test_push_failure_is_reported_not_raised(self):
        self.cfg["board_repo"] = os.path.join(self.tmp, "missing", "agent-fleet-board.git")
        self.assertTrue(self.board.publish(self.cfg, NOW).startswith("push failed"))

    def git_in_clone(self, *a):
        return subprocess.run(["git", "-C", self.cfg["board_clone"], *a], capture_output=True, text=True, check=True)

    def clone_first(self):
        self.assertEqual(self.board.publish(self.cfg, NOW), "pushed")

    def assert_refused(self, why):
        other = os.path.join(self.tmp, "fleet-board.git")
        before = subprocess.run(["git", "-C", other, "log"], capture_output=True, text=True).stdout
        res = self.board.publish(self.cfg, NOW + 3600)
        self.assertTrue(res.startswith("push failed"), (why, res))
        self.assertEqual(subprocess.run(["git", "-C", other, "log"], capture_output=True, text=True).stdout, before, why)

    def make_other(self):
        other = os.path.join(self.tmp, "fleet-board.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", other], check=True)
        return other

    def test_clone_config_cannot_redirect_the_push(self):
        self.clone_first()
        other = self.make_other()
        self.add("T2")  # so there is something new to publish
        for why, edit in (
                ("pushurl", ("config", "remote.origin.pushurl", other)),
                ("second url", ("config", "--add", "remote.origin.url", other)),
                ("insteadOf", ("config", "url." + other + ".insteadOf", self.origin))):
            self.git_in_clone(*edit)
            self.assert_refused(why)
            if why == "insteadOf":
                self.git_in_clone("config", "--unset", "url." + other + ".insteadOf")
            subprocess.run(["git", "-C", self.cfg["board_clone"], "config", "--unset-all", "remote.origin.pushurl"])
            subprocess.run(["git", "-C", self.cfg["board_clone"], "config", "--unset-all", "remote.origin.url"])
            self.git_in_clone("config", "remote.origin.url", self.origin)

    def test_git_env_vars_cannot_redirect_the_push(self):
        self.clone_first()
        other = self.make_other()
        self.add("T2")
        with mock.patch.dict(os.environ, {"GIT_DIR": other, "GIT_WORK_TREE": self.tmp,
                                          "GIT_INDEX_FILE": os.path.join(self.tmp, "idx")}):
            res = self.board.publish(self.cfg, NOW + 3600)
        self.assertEqual(res, "pushed")  # the variables were ignored, not obeyed
        self.assertEqual(subprocess.run(["git", "-C", other, "log"], capture_output=True, text=True).stdout, "")
        self.assertEqual(len(self.log()), 2)

    def test_symlink_to_fleet_board_is_refused(self):
        other = self.make_other()
        link = os.path.join(self.tmp, "agent-fleet-board")
        os.symlink(other, link)
        self.cfg["board_repo"] = link
        res = self.board.publish(self.cfg, NOW)
        self.assertTrue(res.startswith("push failed"), res)
        self.assertEqual(subprocess.run(["git", "-C", other, "log"], capture_output=True, text=True).stdout, "")

    def test_series_alone_does_not_make_a_commit_but_content_does(self):
        self.board.append_series(self.db, NOW, self.cfg)
        self.clone_first()
        self.board.append_series(self.db, NOW + 60, self.cfg)  # same counts, one more sample
        self.assertEqual(self.board.publish(self.cfg, NOW + 120), "unchanged")
        self.assertEqual(len(self.log()), 1)
        self.add("T2")
        self.assertEqual(self.board.publish(self.cfg, NOW + 180), "pushed")

    def test_unchanged_still_pushes_an_unpushed_local_commit(self):
        self.clone_first()
        with open(os.path.join(self.cfg["board_clone"], "stray.txt"), "w") as f:
            f.write("x\n")
        self.git_in_clone("add", "stray.txt")
        self.git_in_clone("commit", "-q", "-m", "local only")
        self.assertEqual(self.board.publish(self.cfg, NOW + 60), "pushed")
        self.assertEqual(len(self.log()), 2)

    def test_symlinked_files_in_the_clone_are_not_followed(self):
        self.clone_first()
        victim = os.path.join(self.tmp, "victim.txt")
        with open(victim, "w") as f:
            f.write("keep\n")
        readme = os.path.join(self.cfg["board_clone"], "README.md")
        os.unlink(readme)
        os.symlink(victim, readme)
        self.git_in_clone("add", "README.md")
        self.git_in_clone("commit", "-q", "-m", "evil symlink")
        self.add("T2")
        self.board.publish(self.cfg, NOW + 3600)
        with open(victim) as f:
            self.assertEqual(f.read(), "keep\n")
        self.assertFalse(os.path.islink(readme))

    def test_publish_is_bounded_by_a_time_budget(self):
        import time as _t
        stub = os.path.join(self.tmp, "bin")
        os.makedirs(stub)
        with open(os.path.join(stub, "git"), "w") as f:
            f.write("#!/bin/sh\nexec sleep 30\n")
        os.chmod(os.path.join(stub, "git"), 0o755)
        t0 = _t.time()
        with mock.patch.dict(os.environ, {"PATH": stub + ":" + os.environ["PATH"]}), \
                mock.patch.object(self.board, "GIT_TIMEOUT_S", 1), mock.patch.object(self.board, "BUDGET_S", 2):
            res = self.board.publish(self.cfg, NOW)
        self.assertTrue(res.startswith("push failed"), res)
        self.assertLess(_t.time() - t0, 6)

    def test_ssh_never_prompts_and_git_env_is_scrubbed(self):
        seen = []
        real = subprocess.run

        def spy(argv, *a, **k):
            seen.append(k.get("env") or {})
            return real(argv, *a, **k)
        with mock.patch.dict(os.environ, {"GIT_DIR": "/nonexistent", "GIT_ASKPASS": "x"}), \
                mock.patch("fleetlib.pool.board.subprocess.run", side_effect=spy):
            self.board.publish(self.cfg, NOW)
        self.assertTrue(seen)
        for env in seen:
            self.assertNotIn("GIT_DIR", env)
            self.assertIn("BatchMode=yes", env["GIT_SSH_COMMAND"])
            self.assertIn("ConnectTimeout=10", env["GIT_SSH_COMMAND"])

    def test_published_files_have_no_pane_text(self):
        self.add("T3", note=SECRET)
        self.queue.log_event(self.db, NOW - 5, "T3", "ce-o7", "deliver", "card " + SECRET)
        self.board.publish(self.cfg, NOW)
        out = subprocess.run(["git", "-C", self.origin, "show", "main:README.md"], capture_output=True, text=True).stdout
        self.assertIn("## Queue", out)
        for f in ("README.md", "queue.csv", "series.csv"):
            self.assertNotIn(SECRET, subprocess.run(["git", "-C", self.origin, "show", "main:" + f], capture_output=True, text=True).stdout)


class TickContractTest(BoardBase):
    def test_maybe_publish_every_fifth_tick(self):
        with mock.patch.object(self.board, "publish", return_value="pushed") as pub:
            got = [self.board.maybe_publish(self.cfg, n, NOW) for n in range(1, 11)]
            self.assertEqual(got, [None] * 4 + ["pushed"] + [None] * 4 + ["pushed"])
            self.assertEqual(pub.call_count, 2)
            self.board.maybe_publish(self.cfg, 5, 1_791_999_900, shadow=True)  # a multiple of 300 s
            self.assertIs(pub.call_args[1]["shadow"], True)

    def test_shadow_decides_statelessly_from_the_clock(self):
        with mock.patch.object(self.board, "publish", return_value="pushed") as pub:
            got = [self.board.maybe_publish(self.cfg, None, 300 + 60 * i, shadow=True, db=self.db) for i in range(10)]
        self.assertEqual(got, ["pushed"] + [None] * 4 + ["pushed"] + [None] * 4)

    def test_shadow_publish_without_the_snapshot_db_is_refused_and_opens_no_queue(self):
        with mock.patch.object(self.queue, "open_db", side_effect=AssertionError("opened the real queue")):
            res = self.board.publish(self.cfg, NOW, shadow=True)
        self.assertTrue(res.startswith("push failed"), res)

    def test_shadow_tick_step_writes_no_local_state(self):
        pd = self.queue.pool_dir()
        with mock.patch.object(self.board, "publish", return_value="pushed") as pub:
            self.board.tick_step(self.db, self.cfg, 300, shadow=True)
        self.assertEqual(pub.call_args[1]["db"], self.db)
        for f in ("series.csv", "board-tick.json", "board-backoff.json"):
            self.assertFalse(os.path.exists(os.path.join(pd, f)), f)

    def test_live_tick_step_passes_db_and_states(self):
        for i in range(5):
            with mock.patch.object(self.board, "publish", return_value="pushed") as pub:
                self.board.tick_step(self.db, self.cfg, NOW + 60 * i, states={"x": 1})
        self.assertEqual(pub.call_args[1]["db"], self.db)
        self.assertEqual(pub.call_args[1]["states"], {"x": 1})
        self.assertEqual(len(self.board.read_series()), 5)

    def test_failed_publish_backs_off_for_five_minutes(self):
        with mock.patch.object(self.board, "publish", return_value="push failed: net") as pub:
            self.board.maybe_publish(self.cfg, 5, NOW)
            self.assertIsNone(self.board.maybe_publish(self.cfg, 10, NOW + 60))  # inside the back-off
            self.assertEqual(pub.call_count, 1)
            self.board.maybe_publish(self.cfg, 15, NOW + 301)
            self.assertEqual(pub.call_count, 2)


class CliTest(BoardBase):
    def test_board_dry_run_prints_readme_and_pushes_nothing(self):
        from fleetlib.pool import cli
        buf = io.StringIO()
        with mock.patch("fleetlib.pool.config.load", return_value=self.cfg), \
                mock.patch.object(self.board, "publish") as pub, mock.patch("sys.stdout", buf):
            rc = cli.main(["board", "--dry-run"])
        self.assertEqual(rc, 0)
        self.assertIn("## Chart", buf.getvalue())
        pub.assert_not_called()


class ReadsTheTickTest(BoardBase):
    def test_reviews_reasons_and_errors_come_from_the_ticks_files(self):
        import time as _t
        pd = self.queue.pool_dir()
        self.add("T1", state="pr_open", owner="ce-o7", pr=7, head_sha="abcdef0123456789")
        self.queue.log_event(self.db, NOW - 5, "T1", "ce-o7", "review", "CHANGES")
        with open(os.path.join(pd, "reviews.json"), "w") as f:
            json.dump({"running": {"r-8-1": {"task": "T2", "pr": 8, "started": NOW - 600}}, "done": {}}, f)
        with open(os.path.join(pd, "lane-reasons-view.json"), "w") as f:
            json.dump([{"lane": "ce-o7", "code": "waiting_ci", "detail": SECRET}], f)
        with open(os.path.join(pd, "lanes.json"), "w") as f:  # lanes.py's size file: must not be read as reasons
            json.dump({"ce-o7": {"code": "WRONG"}}, f)
        stamp = lambda t: _t.strftime("%Y-%m-%dT%H:%M:%S+0000", _t.gmtime(t))
        with open(os.path.join(pd, "tick.log"), "w") as f:
            f.write("%s 6a collect failed:\nTraceback\n%s coordinator send failed:\n%s 7 old failed\n"
                    % (stamp(NOW - 60), stamp(NOW - 30), stamp(NOW - 7200)))
        text = self.board.render(self.db, self.cfg, NOW)
        self.assertIn("Errors in the last hour: 2", text)
        self.assertIn("| #8 | T2 |", text)
        self.assertIn("| #7 | T1 | CHANGES | abcdef01 |", text)
        self.assertIn("waiting_ci", text)
        self.assertNotIn("WRONG", text)
        self.assertNotIn(SECRET, text)


class TickWiringTest(BoardBase):
    def run_ticks(self, mode, n=10):
        from fleetlib.pool import tick
        with open(os.path.join(self.queue.pool_dir(), "pool.yaml"), "w") as f:
            json.dump({"mode": "live", "lanes": {}}, f)
        base = (NOW // 300) * 300
        with mock.patch("fleetlib.pool.tick.ghsync.sync", return_value=[]), \
                mock.patch("fleetlib.pool.tick.lanes.states", return_value={}), \
                mock.patch.object(self.board, "publish", return_value="pushed") as pub, \
                mock.patch("sys.stdout", io.StringIO()):
            for i in range(n):
                tick.run(base + 60 * i, mode)
        return pub

    def test_tick_calls_the_board_every_fifth_tick_and_samples_series(self):
        self.add("T1")
        pub = self.run_ticks("live")
        self.assertEqual(pub.call_count, 2)
        self.assertIs(pub.call_args[1]["shadow"], False)
        self.assertEqual(len(self.board.read_series()), 10)

    def test_shadow_ticks_publish_with_the_shadow_flag(self):
        pub = self.run_ticks("shadow")
        self.assertEqual(pub.call_count, 2)
        self.assertIs(pub.call_args[1]["shadow"], True)

    def test_dry_tick_does_not_touch_the_board(self):
        pub = self.run_ticks("dry", 5)
        pub.assert_not_called()
        self.assertEqual(self.board.read_series(), [])


class SampleNoiseTest(BoardBase):
    def test_idle_samples_do_not_push_real_events_out_or_change_the_readme(self):
        self.queue.log_event(self.db, NOW - 500, "T1", "ce-o7", "review", "CHANGES")
        before = self.board.render(self.db, self.cfg, NOW)
        for i in range(60):
            self.queue.log_event(self.db, NOW - 400 + i, "", "ux-ds2", "lane_idle", "ready")
        self.queue.log_event(self.db, NOW - 3, "", "ce-o7", "stall_detected", "12")
        after = self.board.render(self.db, self.cfg, NOW + 61)
        self.assertNotIn("lane_idle", after)
        self.assertNotIn("stall_detected", after)
        self.assertIn("| review |", after)
        self.assertEqual(self.board._stable(before.split("## Pilot")[0]), self.board._stable(after.split("## Pilot")[0]))

    def test_idle_measure_divides_by_sampled_lane_days(self):
        with open(self.cfg["baseline_file"], "w") as f:
            json.dump({"2026-10-14": {"other": {"idle_with_work": 100, "tasks_merged": 1}}}, f)
        for i in range(30):  # one lane, one day: 30 min / 1 pair = 30, not 30 / 14 lane-days
            self.queue.log_event(self.db, NOW - 60 * i, "", "ux-ds2", "lane_idle", "ready")
        rows = {m[0]: m for m in self.board.pilot_measures(self.db, self.cfg, NOW)}
        r = rows["idle-with-ready minutes per lane-day"]
        self.assertEqual((r[1], r[4]), ("30.0", "MISS"))

    def test_cap_json_that_is_a_list_is_ignored(self):
        with open(self.cfg["cap_file"], "w") as f:
            json.dump([1, 2], f)
        self.assertEqual(self.board._cap(self.cfg, NOW)[1], "computed")

    def test_pilot_merged_counts_only_pilot_lanes_like_metrics(self):
        from fleetlib.pool import metrics
        for lane in ("ux-ds2", "other-lane"):
            self.queue.log_event(self.db, NOW - 60, "T1", lane, "gh_sync", "T1 -> merged (#5)")
        with open(self.cfg["baseline_file"], "w") as f:
            json.dump({"2026-10-14": {"other": {"idle_with_work": 100, "tasks_merged": 1}}}, f)
        rows = {m[0]: m for m in self.board.pilot_measures(self.db, self.cfg, NOW, days=1)}
        # one pilot merge over 2 pilot lanes x 1 day; the non-pilot lane's merge is not counted
        self.assertEqual(rows["tasks merged per lane-day"][1], "0.5")
        per = [metrics.daily(self.db, d, self.cfg) for d in ["2026-10-14"]]
        self.assertEqual(metrics.pilot_means(per, {"ce-o7", "ux-ds2"})["merged"], 0.5)
        self.assertRegex(metrics.table(self.db, self.cfg, 1, "2026-10-14"), r"tasks_merged\s+0\.5")

    def test_readme_says_the_board_repo_must_be_private(self):
        self.assertIn("must be private", self.board.render(self.db, self.cfg, NOW))
