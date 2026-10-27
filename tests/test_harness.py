import os
import shutil
import subprocess
import unittest

from tests.helpers import REPO, FleetEnv


class HarnessTest(unittest.TestCase):
    def test_stub_first_on_path_and_home_isolated(self):
        with FleetEnv() as env:
            found = shutil.which("claude", path=env.env["PATH"])
            self.assertTrue(found.endswith("tests/stubs/claude"), found)
            self.assertNotEqual(env.env["HOME"], os.path.expanduser("~"))
            self.assertEqual(env.env["FLEET_TMUX_SESSION"], "fleet")
            self.assertEqual(env.env["PYTHONPATH"].split(os.pathsep)[0], os.path.join(REPO, "lib"))  # a faked clock adds a second entry

    def test_stub_records_argv_and_replies(self):
        with FleetEnv() as env:
            env.set_stub("gh", stdout="hello\n", code=3, when="pr list")
            r = subprocess.run(["gh", "pr", "list"], env=env.env, capture_output=True, text=True)
            self.assertEqual((r.stdout, r.returncode), ("hello\n", 3))
            r = subprocess.run(["gh", "auth", "status"], env=env.env, capture_output=True, text=True)
            self.assertEqual((r.stdout, r.returncode), ("", 0))
            self.assertEqual(env.stub_log("gh"), [["pr", "list"], ["auth", "status"]])

    def test_claude_print_mode_and_interactive(self):
        with FleetEnv() as env:
            env.set_stub("claude", stdout="canned", when="-p")
            r = subprocess.run(["claude", "-p", "hi"], env=env.env, capture_output=True, text=True)
            self.assertIn("canned", r.stdout)
            r = subprocess.run(["claude"], env=env.env, input="one\ntwo\n", capture_output=True, text=True)
            self.assertIn("❯ ", r.stdout)
            with open(os.path.join(env.home, ".stub", "claude.input")) as f:
                self.assertEqual(f.read().split("\n")[:2], ["one", "two"])

    def test_tmux_socket_cleaned_up(self):
        with FleetEnv() as env:
            sock = env.env["FLEET_TMUX_SOCKET"]
            self.assertTrue(sock.startswith("fleet-test-"))
            env.tmux("new-session", "-d", "-s", "fleet", "sleep 60")
            self.assertEqual(env.tmux("has-session", "-t", "fleet").returncode, 0)
        r = subprocess.run(["tmux", "-L", sock, "has-session", "-t", "fleet"], capture_output=True)
        self.assertNotEqual(r.returncode, 0)

    def test_close_waits_for_stubborn_pane_processes_before_removing_home(self):
        import time
        env = FleetEnv().__enter__()
        home = env.home
        loop = "trap '' HUP TERM; while :; do mkdir -p \"$HOME/late\"; sleep 0.05; done"
        subprocess.run(["tmux", "-L", env.env["FLEET_TMUX_SOCKET"], "new-session", "-d", "-s", "fleet",
                        "bash", "-c", loop], env=env.env, check=True)
        time.sleep(0.5)
        env.close()
        time.sleep(0.5)
        self.assertFalse(os.path.exists(home))

    def test_stub_does_not_recreate_a_removed_home(self):
        with FleetEnv() as e:
            home = os.path.join(e.home, "gone")
        r = subprocess.run([os.path.join(REPO, "tests", "stubs", "claude"), "-p", "x"],
                           env={"HOME": home, "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
        self.assertFalse(os.path.exists(home))

    def test_patch_sets_os_environ(self):
        with FleetEnv() as env:
            with env.patch():
                self.assertEqual(os.environ["HOME"], env.home)
            self.assertNotEqual(os.environ["HOME"], env.home)


class PathsTest(unittest.TestCase):
    def test_paths(self):
        with FleetEnv() as env, env.patch():
            from fleetlib import paths
            h = env.home
            self.assertEqual(paths.home(), h)
            self.assertEqual(paths.config_path(), h + "/.config/fleet/config.yaml")
            self.assertEqual(paths.sessions_path(), h + "/.local/state/fleet/sessions.json")
            self.assertEqual(paths.tick_path(), h + "/.local/state/fleet/tick.json")
            self.assertTrue(os.path.isdir(paths.state_dir()))
            self.assertEqual(paths.projects_dir(), h + "/fleet")
            self.assertEqual(paths.projects_dir({"projects": "~/x"}), h + "/x")
            self.assertEqual(paths.governor_dir(), h + "/fleet/governor")
            self.assertEqual(paths.claude_project_dir("/a/b_c.d/"), h + "/.claude/projects/-a-b-c-d")
            self.assertEqual(paths.claude_project_dir("/tmp/it's here/x@y"),
                             h + "/.claude/projects/-tmp-it-s-here-x-y")


if __name__ == "__main__":
    unittest.main()
