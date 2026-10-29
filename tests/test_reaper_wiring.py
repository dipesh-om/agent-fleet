"""fleet-watchdog + reaper: alert lines, default dry-run-alert, --reap, health and log hold no command lines."""
import json
import os
import signal
import sys
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "lib"))

from tests.test_reaper import H, LANE, MANAGER, NOW, P, UID, table  # noqa: E402
from tests.test_watchdog import Base, agent  # noqa: E402
from tests.test_watchdog_safety import tree_text  # noqa: E402

from fleetlib import reaper, watchdog  # noqa: E402

SECRET = "ZZ-SECRET-TOKEN-QQ"


class Wired(Base):
    def setUp(self):
        super().setUp()
        self.rig.now = NOW
        self.rig.status = {"lane-a": "idle"}
        self.sig = []
        self.cur = {}
        self.protected = os.path.join(self.tmp, "protected.txt")
        with open(self.protected, "w") as f:
            f.write("snapshot-builder\n")
        self.merged = None
        self.wt = os.path.join(self.tmp, "worktrees", "lane-a")
        self.rig.mtime[self.wt] = NOW - 3600
        self.procs = table(P(100, cmd=f"node server.js --token={SECRET}", cwd=self.wt + "/app"))

    def deps(self):
        d = self.rig.deps()
        d.agents = lambda: [agent(l, st, self.wt) for l, st in self.rig.status.items()]
        d.guard = lambda pid: False
        d.handle = None
        self.cur.update({p: v for p, v in self.procs.items()})
        d.procs = lambda: dict(self.procs)
        d.read_proc = lambda pid: self.cur.get(pid)
        d.listening = lambda pid: False
        d.kill = lambda pid, sig: (self.sig.append((pid, sig)), self.cur.pop(pid, None))
        d.pr_merged = lambda lane, pr, cwd: self.merged
        d.manager_pids = lambda: {MANAGER}
        d.uid = UID
        d.protected_path = self.protected
        return d

    def go(self, dry=False, reap=False):
        return watchdog.run(self.coord, self.deps(), dry_run=dry, reap=reap)


class Default(Wired):
    def test_default_alerts_would_reap_and_sends_no_signal(self):
        rep = self.go()
        self.assertEqual(self.sig, [])
        self.assertEqual(rep["alerts"], ["lane lane-a: orphan node pid 100 age 7h rss 2048 MiB (would reap)"])
        self.assertTrue(any("orphan node pid 100" in t for t in tree_text(os.path.join(self.coord, "inbox")).values()))

    def test_dry_run_prints_only_and_writes_nothing(self):
        rep = self.go(dry=True, reap=True)
        self.assertEqual(self.sig, [])
        self.assertEqual(os.listdir(self.coord), [])
        self.assertTrue(any("orphan node pid 100" in w for w in rep["would"]))

    def test_reap_flag_terminates_and_reports(self):
        rep = self.go(reap=True)
        self.assertEqual(self.sig, [(100, signal.SIGTERM)])
        self.assertEqual(rep["alerts"], ["lane lane-a: orphan node pid 100 age 7h rss 2048 MiB (reaped)"])
        h = self.rig.read("watchdog", "health.json")
        self.assertEqual(h["reaper"], {"orphans_found": 1, "reaped": 1, "skipped": {}, "enabled": True})

    def test_busy_lane_alerts_only_even_with_reap(self):
        self.rig.status = {"lane-a": "busy"}
        rep = self.go(reap=True)
        self.assertEqual(self.sig, [])
        self.assertEqual(rep["alerts"], ["lane lane-a: orphan node pid 100 age 7h rss 2048 MiB (skipped: lane_busy)"])
        self.assertEqual(self.rig.read("watchdog", "health.json")["reaper"]["skipped"], {"lane_busy": 1})

    def test_unreadable_protected_file_reaps_nothing(self):
        os.remove(self.protected)
        rep = self.go(reap=True)
        self.assertEqual(self.sig, [])
        self.assertIn("skipped: protected_unreadable", rep["alerts"][0])

    def test_merged_pr_lane_uses_footer_pr(self):
        self.merged = {"merged_at": NOW - H}
        self.procs = table(P(100, age_h=2, cwd=self.wt + "/app"))
        rep = self.go()
        self.assertEqual(len(rep["alerts"]), 1)

    def test_no_deps_means_no_reaper(self):
        rep = watchdog.run(self.coord, self.rig.deps(), reap=True)
        self.assertEqual(rep["alerts"], [])
        self.assertEqual(self.rig.read("watchdog", "health.json").get("reaper", {}).get("orphans_found", 0), 0)

    def test_process_table_failure_is_no_reaper_and_no_crash(self):
        d = self.deps()
        d.procs = lambda: 1 / 0
        rep = watchdog.run(self.coord, d, reap=True)
        self.assertEqual(self.sig, [])
        self.assertEqual(rep["alerts"], [])

    def test_same_orphan_alerts_once_across_runs(self):
        self.go()
        rep = self.go()
        self.assertEqual(rep["alerts"], [])


class NoCommandLines(Wired):
    def test_log_health_state_inbox_hold_no_command_line(self):
        self.go(reap=True)
        files = tree_text(self.coord)
        log = [t for p, t in files.items() if p.endswith("reaper.log")]
        self.assertEqual(len(log), 1)
        self.assertRegex(log[0].strip(), r"^\S+ pid=100 age_h=7 rss_mib=2048 worktree=lane-a action=reaped$")
        for path, text in files.items():
            self.assertNotIn(SECRET, text, path)
            self.assertNotIn("server.js", text, path)
            self.assertNotIn(self.wt, text, path)

    def test_dry_run_writes_no_log(self):
        self.go(dry=True)
        self.assertFalse(os.path.exists(os.path.join(self.coord, "watchdog", "reaper.log")))


class Cli(unittest.TestCase):
    def test_reap_is_off_unless_the_flag_is_given(self):
        seen = []
        orig = watchdog.run
        watchdog.run = lambda coord, deps, dry_run=False, reap=False: (seen.append((dry_run, reap)), orig(coord, deps, dry_run=True))[1]
        self.addCleanup(setattr, watchdog, "run", orig)
        from tests.test_watchdog import Rig
        import tempfile
        d = tempfile.mkdtemp(prefix="wd-cli-")
        self.addCleanup(__import__("shutil").rmtree, d, True)
        os.environ["COORD_DIR"] = d
        self.addCleanup(os.environ.pop, "COORD_DIR", None)
        deps = Rig(d).deps()
        for argv in ([], ["--dry-run"], ["--reap"], ["--dry-run", "--reap"]):
            watchdog.main(argv, deps=deps)
        self.assertEqual(seen, [(False, False), (True, False), (False, True), (True, False)])   # a dry run never reaps
        self.assertEqual(watchdog.main(["--bogus"], deps=deps), 2)


if __name__ == "__main__":
    unittest.main()
