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
        for i in range(105):  # 105 idle-with-ready minutes over 2 lanes x 7 days = 7.5 per lane-day (92% down)
            self.queue.log_event(self.db, NOW - 60 * i, "", "ux-ds2", "lane_idle", "ready")
        self.queue.log_event(self.db, NOW - 10, "T1", "ce-o7", "deliver", "card lost")
        rows = {m[0]: m for m in self.board.pilot_measures(self.db, self.cfg, NOW)}
        self.assertEqual(rows["idle-with-ready minutes per lane-day"][4], "PASS")
        self.assertEqual(rows["deliveries without a result"][3:], ("0", "MISS"))
        self.assertEqual(rows["dispatch interventions (7 days)"][4], "PASS")
        for i in range(105, 600):  # now only ~50% down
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
        for bad in ("dipesh-om/fleet-board", "https://github.com/dipesh-om/fleet-board.git", "git@github.com:dipesh-om/fleet-board.git",
                    "/srv/fleet-board", "/srv/fleet-board.git/", "other/agent-fleet-board", "dipesh-om/agent-fleet", "", None,
                    "https://github.com/dipesh-om/fleet-board-agent-fleet-board2"):
            cfg = dict(self.cfg, board_repo=bad)
            with mock.patch("fleetlib.pool.board.subprocess.run") as run:
                res = self.board.publish(cfg, NOW)
            self.assertTrue(res.startswith("push failed"), (bad, res))
            run.assert_not_called()
        self.assertEqual(self.board.check_repo("dipesh-om/agent-fleet-board"), "https://github.com/dipesh-om/agent-fleet-board.git")
        self.assertEqual(self.board.check_repo("git@github.com:x/agent-fleet-board.git"), "git@github.com:x/agent-fleet-board.git")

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
            self.board.maybe_publish(self.cfg, 5, NOW, shadow=True)
            self.assertIs(pub.call_args[0][2] if len(pub.call_args[0]) > 2 else pub.call_args[1]["shadow"], True)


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
        with mock.patch("fleetlib.pool.tick.ghsync.sync", return_value=[]), \
                mock.patch("fleetlib.pool.tick.lanes.states", return_value={}), \
                mock.patch.object(self.board, "publish", return_value="pushed") as pub, \
                mock.patch("sys.stdout", io.StringIO()):
            for i in range(n):
                tick.run(NOW + 60 * i, mode)
        return pub

    def test_tick_calls_the_board_every_fifth_tick_and_samples_series(self):
        self.add("T1")
        pub = self.run_ticks("live")
        self.assertEqual(pub.call_count, 2)
        self.assertFalse(pub.call_args[0][2:] and pub.call_args[0][2])  # not shadow
        self.assertEqual(len(self.board.read_series()), 10)

    def test_shadow_ticks_publish_with_the_shadow_flag(self):
        pub = self.run_ticks("shadow")
        self.assertEqual(pub.call_count, 2)
        self.assertIs(pub.call_args[0][2], True)

    def test_dry_tick_does_not_touch_the_board(self):
        pub = self.run_ticks("dry", 5)
        pub.assert_not_called()
        self.assertEqual(self.board.read_series(), [])
