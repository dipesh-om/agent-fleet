"""fleet-watchdog orphan reaper: pure detection, the safety exclusions, the kill sequence, the /proc reader.

Nothing here signals a real process or reads the real ~/coord: a fake process table, fake deps, and a
synthetic /proc tree in a temp dir. The `kill` dep only records calls.
"""
import os
import shutil
import signal
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "lib"))

from fleetlib import reaper  # noqa: E402

H = 3600
NOW = 1_800_000_000.0
UID = 4242
LANE = "/w/lane-a"
OTHER_LANE = "/w/lane-b"
SYSTEMD, MANAGER = 1, 777


def P(pid, ppid=1, comm="node", cwd=LANE + "/app", age_h=7, rss_kib=2 * 1024 * 1024, uid=UID, cmd=None, cgroup="0::/user.slice/app.scope", ticks=None):
    return reaper.Proc(pid=pid, ppid=ppid, uid=uid, start=NOW - age_h * H, start_ticks=ticks or pid * 1000, rss_kib=rss_kib,
                       comm=comm, cwd=cwd, cmdline=cmd if cmd is not None else comm + " server.js", cgroup=cgroup)


def table(*procs):
    t = {p.pid: p for p in procs}
    t.setdefault(1, reaper.Proc(pid=1, ppid=0, uid=0, start=NOW - 99 * H, start_ticks=1, rss_kib=1, comm="systemd", cwd="/", cmdline="systemd", cgroup="0::/"))
    t.setdefault(MANAGER, reaper.Proc(pid=MANAGER, ppid=1, uid=UID, start=NOW - 90 * H, start_ticks=2, rss_kib=1, comm="systemd", cwd="/", cmdline="systemd --user", cgroup="0::/user.slice"))
    return t


class World:
    """Injected deps for find_orphans, with recorded calls."""

    def __init__(self):
        self.lanes = {"lane-a": LANE, "lane-b": OTHER_LANE}
        self.idle = {"lane-a": True, "lane-b": True}
        self.merged = {}                 # lane -> mergedAt (epoch)
        self.quiet = {"lane-a": True, "lane-b": True}
        self.agents = set()
        self.ambiguous = set()
        self.listen = {}
        self.protected = []
        self.calls = []

    def find(self, procs, **over):
        kw = dict(lanes=self.lanes, manager_pids={MANAGER}, uid=UID,
                  listening=lambda pid: self.listen.get(pid, False), lane_idle=lambda l: self.idle.get(l),
                  pr_merged=lambda l: {"merged_at": self.merged[l]} if l in self.merged else None,
                  protected=self.protected, lane_quiet=lambda l: self.quiet.get(l), agent_pids=self.agents,
                  ambiguous=self.ambiguous)
        kw.update(over)
        return reaper.find_orphans(procs, NOW, **kw)


def codes(found):
    return {o.pid: o.skip for o in found}


class Detection(unittest.TestCase):
    def setUp(self):
        self.w = World()

    def test_orphan_of_init_and_of_user_manager_is_found(self):
        found = self.w.find(table(P(100, ppid=SYSTEMD), P(101, ppid=MANAGER, comm="nest")))
        self.assertEqual(codes(found), {100: None, 101: None})
        o = {x.pid: x for x in found}[100]
        self.assertEqual((o.lane, o.worktree, o.kind, int(o.age_s // H), o.rss_mib), ("lane-a", "lane-a", "node", 7, 2048))

    def test_next_and_nest_and_node_only(self):
        found = self.w.find(table(P(100, comm="next-server"), P(101, comm="nest"), P(102, comm="python3"), P(103, comm="bash")))
        self.assertEqual(sorted(codes(found)), [100, 101])
        self.assertEqual({o.pid: o.kind for o in found}, {100: "next", 101: "nest"})

    def test_normal_child_is_not_an_orphan(self):
        parent = P(50, ppid=SYSTEMD, comm="bash", cwd=LANE, age_h=8)
        self.assertEqual(self.w.find(table(parent, P(100, ppid=50))), [])

    def test_listening_socket_is_not_an_orphan(self):
        self.w.listen[100] = True
        self.assertEqual(self.w.find(table(P(100))), [])

    def test_unknown_listening_state_is_skipped_not_killed(self):
        self.w.listen[100] = None
        self.assertEqual(codes(self.w.find(table(P(100)))), {100: "listening_unknown"})

    def test_younger_than_six_hours_is_not_an_orphan(self):
        self.assertEqual(self.w.find(table(P(100, age_h=5.9))), [])
        self.assertEqual(codes(self.w.find(table(P(101, age_h=6.01)))), {101: None})

    def test_cwd_outside_every_lane_worktree_is_not_an_orphan(self):
        self.assertEqual(self.w.find(table(P(100, cwd="/srv/other"), P(101, cwd="/w/lane-ab/x"), P(102, cwd=None))), [])

    def test_cwd_equal_to_the_worktree_counts_and_picks_that_lane(self):
        found = self.w.find(table(P(100, cwd=OTHER_LANE)))
        self.assertEqual([o.lane for o in found], ["lane-b"])

    def test_other_users_process_is_ignored(self):
        self.assertEqual(self.w.find(table(P(100, uid=UID + 1))), [])

    def test_child_that_listens_blocks(self):
        self.w.listen[201] = True
        found = self.w.find(table(P(100), P(201, ppid=100, comm="node"), P(202, ppid=201, comm="sh", age_h=1)))
        self.assertEqual(codes(found)[100], "child_listening")
        self.w.listen = {202: True}
        self.assertEqual(codes(self.w.find(table(P(100), P(201, ppid=100, age_h=1), P(202, ppid=201, comm="sh", age_h=1))))[100], "child_listening")


class LaneState(unittest.TestCase):
    def setUp(self):
        self.w = World()

    def test_idle_lane_is_reapable(self):
        self.assertEqual(codes(self.w.find(table(P(100)))), {100: None})

    def test_busy_lane_is_alert_only(self):
        self.w.idle["lane-a"] = False
        self.assertEqual(codes(self.w.find(table(P(100)))), {100: "lane_busy"})

    def test_unknown_lane_state_is_alert_only(self):
        self.w.idle["lane-a"] = None
        self.assertEqual(codes(self.w.find(table(P(100)))), {100: "lane_unknown"})
        self.assertEqual(codes(self.w.find(table(P(100)), lane_idle=lambda l: 1 / 0)), {100: "lane_unknown"})


class Exclusions(unittest.TestCase):
    def setUp(self):
        self.w = World()

    def one(self, proc, extra=(), **over):
        return codes(self.w.find(table(proc, *extra), **over)).get(proc.pid, "absent")

    def test_wb_live_by_cwd_cmd_or_ancestor(self):
        self.assertEqual(self.one(P(100, cwd="/home/u/work/wb-live/app")), "absent")   # cwd is outside lanes anyway
        self.w.lanes["lane-live"] = "/home/u/work/wb-live"
        self.w.idle["lane-live"] = True
        self.assertEqual(self.one(P(100, cwd="/home/u/work/wb-live/app")), "wb_live")
        self.assertEqual(self.one(P(101, cmd="node /home/u/work/wb-live/dist/main.js")), "wb_live")
        anc = P(50, ppid=SYSTEMD, comm="bash", cmd="bash /home/u/work/wb-live/run.sh", cwd="/")
        self.assertEqual(self.one(P(102, ppid=50), [anc]), "absent")   # not an orphan: parent is not systemd

    def test_wb_live_in_a_listed_protected_ancestor_chain_via_user_manager(self):
        mgr_child = P(60, ppid=MANAGER, comm="bash", cmd="bash wb-live/x", cwd="/")
        # an orphan whose parent is the manager but whose own cmd mentions the snapshot builder
        self.assertEqual(self.one(P(103, ppid=MANAGER, cmd="node snapshot-builder.js"), [mgr_child]), "snapshot_builder")

    def test_runner_worker_and_actions_runner_dirs(self):
        self.assertEqual(self.one(P(100, cmd="node Runner.Worker spawnclient 1 2")), "runner")
        self.assertEqual(self.one(P(101, cmd="node /home/u/actions-runner/_work/x/run.js")), "runner")
        self.assertEqual(self.one(P(102, cwd=LANE + "/actions-runner/_work")), "runner")
        self.assertEqual(self.one(P(103, comm="Runner.Worker")), "absent")   # not node/nest/next

    def test_heavy_run_by_cmd_or_cgroup(self):
        self.assertEqual(self.one(P(100, cmd="node lib/heavy/queue.mjs")), "heavy_run")
        self.assertEqual(self.one(P(101, cmd="node heavy-run child")), "heavy_run")
        self.assertEqual(self.one(P(102, cgroup="0::/user.slice/user-4242.slice/app.slice/heavy-run-123.scope")), "heavy_run")

    def test_protected_entries_by_path_name_and_pid(self):
        self.w.protected = [LANE + "/app/keep", "special-name", "pid:105"]
        self.assertEqual(self.one(P(100, cwd=LANE + "/app/keep/sub")), "protected")
        self.assertEqual(self.one(P(101, cmd="node special-name.js")), "protected")
        self.assertEqual(self.one(P(105)), "protected")
        self.assertEqual(self.one(P(106)), None)

    def test_unreadable_protected_list_reaps_nothing(self):
        self.assertEqual(self.one(P(100), protected=None), "protected_unreadable")

    def test_read_protected(self):
        d = tempfile.mkdtemp(prefix="reaper-test-")
        self.addCleanup(shutil.rmtree, d, True)
        f = os.path.join(d, "protected.txt")
        with open(f, "w") as fh:
            fh.write("# comment\n\nalpha\n  /some/dir  \n")
        self.assertEqual(reaper.read_protected(f), ["alpha", "/some/dir"])
        self.assertIsNone(reaper.read_protected(os.path.join(d, "missing.txt")))
        self.assertIsNone(reaper.read_protected(None))
        self.assertIsNone(reaper.read_protected(d))


class MergedPr(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.w.merged = {"lane-a": NOW - H}

    def test_merged_lane_nonlistening_younger_orphan_is_reapable(self):
        found = self.w.find(table(P(100, age_h=2)))
        self.assertEqual([(o.pid, o.skip, o.merged) for o in found], [(100, None, True)])

    def test_merged_lane_listening_server_is_alert_only(self):
        self.w.listen[100] = True
        found = self.w.find(table(P(100, age_h=2)))
        self.assertEqual([(o.pid, o.skip, o.merged) for o in found], [(100, "merged_listening", True)])

    def test_process_started_after_the_merge_gets_the_normal_rules(self):
        self.w.merged = {"lane-a": NOW - 3 * H}
        self.assertEqual(self.w.find(table(P(100, age_h=2))), [])      # younger than 6 h, started after mergedAt
        self.w.listen[101] = True
        self.assertEqual(self.w.find(table(P(101, age_h=2))), [])      # listening and started after the merge

    def test_merged_rule_still_needs_age_idle_orphan_and_no_exclusion(self):
        self.assertEqual(self.w.find(table(P(100, age_h=0.5))), [])
        self.assertEqual(self.w.find(table(P(101, ppid=50), P(50, ppid=SYSTEMD, comm="bash", cwd="/"))), [])
        self.w.idle["lane-a"] = False
        self.assertEqual(codes(self.w.find(table(P(102, age_h=2)))), {102: "lane_busy"})
        self.w.idle["lane-a"] = True
        self.assertEqual(codes(self.w.find(table(P(103, age_h=2, cmd="node Runner.Worker")))), {103: "runner"})

    def test_unmerged_unknown_or_bad_pr_info_gets_no_relaxation(self):
        self.assertEqual(self.w.find(table(P(100, cwd=OTHER_LANE, age_h=2))), [])
        self.assertEqual(self.w.find(table(P(101, age_h=2)), pr_merged=lambda l: 1 / 0), [])
        self.assertEqual(self.w.find(table(P(102, age_h=2)), pr_merged=lambda l: True), [])
        self.assertEqual(self.w.find(table(P(103, age_h=2)), pr_merged=lambda l: {"merged_at": "x"}), [])


class Acting(unittest.TestCase):
    """reaper.act: the kill sequence with a world that can change between steps."""

    def setUp(self):
        self.sig = []
        self.sleeps = []
        self.alive = True
        self.cur = {}
        self.listen = False
        self.idle = True
        self.exit_on = signal.SIGTERM        # which signal ends the process (None: never)
        self.quiet = True
        self.protected = []

    def kill(self, pid, sig):
        self.sig.append((pid, sig))
        if sig == self.exit_on:
            self.cur.pop(pid, None)

    def run_act(self, orphans, enabled=True, **over):
        kw = dict(enabled=enabled, read_proc=lambda pid: self.cur.get(pid), listening=lambda pid: self.listen,
                  lane_idle=lambda l: self.idle, kill=self.kill, sleep=self.sleeps.append, manager_pids={MANAGER}, uid=UID,
                  table=lambda: table(*self.cur.values()), protected=lambda: self.protected, agent_pids=set(),
                  lane_quiet=lambda l: self.quiet, guard=lambda pid: False)
        kw.update(over)
        return reaper.act(orphans, **kw)

    def orphan(self, **over):
        p = P(100, **over)
        self.cur[100] = p
        w = World()
        return w.find(table(p))

    def test_term_then_nothing_when_it_exits(self):
        o = self.orphan()
        self.assertEqual(self.run_act(o), {100: "reaped"})
        self.assertEqual(self.sig, [(100, signal.SIGTERM)])
        self.assertEqual(self.sleeps, [reaper.TERM_WAIT])

    def test_kill_after_ten_seconds_only_if_still_alive(self):
        self.exit_on = signal.SIGKILL
        o = self.orphan()
        self.assertEqual(self.run_act(o), {100: "killed"})
        self.assertEqual(self.sig, [(100, signal.SIGTERM), (100, signal.SIGKILL)])
        self.assertEqual(self.sleeps, [10])

    def test_never_kill_when_pid_recycled_during_the_wait(self):
        o = self.orphan()
        self.exit_on = None
        real_sleep = self.sleeps.append

        def sleep(s):
            real_sleep(s)
            self.cur[100] = P(100, ticks=999_999)    # the old process died, the number was reused
        self.assertEqual(self.run_act(o, sleep=sleep), {100: "reaped"})
        self.assertEqual(self.sig, [(100, signal.SIGTERM)])

    def test_kill_is_skipped_if_it_changed_its_ways_during_the_wait(self):
        o = self.orphan()
        self.exit_on = None

        def sleep(s):
            self.listen = True      # it now listens: not what we vetted
        self.assertEqual(self.run_act(o, sleep=sleep), {100: "skip_changed"})
        self.assertEqual(self.sig, [(100, signal.SIGTERM)])

    def test_recheck_blocks_signal_for_each_change(self):
        for name, mutate in {
            "recycled_start": lambda: self.cur.update({100: P(100, ticks=5)}),
            "new_parent": lambda: self.cur.update({100: P(100, ppid=88)}),
            "new_cwd": lambda: self.cur.update({100: P(100, cwd="/elsewhere")}),
            "now_listening": lambda: setattr(self, "listen", True),
            "listen_unknown": lambda: setattr(self, "listen", None),
            "lane_busy": lambda: setattr(self, "idle", False),
            "lane_unknown": lambda: setattr(self, "idle", None),
        }.items():
            with self.subTest(name):
                self.sig.clear()
                self.cur.clear()
                self.listen, self.idle = False, True
                o = self.orphan()
                mutate()
                res = self.run_act(o)
                self.assertEqual(self.sig, [])
                self.assertTrue(res[100].startswith("skip_"), res)

    def test_already_gone(self):
        o = self.orphan()
        self.cur.clear()
        self.assertEqual(self.run_act(o), {100: "skip_gone"})
        self.assertEqual(self.sig, [])

    def test_read_error_fails_closed(self):
        o = self.orphan()

        def boom(pid):
            raise OSError("x")
        self.assertEqual(self.run_act(o, read_proc=boom), {100: "skip_changed"})
        self.assertEqual(self.sig, [])

    def test_signal_error_is_recorded_and_no_kill_follows(self):
        o = self.orphan()

        def bad(pid, sig):
            self.sig.append((pid, sig))
            raise PermissionError()
        self.assertEqual(self.run_act(o, kill=bad), {100: "skip_signal_failed"})
        self.assertEqual(self.sig, [(100, signal.SIGTERM)])

    def test_not_enabled_sends_nothing(self):
        o = self.orphan()
        self.assertEqual(self.run_act(o, enabled=False), {100: "would_reap"})
        self.assertEqual(self.sig, [])
        self.assertEqual(self.sleeps, [])

    def test_skipped_orphans_are_never_signalled(self):
        w = World()
        w.idle["lane-a"] = False
        p = P(100)
        self.cur[100] = p
        res = self.run_act(w.find(table(p)))
        self.assertEqual(res, {100: "skip_lane_busy"})
        self.assertEqual(self.sig, [])

    def test_user_manager_pid_and_parent_checked_in_recheck(self):
        o = self.orphan(ppid=MANAGER)
        self.cur[100] = P(100, ppid=MANAGER)
        self.assertEqual(self.run_act(o), {100: "reaped"})

    def test_only_explicit_pids_are_signalled(self):
        w = World()
        a, b = P(100), P(101)
        self.cur.update({100: a, 101: b})
        res = self.run_act(w.find(table(a, b)))
        self.assertEqual(sorted(p for p, _s in self.sig), [100, 101])
        self.assertTrue(all(isinstance(p, int) and p > 1 for p, _s in self.sig))
        self.assertEqual(res, {100: "reaped", 101: "reaped"})


class ProcReader(unittest.TestCase):
    """The real /proc parser against a synthetic tree."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="reaper-proc-")
        self.addCleanup(shutil.rmtree, self.root, True)
        os.makedirs(os.path.join(self.root, "net"))
        self.write("stat", "cpu  1 2 3\nbtime 1799000000\nprocs_running 1\n")
        self.write("net/tcp", "  sl  local_address rem_address   st tx_queue rx_queue\n"
                              "   0: 0100007F:1F90 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000 0 5551 1\n"
                              "   1: 0100007F:C350 0100007F:1F90 01 00000000:00000000 00:00000000 00000000  1000 0 5552 1\n")
        self.write("net/tcp6", "  sl  local_address rem_address   st tx_queue rx_queue\n"
                               "   0: 00000000000000000000000001000000:1F91 00000000000000000000000000000000:0000 0A 0:0 0:0 0 1000 0 5553 1\n")
        self.write("net/udp", "  sl  local_address rem_address   st tx_queue rx_queue\n"
                              "   0: 0100007F:0035 00000000:0000 07 00000000:00000000 00:00000000 00000000  1000 0 5554 2\n"
                              "   1: 00000000:0000 00000000:0000 07 00000000:00000000 00:00000000 00000000  1000 0 5559 2\n")
        self.write("net/udp6", "  sl  local_address rem_address   st tx_queue rx_queue\n")
        self.write("net/unix", "Num       RefCount Protocol Flags    Type St Inode Path\n"
                               "0000000000000000: 00000002 00000000 00010000 0001 01 5555 /run/x.sock\n"
                               "0000000000000000: 00000003 00000000 00000000 0001 03 5556\n")

    def write(self, rel, text):
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)

    def add(self, pid, ppid, comm, cwd, ticks, rss_pages, cmd, sockets=(), cgroup="0::/x"):
        d = os.path.join(self.root, str(pid))
        os.makedirs(os.path.join(d, "fd"))
        # field 2 (comm) may hold spaces and parentheses
        rest = ["S", str(ppid)] + ["0"] * 17 + [str(ticks)] + ["0", str(rss_pages)]
        self.write(f"{pid}/stat", f"{pid} ({comm}) " + " ".join(rest) + " 0 0 0\n")
        self.write(f"{pid}/cmdline", cmd.replace(" ", "\0") + "\0")
        self.write(f"{pid}/cgroup", cgroup + "\n")
        if cwd:
            os.symlink(cwd, os.path.join(d, "cwd"))
        for i, ino in enumerate(sockets):
            os.symlink(f"socket:[{ino}]", os.path.join(d, "fd", str(3 + i)))

    def read(self):
        return reaper.read_table(self.root, clk_tck=100, page_size=4096)

    def test_table_fields(self):
        self.add(10, 1, "node", "/w/lane-a/app", 36_000_000, 1000, "node server.js --token=abc")
        t = self.read()
        p = t[10]
        self.assertEqual((p.pid, p.ppid, p.comm, p.cwd, p.start_ticks, p.rss_kib), (10, 1, "node", "/w/lane-a/app", 36_000_000, 4000))
        self.assertEqual(p.start, 1799000000 + 360_000)
        self.assertEqual(p.uid, os.stat(os.path.join(self.root, "10")).st_uid)
        self.assertIn("server.js", p.cmdline)
        self.assertEqual(p.cgroup, "0::/x")

    def test_comm_with_spaces_and_parens(self):
        self.add(11, 1, "next-server (v14)", "/w/x", 5, 1, "next-server")
        self.assertEqual((self.read()[11].comm, self.read()[11].ppid), ("next-server (v14)", 1))

    def test_unreadable_or_vanished_entries_are_skipped_and_cwd_none(self):
        self.add(12, 1, "node", None, 5, 1, "node")
        os.makedirs(os.path.join(self.root, "13"))      # no stat file: vanished mid-scan
        os.makedirs(os.path.join(self.root, "self"))
        t = self.read()
        self.assertIsNone(t[12].cwd)
        self.assertNotIn(13, t)

    def test_unreadable_btime_means_no_table(self):
        os.remove(os.path.join(self.root, "stat"))
        with self.assertRaises(OSError):
            self.read()

    def test_listening_sockets_from_net_tables_and_fd_inodes(self):
        self.add(20, 1, "node", "/w", 5, 1, "node", sockets=(5551,))
        self.add(21, 1, "node", "/w", 5, 1, "node", sockets=(5552,))      # established, not listening
        self.add(22, 1, "node", "/w", 5, 1, "node", sockets=(5553,))      # tcp6 listener
        self.add(23, 1, "node", "/w", 5, 1, "node", sockets=())
        self.assertEqual(reaper.listening_inodes(self.root), {5551, 5553, 5554, 5555})
        self.assertIs(reaper.listening(20, self.root), True)
        self.assertIs(reaper.listening(21, self.root), False)
        self.assertIs(reaper.listening(22, self.root), True)
        self.assertIs(reaper.listening(23, self.root), False)

    def test_listening_unknown_when_fd_dir_unreadable_or_net_missing(self):
        self.assertIsNone(reaper.listening(999, self.root))               # no such pid
        self.add(24, 1, "node", "/w", 5, 1, "node")
        os.remove(os.path.join(self.root, "net", "tcp6"))
        self.assertIsNone(reaper.listening(24, self.root))

    def test_read_proc_single(self):
        self.add(30, 1, "node", "/w/lane-a", 7, 1, "node")
        self.assertEqual(reaper.read_proc(30, self.root, clk_tck=100, page_size=4096).start_ticks, 7)
        self.assertIsNone(reaper.read_proc(31, self.root, clk_tck=100, page_size=4096))

    def test_end_to_end_detect_on_the_synthetic_tree(self):
        self.add(40, 1, "node", "/w/lane-a/app", 100, 10, "node a.js")
        t = self.read()
        now = 1799000000 + 1 + 7 * H
        found = reaper.find_orphans(t, now, lanes={"lane-a": "/w/lane-a"}, manager_pids=set(), uid=os.getuid(),
                                    listening=lambda pid: reaper.listening(pid, self.root) if pid == 40 else None,
                                    lane_idle=lambda l: True, pr_merged=lambda l: None, protected=[], lane_quiet=lambda l: True)
        self.assertEqual([(o.pid, o.skip) for o in found], [(40, None)])

    def test_real_table_of_this_process_parses(self):
        t = reaper.read_table()
        me = t[os.getpid()]
        self.assertEqual(me.uid, os.getuid())
        self.assertTrue(me.start < __import__("time").time() + 5)


if __name__ == "__main__":
    unittest.main()
