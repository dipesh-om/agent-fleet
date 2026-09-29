import os
import subprocess
import tempfile
from unittest import mock

from tests.helpers import REPO, FleetTestCase


class EnvScrubTests(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import investigator
        self.inv = investigator

    def test_harden_env_drops_copied_credential_config(self):
        pairs = [("http.https://x.example/.extraheader", "AUTHORIZATION: bearer zz"),
                 ("credential.helper", "store"), ("url.https://tok@host/.insteadOf", "https://host/"),
                 ("Credential.https://h.username", "u"), ("core.x", "keep")]
        environ = {"GIT_CONFIG_COUNT": str(len(pairs))}
        for i, (k, v) in enumerate(pairs):
            environ[f"GIT_CONFIG_KEY_{i}"], environ[f"GIT_CONFIG_VALUE_{i}"] = k, v
        env = self.inv.harden_env(environ)
        keys = [env[f"GIT_CONFIG_KEY_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))]
        self.assertEqual(keys[0], "core.x")
        self.assertEqual(keys[1:], [k for k, _ in self.inv._HARDEN_GIT])
        self.assertNotIn("bearer", " ".join(env.values()))

    def test_scrub_names_cover_more_credentials(self):
        environ = {"MY_SERVICE_PAT": "1", "STRIPE_KEY": "1", "cloud_credentials": "1", "DATABASE_URL": "1",
                   "app_password": "1", "ANTHROPIC_API_KEY": "1", "CLAUDE_CODE_OAUTH_KEY": "1",
                   "PATH": "1", "HOME": "1", "EDITOR": "1", "MONKEY": "1", "KEYBOARD": "1"}
        got = set(self.inv.scrub_names(environ))
        for n in ("MY_SERVICE_PAT", "STRIPE_KEY", "cloud_credentials", "DATABASE_URL", "app_password"):
            self.assertIn(n, got)
        for n in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_KEY", "PATH", "HOME", "EDITOR", "MONKEY", "KEYBOARD"):
            self.assertNotIn(n, got)


class AdoptedRecordTests(FleetTestCase):
    def test_investigate_is_reserved_in_adopt(self):
        r = self.fleet.run(["fleet", "adopt", "myapp", "investigate", "--session-id",
                            "123e4567-e89b-12d3-a456-426614174000", "--cwd", "/tmp", "--tmux-target", "x:y"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("reserved", r.stderr)

    def test_investigator_never_replaces_an_adopted_record(self):
        from fleetlib import investigator, supervisor
        supervisor.replace({"name": "myapp/investigate", "cwd": "/tmp", "adopted": True,
                            "tmux_target": "=x:=y", "kind": "track"})
        with self.assertRaises(investigator.InvestigateError):
            supervisor.replace({"name": "myapp/investigate", "cwd": "/tmp"}, investigator.refuse_adopted)
        self.assertTrue(supervisor.get("myapp/investigate")["adopted"])
        supervisor.replace({"name": "myapp/other", "cwd": "/tmp"}, investigator.refuse_adopted)


class BranchValidationTests(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import project
        self.project = project
        self.dir = os.path.join(self.fleet.home, "fleet", "myapp")
        os.makedirs(self.dir)

    def load(self, base="main", branch="feat/api-1.x"):
        with open(os.path.join(self.dir, "fleet.yaml"), "w") as f:
            f.write("repo: /tmp/x\nbase: '%s'\ntracks:\n  api: { branch: '%s', brief: b.md }\n" % (base, branch))
        return self.project.load_project("myapp")

    def test_good_names_load(self):
        self.assertEqual(self.load().tracks["api"].branch, "feat/api-1.x")

    def test_bad_branch_and_base_are_rejected(self):
        for bad in ("-x", "--upload-pack=x", "a b", "a:b", "a..b", "a;b", "$(x)", "a\\b", "", "a\nb", "é"):
            for kw in ({"branch": bad}, {"base": bad}):
                with self.assertRaises(self.project.ProjectError, msg=repr(bad)):
                    self.load(**kw)

    def test_demo_and_template_still_load(self):
        for rel in ("examples/demo", "templates/fleet.yaml"):
            self.assertTrue(self.project.load_project(os.path.join(REPO, rel)).tracks)


class CrossRepoTests(FleetTestCase):
    def test_status_ignores_fork_prs(self):
        from fleetlib import status
        prs = [{"number": 9, "headRefName": "feat", "state": "OPEN", "isCrossRepository": True},
               {"number": 3, "headRefName": "feat", "state": "OPEN", "isCrossRepository": False}]
        self.assertEqual(status.pr_for(prs, "feat")["number"], 3)
        self.assertIsNone(status.pr_for(prs[:1], "feat"))
        self.assertFalse(status._merged([{"headRefName": "feat", "state": "MERGED", "isCrossRepository": True}], "feat"))

    def test_is_merged_ignores_fork_prs(self):
        from fleetlib import github
        p = mock.Mock(repo="/x")
        p.tracks = {"api": mock.Mock(branch="feat")}
        with mock.patch.object(github, "gh_json", return_value=[{"number": 1, "isCrossRepository": True}]) as g:
            self.assertFalse(github.is_merged(p, "api"))
            self.assertIn("isCrossRepository", ",".join(g.call_args[0]))
        with mock.patch.object(github, "gh_json", return_value=[{"number": 1, "isCrossRepository": False}]):
            self.assertTrue(github.is_merged(p, "api"))


class RebaseOutputTests(FleetTestCase):
    def test_check_output_is_redacted_and_capped(self):
        from fleetlib import rebase
        key = "AK" + "IA" + "ABCDEFGHIJKLMNOP"
        cmd = "echo %s; head -c 20000 /dev/zero | tr '\\0' 'x'; echo; exit 2" % key
        p = mock.Mock(checks=[cmd])
        with self.assertRaises(rebase.RebaseError) as cm:
            rebase._checks(p, tempfile.gettempdir())
        msg = str(cm.exception)
        self.assertNotIn(key, msg.split("\n", 1)[1])
        self.assertIn("[redacted]", msg)
        self.assertLess(len(msg), 6000)


class TmuxTargetTests(FleetTestCase):
    def test_adopted_target_is_scoped_to_its_session(self):
        from fleetlib import supervisor, tmux
        supervisor.replace({"name": "p/t", "cwd": "/tmp", "adopted": True, "tmux_target": "=other:=win",
                            "window_id": "@7", "kind": "track"})
        self.assertEqual(tmux._target("p/t"), "=other:@7")
        supervisor.replace({"name": "p/u", "cwd": "/tmp", "adopted": True, "tmux_target": "=other:=win",
                            "kind": "track"})
        self.assertEqual(tmux._target("p/u"), "=other:=win")

    def test_scoped_target_is_refused_by_tmux_for_a_foreign_window(self):
        sock = "fleet-l9-%d" % os.getpid()
        t = ["tmux", "-L", sock, "-f", "/dev/null"]
        self.addCleanup(subprocess.run, ["tmux", "-L", sock, "kill-server"], capture_output=True)
        subprocess.run(t + ["new-session", "-d", "-s", "one", "-n", "w1", "sleep 30"], check=True)
        subprocess.run(t + ["new-session", "-d", "-s", "two", "-n", "w2", "sleep 30"], check=True)
        wid = subprocess.run(t + ["list-windows", "-t", "=two", "-F", "#{window_id}"], capture_output=True,
                             text=True).stdout.strip()
        ok = subprocess.run(t + ["capture-pane", "-p", "-t", "=two:" + wid], capture_output=True, text=True)
        bad = subprocess.run(t + ["capture-pane", "-p", "-t", "=one:" + wid], capture_output=True, text=True)
        self.assertEqual(ok.returncode, 0)
        self.assertNotEqual(bad.returncode, 0)
