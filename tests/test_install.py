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
