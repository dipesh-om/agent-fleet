import os
import subprocess

from tests.helpers import FleetTestCase, REPO


class InstallTests(FleetTestCase):
    def test_install_into_prefix(self):
        prefix = os.path.join(self.fleet.home, "pfx")
        skills = os.path.join(self.fleet.home, "skills")
        env = dict(self.fleet.env, PREFIX=prefix, SKILLS_DIR=skills)
        env.pop("PYTHONPATH")
        r = subprocess.run([os.path.join(REPO, "install.sh")], env=env, capture_output=True, text=True,
                           cwd=self.fleet.home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("next: fleet setup", r.stdout)
        for p in ("bin/fleet", "bin/fleet-tick", "lib/agent-fleet/fleetlib/cli.py",
                  "share/agent-fleet/systemd/fleet-tick.timer",
                  "share/agent-fleet/skills/fleet-governor/state-template.md",
                  "share/agent-fleet/launchd/dev.agent-fleet.tick.plist"):
            self.assertTrue(os.path.exists(os.path.join(prefix, p)), p)
        self.assertNotIn("__pycache__", os.listdir(os.path.join(prefix, "lib/agent-fleet/fleetlib")))
        out = subprocess.run([os.path.join(prefix, "bin", "fleet"), "--help"], env=env, capture_output=True,
                             text=True, cwd="/")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("usage: fleet", out.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.fleet.home, ".config")))
        # installed layout finds its share dir
        share = subprocess.run([os.path.join(prefix, "bin", "fleet"), "setup", "--check"], env=env,
                               capture_output=True, text=True, cwd="/")
        self.assertNotIn("Traceback", share.stderr)
        for name in os.listdir(os.path.join(prefix, "bin")):
            with open(os.path.join(prefix, "bin", name)) as f:
                self.assertNotIn("claude-tasks", f.read())

    def test_tick_service_has_a_path(self):
        with open(os.path.join(REPO, "systemd", "fleet-tick.service")) as f:
            lines = f.read().splitlines()
        self.assertIn("Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin", lines)


class TrustTests(FleetTestCase):
    def setUp(self):
        super().setUp()
        self.cfg = os.path.join(self.fleet.home, ".claude.json")
        self.dir = os.path.join(self.fleet.home, "repo")
        os.makedirs(self.dir)

    def trust(self, *dirs):
        return subprocess.run([os.path.join(REPO, "bin", "fleet-trust"), *dirs], env=self.fleet.env,
                              capture_output=True, text=True, cwd=self.fleet.home)

    def test_missing_file_is_a_friendly_error(self):
        r = self.trust(self.dir)
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn(".claude.json", r.stderr)
        self.assertFalse(os.path.exists(self.cfg))

    def test_corrupt_file_is_left_alone(self):
        with open(self.cfg, "w") as f:
            f.write("{oops")
        r = self.trust(self.dir)
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("Traceback", r.stderr)
        with open(self.cfg) as f:
            self.assertEqual(f.read(), "{oops")

    def test_parallel_runs_lose_no_entry(self):
        import json
        with open(self.cfg, "w") as f:
            json.dump({"keep": 1}, f)
        dirs = []
        for i in range(8):
            d = os.path.join(self.fleet.home, "r%d" % i)
            os.makedirs(d)
            dirs.append(d)
        procs = [subprocess.Popen([os.path.join(REPO, "bin", "fleet-trust"), d], env=self.fleet.env,
                                  stdout=subprocess.DEVNULL) for d in dirs]
        for pr in procs:
            self.assertEqual(pr.wait(timeout=60), 0)
        with open(self.cfg) as f:
            data = json.load(f)
        self.assertEqual(data["keep"], 1)
        for d in dirs:
            self.assertTrue(data["projects"][d]["hasTrustDialogAccepted"])
        self.assertEqual(os.stat(self.cfg).st_mode & 0o777, 0o600)
