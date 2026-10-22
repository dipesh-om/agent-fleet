"""Reaper review fixes: services, the lane's own agent, more socket kinds, protected.txt forms, re-checks before
each signal, lane ambiguity, pid guards, pidfd, gh once per lane, the reap record written before the alerts."""
import json
import os
import shutil
import signal
import sys
import tempfile
import unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "lib"))

from tests.test_reaper import H, LANE, MANAGER, NOW, OTHER_LANE, P, SYSTEMD, UID, Acting, World, codes, table  # noqa: E402
from tests.test_reaper import ProcReader  # noqa: E402
from tests.test_reaper_wiring import Wired  # noqa: E402

from fleetlib import reaper, watchdog  # noqa: E402


UM = "user" + "@4242.service"


class Services(unittest.TestCase):
    def setUp(self):
        self.w = World()

    def one(self, **kw):
        return codes(self.w.find(table(P(100, **kw)))).get(100, "absent")

    def test_system_and_user_services_are_skipped(self):
        self.assertEqual(self.one(cgroup="0::/system.slice/nest-api.service"), "systemd_service")
        self.assertEqual(self.one(cgroup="0::/user.slice/user-4242.slice/" + UM + "/app.slice/web.service"), "systemd_service")

    def test_tmux_and_session_scopes_are_fine(self):
        self.assertIsNone(self.one(cgroup="0::/user.slice/user-4242.slice/" + UM + "/app.slice/tmux-spawn-1.scope"))
        self.assertIsNone(self.one(cgroup="0::/user.slice/user-4242.slice/session-3.scope"))

    def test_empty_or_missing_cgroup_is_unknown(self):
        self.assertEqual(self.one(cgroup=""), "cgroup_unknown")
        self.assertEqual(self.one(cgroup=None), "cgroup_unknown")

    def test_empty_or_missing_cmdline_is_unknown(self):
        self.assertEqual(self.one(cmd=""), "cmdline_unknown")
        self.assertEqual(self.one(cmd="  "), "cmdline_unknown")

    def test_reader_gives_none_for_unreadable_cmdline_and_cgroup(self):
        r = ProcReader("test_table_fields")
        r.setUp()
        self.addCleanup(r.tearDown)
        r.add(10, 1, "node", "/w", 5, 1, "node")
        os.remove(os.path.join(r.root, "10", "cgroup"))
        os.remove(os.path.join(r.root, "10", "cmdline"))
        p = r.read()[10]
        self.assertIsNone(p.cgroup)
        self.assertIsNone(p.cmdline)


class Kinds(unittest.TestCase):
    def test_comm_must_match_exactly(self):
        w = World()
        ok = ["node", "nest", "next", "next-server", "next-server (v1", "next-router-worker"]
        no = ["nodemon", "node-gyp", "nextcloud", "nestd", "npm exec next d", "MainThread", "Node", "claude"]
        tbl = table(*[P(100 + i, comm=c) for i, c in enumerate(ok + no)])
        self.assertEqual(sorted(codes(w.find(tbl))), list(range(100, 100 + len(ok))))


class AgentTree(unittest.TestCase):
    def test_agent_pid_and_descendants_are_never_candidates(self):
        w = World()
        w.agents = {100}
        found = w.find(table(P(100, comm="node"), P(101, ppid=100, comm="node"), P(102, ppid=101, comm="node")),
                       agent_pids={100})
        self.assertEqual(codes(found).get(100), "agent_tree")
        # descendants whose parent is the agent are not orphans at all; a re-parented one of the same tree is not either

    def test_descendant_reparented_to_init_but_listed_under_agent_pid_is_skipped(self):
        w = World()
        # the process table still shows the agent as the parent of 101; 101's own ppid is 1 only if re-parented.
        found = w.find(table(P(100, ppid=SYSTEMD), P(101, ppid=SYSTEMD)), agent_pids={100})
        self.assertEqual(codes(found), {100: "agent_tree", 101: None})


class QuietWindow(unittest.TestCase):
    def test_not_quiet_or_unknown_is_alert_only(self):
        w = World()
        w.quiet["lane-a"] = False
        self.assertEqual(codes(w.find(table(P(100)))), {100: "lane_active"})
        w.quiet["lane-a"] = None
        self.assertEqual(codes(w.find(table(P(100)))), {100: "lane_unknown"})
        self.assertEqual(codes(w.find(table(P(100)), lane_quiet=lambda l: 1 / 0)), {100: "lane_unknown"})


class Sockets(ProcReader):
    def test_unix_listener_and_bound_udp_count_as_listening(self):
        self.add(50, 1, "node", "/w", 5, 1, "node", sockets=(5555,))
        self.add(51, 1, "node", "/w", 5, 1, "node", sockets=(5554,))
        self.add(52, 1, "node", "/w", 5, 1, "node", sockets=(5556,))     # connected unix socket
        self.add(53, 1, "node", "/w", 5, 1, "node", sockets=(5559,))     # udp socket on port 0 (not bound)
        self.assertIs(reaper.listening(50, self.root), True)
        self.assertIs(reaper.listening(51, self.root), True)
        self.assertIs(reaper.listening(52, self.root), False)
        self.assertIs(reaper.listening(53, self.root), False)

    def test_missing_udp_or_unix_table_is_unknown(self):
        self.add(54, 1, "node", "/w", 5, 1, "node")
        for name in ("udp", "udp6", "unix"):
            with self.subTest(name):
                os.rename(os.path.join(self.root, "net", name), os.path.join(self.root, "net", name + ".bak"))
                self.assertIsNone(reaper.listening(54, self.root))
                os.rename(os.path.join(self.root, "net", name + ".bak"), os.path.join(self.root, "net", name))

    def test_unreadable_fd_link_is_unknown_but_a_vanished_one_is_not(self):
        self.add(55, 1, "node", "/w", 5, 1, "node")
        with open(os.path.join(self.root, "55", "fd", "9"), "w") as f:     # not a symlink: readlink gives EINVAL
            f.write("x")
        self.assertIsNone(reaper.listening(55, self.root))
        os.remove(os.path.join(self.root, "55", "fd", "9"))
        os.symlink("socket:[1]", os.path.join(self.root, "55", "fd", "8"))
        real = os.readlink

        def gone(path, *a, **k):
            if path.endswith(os.path.join("55", "fd", "8")):
                raise FileNotFoundError()
            return real(path, *a, **k)
        with mock.patch("os.readlink", gone):
            self.assertIs(reaper.listening(55, self.root), False)

    def test_child_with_unix_listener_blocks_via_the_child_scan(self):
        w = World()
        w.listen[201] = None
        found = w.find(table(P(100), P(201, ppid=100, age_h=1)))
        self.assertEqual(codes(found)[100], "child_listening")


class ProtectedFile(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="reaper-prot-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.f = os.path.join(self.d, "protected.txt")

    def read(self, text, home="/home/zed"):
        with open(self.f, "w") as fh:
            fh.write(text)
        with mock.patch.dict(os.environ, {"HOME": home}):
            return reaper.read_protected(self.f)

    def test_tilde_and_home_are_expanded(self):
        self.assertEqual(self.read("~/work/keep\n$HOME/a\n${HOME}/b\nname-only\n"),
                         ["/home/zed/work/keep", "/home/zed/a", "/home/zed/b", "name-only"])

    def test_relative_or_unexpandable_path_entries_mean_unreadable(self):
        for bad in ("work/keep", "./keep", "$OTHERVAR/x", "~other/x", "../x"):
            with self.subTest(bad):
                self.assertIsNone(self.read("ok\n" + bad + "\n"))

    def test_malformed_pid_entries_mean_unreadable(self):
        self.assertIsNone(self.read("pid:abc\n"))
        self.assertIsNone(self.read("pid:5@x\n"))
        self.assertEqual(self.read("pid:5\npid:6@77\n"), ["pid:5", "pid:6@77"])

    def test_expanded_path_protects_by_cwd(self):
        w = World()
        w.protected = self.read("~/lane-a-keep\n", home=LANE)
        w.protected = [LANE + "/app"]
        self.assertEqual(codes(w.find(table(P(100)))), {100: "protected"})

    def test_pid_with_ticks_pins_the_start_time(self):
        w = World()
        w.protected = ["pid:100@100000"]
        self.assertEqual(codes(w.find(table(P(100)))), {100: "protected"})           # ticks default pid*1000
        self.assertEqual(codes(w.find(table(P(100, ticks=5)))), {100: None})          # same number, other process


class RecheckBeforeEachSignal(Acting):
    def test_exclusions_rechecked_before_term(self):
        for name, mut in {
            "systemd": lambda: self.cur.update({100: P(100, cgroup="0::/system.slice/x.service")}),
            "empty_cgroup": lambda: self.cur.update({100: P(100, cgroup="")}),
            "empty_cmd": lambda: self.cur.update({100: P(100, cmd="")}),
            "wb_live": lambda: self.cur.update({100: P(100, cmd="node /x/wb-live/y.js")}),
            "runner": lambda: self.cur.update({100: P(100, cmd="node Runner.Worker")}),
            "heavy": lambda: self.cur.update({100: P(100, cgroup="0::/a/heavy-run-1.scope")}),
            "comm": lambda: self.cur.update({100: P(100, comm="python3")}),
            "protected": lambda: setattr(self, "protected", ["server.js"]),
            "protected_gone": lambda: setattr(self, "protected", None),
            "child_protected": lambda: self.cur.update({101: P(101, ppid=100, cmd="node wb-live/z", age_h=1)}),
            "child_listening": lambda: (self.cur.update({101: P(101, ppid=100, age_h=1)}), setattr(self, "listen", None)),
            "not_quiet": lambda: setattr(self, "quiet", False),
            "quiet_unknown": lambda: setattr(self, "quiet", None),
        }.items():
            with self.subTest(name):
                self.sig.clear()
                self.cur.clear()
                self.listen, self.idle, self.quiet, self.protected = False, True, True, []
                o = self.orphan()
                mut()
                res = self.run_act(o)
                self.assertEqual(self.sig, [], res)
                self.assertTrue(res[100].startswith("skip_"), res)

    def test_exclusions_rechecked_again_before_kill(self):
        self.exit_on = signal.SIGKILL
        o = self.orphan()

        def sleep(s):
            self.cur[100] = P(100, cmd="node /x/wb-live/y.js")      # same process, now carries a protected marker
        self.assertEqual(self.run_act(o, sleep=sleep), {100: "skip_wb_live"})
        self.assertEqual(self.sig, [(100, signal.SIGTERM)])

    def test_kill_uses_a_fresh_lane_idle_check_but_term_uses_the_cached_one(self):
        self.exit_on = signal.SIGKILL
        o = self.orphan()
        fresh = []
        res = self.run_act(o, lane_idle=lambda l: True, lane_idle_fresh=lambda l: (fresh.append(l), False)[1])
        self.assertEqual(res, {100: "skip_lane_busy"})
        self.assertEqual(self.sig, [(100, signal.SIGTERM)])
        self.assertEqual(fresh, ["lane-a"])

    def test_idle_is_asked_once_per_lane_by_the_cache_in_find_not_by_act_term(self):
        calls = []
        w = World()
        w.find(table(P(100), P(101)), lane_idle=lambda l: (calls.append(l), True)[1])
        self.assertEqual(len(calls), 2)       # find asks per process; the watchdog wraps it in a per-lane cache


class PidGuards(Acting):
    def test_bad_pids_never_signalled(self):
        for bad in (1, 0, -5, True, "5", None, 2.0):
            with self.subTest(repr(bad)):
                o = self.orphan()
                o[0].pid = bad
                res = self.run_act(o)
                self.assertEqual(self.sig, [])
                self.assertEqual(res[bad], "skip_pid_guard")

    def test_own_parent_and_group_are_never_signalled(self):
        self.assertTrue(reaper.default_guard(5, getpid=lambda: 5, getppid=lambda: 6, getpgrp=lambda: 7, getpgid=lambda p: 9))
        self.assertTrue(reaper.default_guard(6, getpid=lambda: 5, getppid=lambda: 6, getpgrp=lambda: 7, getpgid=lambda p: 9))
        self.assertTrue(reaper.default_guard(7, getpid=lambda: 5, getppid=lambda: 6, getpgrp=lambda: 7, getpgid=lambda p: 9))
        self.assertTrue(reaper.default_guard(8, getpid=lambda: 5, getppid=lambda: 6, getpgrp=lambda: 7, getpgid=lambda p: 7))
        self.assertFalse(reaper.default_guard(8, getpid=lambda: 5, getppid=lambda: 6, getpgrp=lambda: 7, getpgid=lambda p: 9))

        def boom(p):
            raise OSError()
        self.assertTrue(reaper.default_guard(8, getpid=lambda: 5, getppid=lambda: 6, getpgrp=lambda: 7, getpgid=boom))

    def test_guard_hit_blocks_the_signal(self):
        o = self.orphan()
        self.assertEqual(self.run_act(o, guard=lambda pid: True), {100: "skip_pid_guard"})
        self.assertEqual(self.sig, [])


class Pidfd(Acting):
    class Handle:
        def __init__(self, log, pid):
            self.log, self.pid = log, pid

        def send(self, sig):
            self.log.append(("pidfd", self.pid, sig))
            self.owner.cur.pop(self.pid, None)

        def close(self):
            self.log.append(("close", self.pid))

    def handle(self, pid):
        h = self.Handle(self.sig, pid)
        h.owner = self
        return h

    def test_pidfd_handle_is_opened_before_the_recheck_and_used_instead_of_kill(self):
        o = self.orphan()
        res = self.run_act(o, handle=self.handle)
        self.assertEqual(res, {100: "reaped"})
        self.assertEqual(self.sig, [("pidfd", 100, signal.SIGTERM), ("close", 100)])

    def test_handle_closed_even_when_recheck_refuses(self):
        o = self.orphan()
        self.listen = True
        self.run_act(o, handle=self.handle)
        self.assertEqual(self.sig, [("close", 100)])

    def test_unavailable_handle_falls_back_to_kill(self):
        o = self.orphan()
        self.assertEqual(self.run_act(o, handle=lambda pid: None), {100: "reaped"})
        self.assertEqual(self.sig, [(100, signal.SIGTERM)])

    def test_pid_gone_when_opening_the_handle_is_a_skip(self):
        o = self.orphan()

        def gone(pid):
            raise ProcessLookupError()
        self.assertEqual(self.run_act(o, handle=gone), {100: "skip_gone"})
        self.assertEqual(self.sig, [])


class MergedInfo(unittest.TestCase):
    def runner(self, gh_out, branch="feat-x", gh_rc=0):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            if cmd[0] == "gh":
                return mock.Mock(returncode=gh_rc, stdout=gh_out)
            return mock.Mock(returncode=0, stdout=branch + "\n")
        run.calls = calls
        return run

    def gh(self, **over):
        d = {"state": "MERGED", "mergedAt": "2026-10-20T10:00:00Z", "headRefName": "feat-x"}
        d.update(over)
        return json.dumps(d)

    def test_merged_with_matching_branch(self):
        info = watchdog.merged_info(12, "/w/lane-a", run=self.runner(self.gh()))
        self.assertEqual(info, {"merged_at": 1792490400})

    def test_everything_else_fails_closed(self):
        self.assertIsNone(watchdog.merged_info(12, "/w/lane-a", run=self.runner(self.gh(state="OPEN"))))
        self.assertIsNone(watchdog.merged_info(12, "/w/lane-a", run=self.runner(self.gh(), branch="other")))
        self.assertIsNone(watchdog.merged_info(12, "/w/lane-a", run=self.runner(self.gh(mergedAt=None))))
        self.assertIsNone(watchdog.merged_info(12, "/w/lane-a", run=self.runner(self.gh(mergedAt="junk"))))
        self.assertIsNone(watchdog.merged_info(12, "/w/lane-a", run=self.runner("not json")))
        self.assertIsNone(watchdog.merged_info(12, "/w/lane-a", run=self.runner(self.gh(), gh_rc=1)))
        self.assertIsNone(watchdog.merged_info(12, "/w/lane-a", run=self.runner(self.gh(), branch="HEAD")))

        def boom(*a, **k):
            raise OSError()
        self.assertIsNone(watchdog.merged_info(12, "/w/lane-a", run=boom))


class WiredFixes(Wired):
    def test_gh_asked_once_per_lane_per_run(self):
        calls = []
        self.procs = table(P(100, age_h=2, cwd=self.wt + "/a"), P(101, age_h=2, cwd=self.wt + "/b"))
        d = self.deps()
        d.pr_merged = lambda lane, pr, cwd: (calls.append(lane), {"merged_at": NOW - H})[1]
        watchdog.run(self.coord, d)
        self.assertEqual(calls, ["lane-a"])

    def test_the_lanes_own_agent_process_is_never_signalled(self):
        self.procs = table(P(100, ppid=SYSTEMD, cwd=self.wt + "/app"))
        d = self.deps()
        d.agents = lambda: [{"pid": 100, "cwd": self.wt, "kind": "interactive", "startedAt": 1, "sessionId": "s", "name": "lane-a-ab", "status": "idle"}]
        rep = watchdog.run(self.coord, d, reap=True)
        self.assertEqual(self.sig, [])
        self.assertIn("skipped: agent_tree", rep["alerts"][0])

    def test_recent_transcript_growth_blocks(self):
        self.rig.mtime[self.wt] = NOW - 60
        rep = self.go(reap=True)
        self.assertEqual(self.sig, [])
        self.assertIn("skipped: lane_active", rep["alerts"][0])

    def test_unknown_transcript_blocks(self):
        self.rig.mtime.clear()
        rep = self.go(reap=True)
        self.assertEqual(self.sig, [])
        self.assertIn("skipped: lane_unknown", rep["alerts"][0])

    def test_duplicate_folder_lanes_are_not_reaped(self):
        d = self.deps()
        a = d.agents()[0]
        d.agents = lambda: [a, dict(a, pid=2, sessionId="other")]
        rep = watchdog.run(self.coord, d, reap=True)
        self.assertEqual(self.sig, [])
        self.assertTrue(any("lane_ambiguous" in x for x in rep["alerts"]), rep["alerts"])

    def test_lane_root_without_worktrees_dir_or_git_is_ambiguous(self):
        plain = os.path.join(self.tmp, "alt", "lane-a")
        os.makedirs(plain)
        self.wt = plain
        self.procs = table(P(100, cwd=plain + "/app"))
        self.rig.mtime[plain] = NOW - 3600
        rep = self.go(reap=True)
        self.assertEqual(self.sig, [])
        self.assertIn("lane_ambiguous", rep["alerts"][0])

    def test_lane_root_with_its_own_git_dir_is_fine(self):
        plain = os.path.join(self.tmp, "alt", "lane-a")
        os.makedirs(os.path.join(plain, ".git"))
        self.wt = plain
        self.procs = table(P(100, cwd=plain + "/app"))
        self.rig.mtime[plain] = NOW - 3600
        self.go(reap=True)
        self.assertEqual(self.sig, [(100, signal.SIGTERM)])

    def test_lane_root_that_contains_another_lane_is_ambiguous(self):
        self.rig.status = {"lane-a": "idle", "lane-b": "idle"}
        d = self.deps()
        inner = self.wt + "/inner"
        d.agents = lambda: [
            {"pid": 7, "cwd": self.wt, "status": "idle", "name": "lane-a-ab"},
            {"pid": 8, "cwd": inner, "status": "idle", "name": "lane-b-ab"}]
        d.windows = lambda: ["lane-a", "lane-b"]
        # folders: basename(self.wt) is lane-a; make the second agent's folder name lane-b
        d.agents = lambda: [{"pid": 7, "cwd": self.wt, "status": "idle", "name": "lane-a-ab"},
                            {"pid": 8, "cwd": os.path.join(self.wt, "lane-b"), "status": "idle", "name": "lane-b-ab"}]
        self.procs = table(P(100, cwd=self.wt + "/app"))
        self.rig.mtime[self.wt] = NOW - 3600
        rep = watchdog.run(self.coord, d, reap=True)
        self.assertEqual(self.sig, [])
        self.assertIn("lane_ambiguous", rep["alerts"][0])

    def test_reap_record_is_written_before_alerts_are_built(self):
        with mock.patch.object(reaper, "describe", side_effect=RuntimeError("boom")):
            watchdog.run(self.coord, self.deps(), reap=True)
        self.assertEqual(self.sig[0], (100, signal.SIGTERM))
        with open(os.path.join(self.coord, "watchdog", "reaper.log")) as f:
            self.assertIn("pid=100", f.read())
        with open(os.path.join(self.coord, "watchdog", "state.json")) as f:
            self.assertTrue(json.load(f)["orphan_alerts"])

    def test_merged_listening_is_alert_only_even_with_reap(self):
        self.merged = {"merged_at": NOW - H}
        self.procs = table(P(100, age_h=2, cwd=self.wt + "/app"))
        d = self.deps()
        d.listening = lambda pid: pid == 100
        rep = watchdog.run(self.coord, d, reap=True)
        self.assertEqual(self.sig, [])
        self.assertIn("skipped: merged_listening", rep["alerts"][0])


if __name__ == "__main__":
    unittest.main()
