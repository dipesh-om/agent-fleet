import contextlib
import io
import os
import shutil
from unittest import mock

from tests.helpers import FleetEnv, FleetTestCase, STUBS

TIMER = "fleet-tick.timer"


class StubGuardTests(FleetTestCase):
    def test_dangerous_commands_resolve_to_stubs(self):
        for n in ("sudo", "systemctl", "loginctl", "launchctl", "apt-get", "brew", "curl",
                  "pip3", "claude", "gh"):
            self.assertEqual(os.path.dirname(shutil.which(n, path=self.fleet.env["PATH"])), STUBS, n)


class SetupTests(FleetTestCase):
    def healthy(self):
        f = self.fleet
        f.set_stub("claude", "2.1.0 (Claude Code)\n", when="--version")
        f.set_stub("gh", "Logged in\n  - Token scopes: 'gist', 'read:org', 'repo'\n", when="auth status")
        f.set_stub("systemctl", "active\n", when="is-active")
        f.set_stub("loginctl", "Linger=yes\n", when="show-user")

    def restub(self, name, stdout="", code=0, when=None):
        """Replace all canned replies of a stub (the first matching reply wins)."""
        try:
            os.remove(os.path.join(self.fleet.home, ".stub", name + ".replies"))
        except OSError:
            pass
        self.fleet.set_stub(name, stdout, code, when)

    def setup_cmd(self, *args, input=None):
        return self.fleet.run(["fleet", "setup", *args], input=input)

    def files(self):
        out = []
        for d, _, fs in os.walk(self.fleet.home):
            if ".stub" in d:
                continue
            out += [os.path.join(d, x) for x in fs]
        return sorted(out)

    def test_check_all_ok(self):
        self.healthy()
        r = self.setup_cmd("--check")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for line in ("✓ claude 2.1.0, logged in", "✓ gh logged in (repo scope)",
                     "✓ fleet-tick.timer active, lingering on",
                     "! Remote Control: enable it for your org at claude.ai/admin-settings/claude-code"):
            self.assertIn(line, r.stdout)
        self.assertEqual(self.fleet.stub_log("sudo"), [])
        self.assertEqual(self.files(), [])

    def test_gh_without_repo_scope(self):
        self.healthy()
        self.restub("gh", "Logged in\n  - Token scopes: 'gist'\n", when="auth status")
        r = self.setup_cmd("--check")
        self.assertIn("✓ gh logged in\n", r.stdout)

    def test_check_logged_out(self):
        self.healthy()
        self.restub("claude", "", code=1, when="auth status")
        r = self.setup_cmd("--check")
        self.assertEqual(r.returncode, 1)
        self.assertIn("! claude: logged out — run: claude  then /login", r.stdout)
        self.assertEqual(self.files(), [])

    def test_check_gh_logged_out_and_claude_missing(self):
        self.healthy()
        self.restub("gh", "", code=1, when="auth status")
        self.fleet.env["PATH"] = self.tools_without_claude()
        r = self.setup_cmd("--check")
        self.assertEqual(r.returncode, 1)
        self.assertIn("run: gh auth login", r.stdout)
        self.assertIn("! claude: not installed", r.stdout)

    def tools_without_claude(self):
        d = os.path.join(self.fleet.home, "bin")
        os.makedirs(d)
        for n in os.listdir(STUBS):
            if n != "claude":
                os.symlink(os.path.join(STUBS, n), os.path.join(d, n))
        for n in ("python3", "bash", "env", "tmux", "git", "dirname"):
            src = shutil.which(n, path="/usr/bin:/bin")
            if src:
                os.symlink(src, os.path.join(d, n))
        return d

    def test_setup_asks_before_sudo(self):
        self.healthy()
        self.restub("loginctl", "Linger=no\n", when="show-user")
        self.restub("systemctl", "inactive\n", code=3, when="is-active")
        r = self.setup_cmd(input="n\n")
        self.assertEqual(self.fleet.stub_log("sudo"), [], r.stdout)
        self.assertTrue(os.path.exists(self.unit("fleet-tick.timer")))

    def unit(self, n):
        return os.path.join(self.fleet.home, ".config", "systemd", "user", n)

    def test_setup_yes_then_idempotent(self):
        self.healthy()
        self.restub("loginctl", "Linger=no\n", when="show-user")
        self.restub("systemctl", "inactive\n", code=3, when="is-active")
        r = self.setup_cmd("--yes")
        self.assertIn(["loginctl", "enable-linger", __import__("getpass").getuser()],
                      self.fleet.stub_log("sudo"), r.stdout)
        for n in ("fleet-tick.timer", "fleet-tick.service"):
            self.assertTrue(os.path.exists(self.unit(n)))
        self.assertIn(["--user", "enable", "--now", TIMER], self.fleet.stub_log("systemctl"))
        self.assertTrue(os.path.exists(os.path.join(self.fleet.home, ".config", "fleet", "config.yaml")))
        # now everything reports healthy
        self.restub("systemctl", "active\n", when="is-active")
        self.restub("loginctl", "Linger=yes\n", when="show-user")
        before = {n: self.fleet.stub_log(n) for n in ("sudo", "systemctl", "loginctl", "apt-get")}
        snap = self.files()
        r = self.setup_cmd("--yes")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(self.files(), snap)
        after = {n: self.fleet.stub_log(n) for n in before}
        self.assertEqual(after["sudo"], before["sudo"])
        self.assertEqual(after["apt-get"], before["apt-get"])
        self.assertEqual([x for x in after["systemctl"] if "enable" in x or "daemon-reload" in x],
                         [x for x in before["systemctl"] if "enable" in x or "daemon-reload" in x])

    def test_setup_mac_writes_plist(self):
        self.healthy()
        self.fleet.env["FLEET_PLATFORM"] = "mac"
        self.restub("launchctl", "", code=1, when="list")
        r = self.setup_cmd("--yes")
        plist = os.path.join(self.fleet.home, "Library", "LaunchAgents", "dev.agent-fleet.tick.plist")
        self.assertTrue(os.path.exists(plist), r.stdout + r.stderr)
        with open(plist) as f:
            text = f.read()
        self.assertIn(os.path.join(self.fleet.home, ".local", "bin", "fleet-tick"), text)
        self.assertNotIn("__HOME__", text)
        self.assertTrue(any(x[:2] == ["load", "-w"] for x in self.fleet.stub_log("launchctl")))
        self.assertEqual(self.fleet.stub_log("systemctl"), [])
        self.assertIn("sleep", r.stdout)

    def test_missing_packages_use_sudo_apt_after_consent(self):
        self.healthy()
        d = os.path.join(self.fleet.home, "bin")
        os.makedirs(d)
        for n in os.listdir(STUBS):
            if n != "gh":
                os.symlink(os.path.join(STUBS, n), os.path.join(d, n))
        self.fleet.env["PATH"] = d
        for n in ("python3", "bash", "env", "tmux", "git", "dirname"):
            src = shutil.which(n, path="/usr/bin:/bin")
            if src:
                os.symlink(src, os.path.join(d, n))
        r = self.setup_cmd(input="n\n")
        self.assertEqual(self.fleet.stub_log("sudo"), [], r.stdout)
        self.assertIn("gh", r.stdout)
        r = self.setup_cmd("--yes")
        log = self.fleet.stub_log("sudo")
        self.assertLess(log.index(["apt-get", "update"]),
                        log.index(["apt-get", "install", "-y", "git", "tmux", "gh", "python3", "python3-yaml"]))
        self.assertIn(["apt-get", "install", "-y", "git", "tmux", "gh", "python3", "python3-yaml"],
                      self.fleet.stub_log("sudo"), r.stdout)


    def test_setup_rejects_unknown_args(self):
        self.healthy()
        r = self.setup_cmd("--chek")
        self.assertEqual(r.returncode, 1)
        self.assertIn("usage: fleet setup", r.stdout + r.stderr)
        self.assertEqual(self.files(), [])
        self.assertEqual(self.fleet.stub_log("systemctl"), [])

    def install_local(self, name="claude"):
        d = os.path.join(self.fleet.home, ".local", "bin")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, name)
        with open(path, "w") as f:
            f.write('#!/bin/bash\nexec "%s" "$@"\n' % os.path.join(STUBS, name))
        os.chmod(path, 0o755)
        return path

    def test_claude_found_in_local_bin_with_a_path_note(self):
        self.healthy()
        self.fleet.env["PATH"] = self.tools_without_claude()
        self.install_local()
        r = self.setup_cmd("--check")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("not installed", r.stdout)
        self.assertIn("✓ claude 2.1.0, logged in", r.stdout)
        self.assertIn("found in ~/.local/bin, which is not on PATH", r.stdout)
        self.assertIn('export PATH="$HOME/.local/bin:$PATH"', r.stdout)

    def test_no_note_when_claude_is_on_path(self):
        self.healthy()
        self.install_local()
        r = self.setup_cmd("--check")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("\u2713 claude", r.stdout)
        self.assertNotIn("not on PATH", r.stdout)

    def test_logged_out_claude_in_local_bin_is_still_found(self):
        self.healthy()
        self.restub("claude", "", code=1, when="auth status")
        self.fleet.env["PATH"] = self.tools_without_claude()
        self.install_local()
        r = self.setup_cmd("--check")
        self.assertIn("! claude: logged out", r.stdout)
        self.assertNotIn("not installed", r.stdout)

    def test_gh_found_in_local_bin(self):
        self.healthy()
        d = self.tools_without_claude()
        os.unlink(os.path.join(d, "gh"))
        self.fleet.env["PATH"] = d
        self.install_local("gh")
        self.install_local("claude")
        r = self.setup_cmd("--check")
        self.assertIn("✓ gh logged in (repo scope)", r.stdout)
        self.assertNotIn("missing: gh", r.stdout)

    def test_find_claude_helper(self):
        from fleetlib import paths
        self.fleet.env["PATH"] = self.tools_without_claude()
        with mock.patch.dict(os.environ, {"HOME": self.fleet.home, "PATH": self.fleet.env["PATH"]}):
            self.assertIsNone(paths.find_claude())
            self.assertEqual(paths.claude_cmd(), "claude")
            path = self.install_local()
            self.assertEqual(paths.find_claude(), path)
            self.assertEqual(paths.claude_cmd(), path)
        with mock.patch.dict(os.environ, {"HOME": self.fleet.home, "PATH": STUBS + ":/usr/bin"}):
            self.assertEqual(paths.claude_cmd(), "claude")

    def test_launch_cmd_uses_local_bin_claude_off_path(self):
        from fleetlib import supervisor
        rec = {"name": "myapp/api", "cwd": self.fleet.home, "session_id": "s1", "prompt": "hi"}
        with mock.patch.dict(os.environ, {"HOME": self.fleet.home, "PATH": "/usr/bin:/bin"}):
            self.assertIn(" claude ", supervisor.launch_cmd(rec) + " ")
            path = self.install_local()
            self.assertIn("'%s'" % path, supervisor.launch_cmd(rec))
        with mock.patch.dict(os.environ, {"HOME": self.fleet.home, "PATH": STUBS + ":/usr/bin"}):
            self.assertNotIn(path, supervisor.launch_cmd(rec))

    def test_plan_runs_claude_from_local_bin_off_path(self):
        import subprocess
        from tests.helpers import REPO
        from tests.gitrepo import GitRepo
        repo = GitRepo(os.path.join(self.fleet.home, "work"), clone_name="myapp").clone
        spec = os.path.join(repo, "spec.md")
        with open(spec, "w") as f:
            f.write("# spec\n")
        bindir = os.path.join(self.fleet.home, "onlygit")
        os.makedirs(bindir)
        for n in ("git", "basename", "dirname", "env", "grep", "sort", "mkdir", "python3", "bash", "sed"):
            os.symlink(shutil.which(n, path="/usr/bin:/bin"), os.path.join(bindir, n))
        self.install_local()
        env = dict(self.fleet.env, PATH=bindir)
        r = subprocess.run(["/usr/bin/python3", os.path.join(REPO, "bin", "fleet"), "plan", spec],
                           env=env, input="", capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.fleet.stub_log("claude")), 1)


class CliTests(FleetTestCase):
    def test_cli_lists_set_model(self):
        r = self.fleet.run(["fleet", "--help"])
        self.assertIn("set-model", r.stdout)
        r = self.fleet.run(["fleet", "set-model"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("usage: fleet set-model", r.stderr)

    def test_cli_unknown_and_unavailable(self):
        r = self.fleet.run(["fleet", "frobnicate"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("usage: fleet", r.stdout + r.stderr)
        r = self.fleet.run(["fleet", "--help"])
        self.assertEqual(r.returncode, 0)
        for c in ("setup", "plan", "launch", "status", "govern", "stop", "start", "pause", "resume", "push"):
            self.assertIn(c, r.stdout)
        r = self.fleet.run(["fleet"])
        self.assertIn("usage: fleet", r.stdout)
        from fleetlib import cli
        with mock.patch.dict(cli.COMMANDS, {"frobnicate-soon": "a command that does not exist yet"}):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(cli.main(["frobnicate-soon"]), 2)
        self.assertIn("fleet frobnicate-soon: not available yet", out.getvalue())

    def test_tick_dry_run(self):
        r = self.fleet.run(["fleet-tick", "--dry-run"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.fleet.home, ".local", "state", "fleet", "tick.log")))
        r = self.fleet.run(["fleet-tick"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.exists(os.path.join(self.fleet.home, ".local", "state", "fleet", "tick.log")))
