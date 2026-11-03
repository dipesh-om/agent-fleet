"""fleet adopt: register an existing session in another tmux session, touching nothing."""
import json
import os
import signal
import time
import uuid

from tests.helpers import FleetTestCase
from tests.test_supervisor import wait_for

YAML = """\
repo: {repo}
base: base
tracks:
  a: {{ branch: base-a, brief: briefs/a.md }}
"""
ASK = "Two options exist. Which one should I take, A or B?"
SID = str(uuid.uuid4())


def read(p):
    try:
        with open(p) as f:
            return f.read()
    except OSError:
        return ""


class AdoptBase(FleetTestCase):
    def setUp(self):
        super().setUp()
        self.digests_off()
        from fleetlib import paths, supervisor, tmux
        self.paths, self.sup, self.tmux = paths, supervisor, tmux
        self.repo = os.path.join(self.fleet.home, "src")
        self.cwd = os.path.join(self.repo, "wt")
        os.makedirs(self.cwd)
        pdir = os.path.join(self.fleet.home, "fleet", "myapp")
        os.makedirs(os.path.join(pdir, "briefs"))
        with open(os.path.join(pdir, "fleet.yaml"), "w") as f:
            f.write(YAML.format(repo=self.repo))
        self.fleet.set_stub("gh", "[]")
        self.inp = os.path.join(self.fleet.home, ".stub", "claude.input")

    def legacy(self, window="myapp-a", session="legacy"):
        """A live stub session in a tmux session that is not the fleet's own."""
        cmd = f"cd '{self.cwd}' && STUB_RAW=1 STUB_TRANSCRIPT=1 claude --session-id {SID}; exec bash -l"
        args = ["new-session", "-d", "-s", session, "-n", window, "bash", "-lc", cmd]
        self.assertEqual(self.fleet.tmux(*args).returncode, 0)
        self.assertTrue(wait_for(lambda: "❯" in self.pane(session, window)))
        return f"{session}:{window}"

    def live(self, *extra, proj="myapp", track="a"):
        return self.fleet.run(["fleet", "adopt", "--live", proj, track, *extra])

    def plain_window(self, name, session="legacy", panes=1):
        if self.fleet.tmux("has-session", "-t", "=" + session).returncode != 0:
            self.fleet.tmux("new-session", "-d", "-s", session, "-n", "base", "sleep", "600")
        self.assertEqual(self.fleet.tmux("new-window", "-d", "-t", "=" + session + ":", "-n", name,
                                         "sleep", "600").returncode, 0)
        for _ in range(panes - 1):
            self.fleet.tmux("split-window", "-d", "-t", f"={session}:={name}", "sleep", "600")

    def kill_claude(self):
        """End the stub so the window falls back to a bare shell."""
        kids, comm = self.tmux.proc_tree()
        stack, seen = [self.tmux.window_pid("legacy", "myapp-a")], set()
        while stack:
            pid = stack.pop()
            if pid in seen:
                continue
            seen.add(pid)
            if "claude" in comm.get(pid, ""):
                os.kill(pid, signal.SIGKILL)
            stack.extend(kids.get(pid, []))

    def pane(self, session="legacy", window="myapp-a"):
        return self.fleet.tmux("capture-pane", "-p", "-t", f"={session}:={window}").stdout

    def adopt(self, *extra, target="legacy:myapp-a", sid=SID, cwd=None, proj="myapp", track="a"):
        return self.fleet.run(["fleet", "adopt", proj, track, "--session-id", sid,
                               "--cwd", cwd or self.cwd, "--tmux-target", target, *extra])

    def windows(self):
        """The legacy session's windows (the fleet session may be created by a sync)."""
        return self.fleet.tmux("list-windows", "-t", "=legacy", "-F",
                               "#{window_index}:#{window_name}:#{window_id}").stdout

    def keys(self):
        return read(os.path.join(self.fleet.home, ".stub", "claude.keys"))

    def transcript(self, text, age):
        d = self.paths.claude_project_dir(self.cwd)
        os.makedirs(d, exist_ok=True)
        f = os.path.join(d, SID + ".jsonl")
        with open(f, "w") as h:
            h.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "text", "text": text}], "stop_reason": "end_turn"}}) + "\n")
        t = time.time() - age
        os.utime(f, (t, t))


class AdoptValidationTests(AdoptBase):
    def refuses(self, r, word):
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(word, r.stderr)
        self.assertIsNone(self.sup.get("myapp/a"))

    def test_bad_names(self):
        self.legacy()
        self.refuses(self.adopt(proj="My App"), "project name")
        self.refuses(self.adopt(track="A_"), "track name")

    def test_bad_session_id(self):
        self.legacy()
        self.refuses(self.adopt(sid="not-a-uuid"), "session id")

    def test_missing_cwd(self):
        self.legacy()
        self.refuses(self.adopt(cwd=os.path.join(self.cwd, "nope")), "--cwd")

    def test_malformed_target(self):
        self.legacy()
        for t in ("legacy", "legacy:", ":myapp-a", "a:b:c", "=legacy:myapp-a"):
            self.refuses(self.adopt(target=t), "tmux-target")

    def test_window_must_exist_and_is_never_created(self):
        self.legacy()
        before = self.windows()
        self.refuses(self.adopt(target="legacy:myapp"), "does not exist")  # a prefix of a real name
        self.refuses(self.adopt(target="other:myapp-a"), "does not exist")
        self.assertEqual(self.windows(), before)

    def test_missing_options(self):
        r = self.fleet.run(["fleet", "adopt", "myapp", "a"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("usage", r.stderr)


class AdoptRecordTests(AdoptBase):
    def test_record_fields_and_output(self):
        self.legacy()
        r = self.adopt()
        self.assertEqual(r.returncode, 0, r.stderr)
        rec = self.sup.get("myapp/a")
        self.assertEqual(rec["tmux_target"], "=legacy:=myapp-a")
        self.assertTrue(rec["adopted"])
        self.assertEqual(rec["session_id"], SID)
        self.assertEqual(rec["cwd"], self.cwd)
        self.assertEqual((rec["project"], rec["track"], rec["kind"]), ("myapp", "a", "track"))
        self.assertIn("will not", r.stdout)
        self.assertIn("watch-only", r.stdout)
        self.assertTrue(rec["observe"])
        self.assertIn("observe", r.stdout)
        self.assertNotIn("only when asked", r.stdout)
        self.assertIn("legacy:myapp-a", r.stdout)

    def test_idempotent_needs_force(self):
        self.legacy()
        self.assertEqual(self.adopt().returncode, 0)
        r = self.adopt()
        self.assertEqual(r.returncode, 1)
        self.assertIn("--force", r.stderr)
        new = str(uuid.uuid4())
        self.assertEqual(self.adopt(sid=new).returncode, 1)
        self.assertEqual(self.sup.get("myapp/a")["session_id"], SID)
        self.assertEqual(self.adopt("--force", sid=new).returncode, 0)
        self.assertEqual(self.sup.get("myapp/a")["session_id"], new)

    def test_never_overwrites_a_fleet_owned_record(self):
        self.legacy()
        self.sup.register({"name": "myapp/a", "cwd": self.cwd, "kind": "track", "project": "myapp", "track": "a"})
        for extra in ((), ("--force",)):
            r = self.adopt(*extra)
            self.assertEqual(r.returncode, 1)
            self.assertIn("not adopted", r.stderr)
        self.assertNotIn("adopted", self.sup.get("myapp/a"))

    def test_restart_flag_is_opt_in(self):
        self.legacy()
        self.assertEqual(self.adopt("--no-restart").returncode, 0)
        self.assertFalse(self.sup.get("myapp/a")["restart"])
        self.assertEqual(self.adopt("--force", "--restart").returncode, 0)
        self.assertTrue(self.sup.get("myapp/a")["restart"])
        self.assertTrue(self.sup.get("myapp/a")["observe"])
        self.assertEqual(self.adopt("--force", "--restart", "--no-restart").returncode, 1)

    def test_remove_leaves_window_alone(self):
        self.legacy()
        self.adopt()
        before = (self.windows(), self.pane())
        r = self.fleet.run(["fleet", "adopt", "--remove", "myapp", "a"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNone(self.sup.get("myapp/a"))
        self.assertEqual((self.windows(), self.pane()), before)
        self.assertIn("not touched", r.stdout)

    def test_remove_refuses_unadopted_and_missing(self):
        r = self.fleet.run(["fleet", "adopt", "--remove", "myapp", "a"])
        self.assertEqual(r.returncode, 1)
        self.sup.register({"name": "myapp/a", "cwd": self.cwd, "kind": "track", "project": "myapp", "track": "a"})
        r = self.fleet.run(["fleet", "adopt", "--remove", "myapp", "a"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("not adopted", r.stderr)
        self.assertIsNotNone(self.sup.get("myapp/a"))

    def test_listed_in_usage(self):
        self.assertIn("adopt", self.fleet.run(["fleet", "--help"]).stdout)


class AdoptLiveTests(AdoptBase):
    def test_watch_only_end_to_end(self):
        self.legacy()
        self.transcript(ASK, 5 * 60)
        before = (self.windows(), self.pane(), self.keys(), read(self.inp))
        r = self.adopt()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.fleet.tmux("has-session", "-t", "=fleet").returncode, 1)  # adopt made no session
        self.assertEqual(self.sup.sync(), [])  # watch-only: sync does nothing to it
        t =self.fleet.run(["fleet-tick", "--dry-run"])
        self.assertEqual(t.returncode, 0, t.stderr)
        self.assertIn("myapp/a", t.stdout)
        self.assertIn("asking", t.stdout)
        self.assertEqual((self.windows(), self.pane(), self.keys(), read(self.inp)), before)
        s = self.fleet.run(["fleet", "status"])
        self.assertRegex(s.stdout, r"(?m)^a\s+adopted \(watch-only\)\s+-\s+-\s+asking, 5m ago \[target legacy:myapp-a\]$")
        self.assertIs(self.tmux.windows().get("myapp/a"), True)

    def test_say_types_into_the_adopted_window(self):
        self.legacy()
        self.adopt()
        r = self.fleet.run(["fleet-say", "myapp/a", "hello there"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("--adopted", r.stderr)
        self.assertEqual(read(self.inp), "")
        r = self.fleet.run(["fleet-say", "myapp/a", "hello there", "--adopted"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(wait_for(lambda: "hello there" in read(self.inp)))

    def test_stop_start_pause_never_touch_it(self):
        self.legacy()
        self.adopt()
        before = (self.windows(), self.keys(), self.pane())
        for cmd in (["stop", "myapp/a"], ["start", "myapp/a"]):
            r = self.fleet.run(["fleet", *cmd])
            self.assertEqual(r.returncode, 1, r.stdout)
            self.assertIn("adopted", r.stderr)
        r = self.fleet.run(["fleet", "pause"])
        self.assertNotIn("myapp/a: paused", r.stdout)
        self.assertTrue(self.sup.get("myapp/a")["enabled"])
        self.sup.stop("myapp/a")  # defence in depth: never C-c an adopted pane
        self.tmux.kill_window("myapp/a")
        self.assertEqual((self.windows(), self.keys(), self.pane()), before)

    def test_restart_optin_relaunches_only_in_that_target(self):
        self.legacy()
        self.adopt("--restart")
        self.kill_claude()
        self.assertTrue(wait_for(lambda: self.tmux.windows().get("myapp/a") is False))
        self.assertEqual(self.sup.sync(), [])  # still observing: restart is inert until --live
        self.assertEqual(self.live().returncode, 0)
        self.assertEqual(self.sup.sync(), ["myapp/a: restarted"])
        self.assertTrue(wait_for(lambda: self.tmux.windows().get("myapp/a")))
        self.assertEqual(self.sup.sync(), [])  # Claude alive: nothing to do
        self.kill_claude()
        self.assertTrue(wait_for(lambda: self.tmux.windows().get("myapp/a") is False))
        before = self.windows()
        self.assertEqual(self.sup.sync(), ["myapp/a: restarted"])
        self.assertTrue(wait_for(lambda: self.tmux.windows().get("myapp/a")))
        self.assertEqual(self.windows(), before)
        self.assertIn("--resume", self.fleet.stub_log("claude")[-1])

    def test_watch_only_never_relaunches_a_bare_shell(self):
        self.legacy()
        self.adopt()
        self.kill_claude()
        self.assertTrue(wait_for(lambda: self.tmux.windows().get("myapp/a") is False))
        before = (self.windows(), self.pane())
        self.assertEqual(self.sup.sync(), [])
        time.sleep(0.5)
        self.assertEqual((self.windows(), self.pane()), before)
        self.assertEqual(len(self.fleet.stub_log("claude")), 1)  # only the original start

    def test_gone_window_is_never_recreated(self):
        self.legacy()
        self.adopt("--restart")
        self.live()
        self.fleet.tmux("new-window", "-d", "-t", "=legacy:", "-n", "keep", "sleep", "60")
        self.fleet.tmux("kill-window", "-t", "=legacy:=myapp-a")
        before = self.windows()
        self.assertEqual(self.sup.sync(), ["myapp/a: SKIP (adopted window is gone)"])
        self.assertEqual(self.windows(), before)


class NormalPathUnchangedTests(AdoptBase):
    def test_derived_target(self):
        self.assertEqual(self.tmux._target("myapp/api"), "=fleet:=myapp/api")
        self.sup.register({"name": "myapp/api", "cwd": self.cwd})
        self.assertEqual(self.tmux._target("myapp/api"), "=fleet:=myapp/api")
        self.assertEqual(self.tmux._target("governor"), "=fleet:=governor")

    def test_normal_records_still_sync(self):
        self.sup.register({"name": "myapp/api", "cwd": self.cwd, "prompt": "x"})
        self.assertEqual(self.sup.sync(), ["myapp/api: created"])
        self.assertTrue(wait_for(lambda: self.tmux.windows().get("myapp/api")))
