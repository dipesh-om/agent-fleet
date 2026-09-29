"""fleet status lists adopted tracks (watch-only or live) with their tmux target."""
import os
import re

from tests.test_adopt import AdoptBase, SID


class StatusAdoptedTests(AdoptBase):
    def status(self, *args):
        r = self.fleet.run(["fleet", "status", *args])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def test_watch_only_then_live(self):
        self.legacy()
        self.assertEqual(self.adopt().returncode, 0)
        out = self.status()
        self.assertRegex(out, r"(?m)^a\s+adopted \(watch-only\)\s.*\[target legacy:myapp-a\]$")
        self.assertNotIn("=", out)
        self.assertNotIn("@", out)
        self.assertEqual(self.live().returncode, 0)
        self.assertRegex(self.status(), r"(?m)^a\s+adopted \(live\)\s.*\[target legacy:myapp-a\]$")

    def test_listed_once_when_also_in_yaml(self):
        self.legacy()
        self.adopt()
        out = self.status()
        self.assertEqual(len(re.findall(r"(?m)^a\s", out)), 1, out)
        self.assertRegex(out, r"(?m)^a\s+adopted \(watch-only\)\s+-\s+-\s")

    def test_project_without_fleet_yaml(self):
        self.legacy(window="oldapp-x")
        r = self.adopt(target="legacy:oldapp-x", proj="oldapp", track="x")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = self.status()
        self.assertRegex(out, r"(?m)^oldapp$")
        self.assertRegex(out, r"(?m)^x\s+adopted \(watch-only\)\s.*\[target legacy:oldapp-x\]$")
        self.assertRegex(self.status("--project", "oldapp"), r"(?m)^x\s+adopted")

    def test_status_of_one_adopted_track(self):
        self.legacy(window="oldapp-x")
        self.adopt(target="legacy:oldapp-x", proj="oldapp", track="x")
        out = self.status("oldapp/x")
        self.assertIn("adopted (watch-only)", out)
        self.assertIn("tmux target: legacy:oldapp-x", out)
        self.assertIn("mode: watch-only", out)
        out = self.status("x")
        self.assertIn("tmux target: legacy:oldapp-x", out)

    def test_yaml_track_status_shows_target(self):
        self.legacy()
        self.adopt()
        self.assertIn("tmux target: legacy:myapp-a", self.status("myapp/a"))

    def test_changed_window_is_still_reported(self):
        self.legacy()
        self.adopt()
        self.plain_window("spare")  # keeps the tmux session alive
        self.fleet.tmux("kill-window", "-t", "=legacy:=myapp-a")
        self.legacy_again()
        out = self.status()
        self.assertRegex(out, r"(?m)^a\s+adopted \(watch-only\)\s+-\s+-\s+window changed")

    def legacy_again(self):
        self.assertEqual(self.fleet.tmux("new-window", "-d", "-t", "=legacy:", "-n", "myapp-a",
                                         "sleep", "600").returncode, 0)

    def test_normal_track_unaffected(self):
        with open(os.path.join(self.fleet.home, "fleet", "myapp", "fleet.yaml"), "a") as f:
            f.write("  b: { branch: base-b, brief: briefs/a.md }\n")
        self.legacy()
        self.adopt()
        out = self.status()
        self.assertRegex(out, r"(?m)^b\s+down\s+-\s+-\s+-$")


class StatusAdoptedDocsTests(AdoptBase):
    def test_migration_guide_shows_the_output(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(here, "docs", "setup-remote.md")) as f:
            t = f.read()
        for w in ("adopted (watch-only)", "adopted (live)", "[target legacy:myapp-a]", "window gone"):
            self.assertIn(w, t, w)
