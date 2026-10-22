import glob
import os
import stat
import subprocess

from tests.helpers import REPO, FleetTestCase


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


class PrivateFilesTests(FleetTestCase):
    def setUp(self):
        super().setUp()
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        from fleetlib import events, governor, investigator, paths, tick
        self.paths, self.events, self.governor, self.inv, self.tick = paths, events, governor, investigator, tick

    def no_group_other(self, path):
        self.assertEqual(mode(path) & 0o077, 0, "%s is %o" % (path, mode(path)))

    def test_state_dir_is_private_even_when_it_already_exists(self):
        d = os.path.join(self.fleet.home, ".local", "state", "fleet")
        os.makedirs(d, mode=0o755)
        os.chmod(d, 0o755)
        self.assertEqual(self.paths.state_dir(), d)
        self.assertEqual(mode(d), 0o700)

    def test_state_files_are_private(self):
        self.tick.log("observed: hello")
        self.events.save_state({"a": 1})
        self.events.set_paused(True)
        from fleetlib import commands
        for p in (os.path.join(self.paths.state_dir(), n) for n in ("tick.log", "tick.json")):
            self.no_group_other(p)
        self.no_group_other(self.events.paused_path())
        self.assertTrue(commands)

    def test_governor_files_and_dirs_are_private(self):
        from fleetlib import config
        self.governor.ensure_governor(config.load_config())
        g = self.paths.governor_dir()
        self.assertEqual(mode(g), 0o700)
        self.no_group_other(os.path.join(g, "log"))
        self.no_group_other(os.path.join(g, "state.md"))

    def test_report_and_reports_dir_are_private(self):
        final = os.path.join(self.inv.reports_dir(), "x.md")
        self.inv._publish({"report": final}, b"# report\n")
        self.assertEqual(mode(self.inv.reports_dir()), 0o700)
        self.assertEqual(mode(final), 0o600)

    def test_fleet_files_private_at_any_umask(self):
        from fleetlib import config, supervisor
        for um in (0o022, 0o077):
            with self.subTest(umask=oct(um)):
                os.umask(um)
                self.tick.log("observed: hello")
                self.events.save_state({"a": 1})
                supervisor.register({"name": "myapp/api", "cwd": "/x"})
                self.governor.ensure_governor(config.load_config())
                final = os.path.join(self.inv.reports_dir(), "x%o.md" % um)
                self.inv._publish({"report": final}, b"# report\n")
                self.assertEqual(mode(self.paths.state_dir()), 0o700)
                self.assertEqual(mode(self.paths.governor_dir()), 0o700)
                self.assertEqual(mode(self.inv.reports_dir()), 0o700)
                st = self.paths.state_dir()
                for f in (self.paths.sessions_path(), os.path.join(st, "tick.log"), os.path.join(st, "tick.json"),
                          os.path.join(self.paths.governor_dir(), "state.md"), final):
                    self.assertEqual(mode(f), 0o600, f)

    def test_every_bin_sets_a_private_umask(self):
        for path in sorted(glob.glob(os.path.join(REPO, "bin", "*"))):
            text = open(path).read()
            self.assertTrue("os.umask(0o077)" in text or "\numask 077\n" in text or "process.umask(0o077)" in text, path)

    def test_cli_under_umask_022_is_private(self):
        r = subprocess.run(["bash", "-c", "umask 022; exec " + os.path.join(REPO, "bin", "fleet-supervisor") + " ls"],
                           env=self.fleet.env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        d = os.path.join(self.fleet.home, ".local", "state", "fleet")
        self.assertTrue(os.path.isdir(d), r.stderr)
        self.assertEqual(mode(d), 0o700)
