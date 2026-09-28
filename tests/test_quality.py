import json
import os

from tests import gitrepo
from tests.helpers import FleetTestCase, REPO

DAY = 86400
NOW = 1_800_000_000.0

YAML = """\
repo: {repo}
base: main
tracks:
  ui: {{ branch: base-ui, brief: briefs/ui.md, plan: PLAN.md, reviewer: sonnet }}
  api: {{ branch: base-api, brief: briefs/api.md, model: opus, plan: PLAN.md, reviewer: sonnet }}
  web: {{ branch: base-web, brief: briefs/web.md, model: opus, reviewer: opus }}
  db: {{ branch: base-db, brief: briefs/db.md, plan: PLAN.md, reviewer: sonnet }}
"""


class QualityBase(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import events, paths, project, quality
        self.events, self.paths, self.quality = events, paths, quality
        d = os.path.join(self.fleet.home, "fleet", "myapp")
        os.makedirs(d)
        repo = os.path.join(self.fleet.home, "repo")
        os.makedirs(repo)
        self.yaml_path = os.path.join(d, "fleet.yaml")
        with open(self.yaml_path, "w") as f:
            f.write(YAML.format(repo=repo))
        self.p = project.load_project("myapp")
        self.cfg = {}

    def worktree(self, name):
        wt = project_worktree(self.p, name)
        gitrepo.init_repo(wt)
        return wt


def project_worktree(p, name):
    from fleetlib import project
    return project.worktree_path(p, name)


class LedgerTest(QualityBase):
    def make(self, wt, boundary_age=None):
        ages = {"NEW1": 1 * DAY, "NEW2": 6 * DAY, "PASS": 1 * DAY, "OLD": 8 * DAY,
                "NEW3": boundary_age if boundary_age is not None else 2 * DAY}
        shas = {}
        for k, age in ages.items():
            shas[k] = gitrepo.commit_file_at(wt, k + ".txt", k, k, NOW - age)
        with open(os.path.join(REPO, "tests", "fixtures", "ledger.md")) as f:
            text = f.read()
        for k, sha in shas.items():
            text = text.replace("@%s@" % k, sha[:12])
        with open(os.path.join(wt, "PLAN.md"), "w") as f:
            f.write(text)

    def test_counts_only_in_window_fixes(self):
        wt = self.worktree("ui")
        self.make(wt)
        # NEW1, NEW2, NEW3 count; passed, old, unknown sha and the non-ledger line do not
        self.assertEqual(self.quality.ledger_fixes(self.p, self.p.tracks["ui"], NOW), 3)

    def test_window_edge_is_inclusive(self):
        wt = self.worktree("ui")
        self.make(wt, boundary_age=7 * DAY)
        self.assertEqual(self.quality.ledger_fixes(self.p, self.p.tracks["ui"], NOW), 3)
        self.assertEqual(self.quality.ledger_fixes(self.p, self.p.tracks["ui"], NOW + 1), 2)

    def test_days_parameter(self):
        wt = self.worktree("ui")
        self.make(wt)
        self.assertEqual(self.quality.ledger_fixes(self.p, self.p.tracks["ui"], NOW, days=2), 2)

    def test_missing_worktree_or_plan_is_zero(self):
        self.assertEqual(self.quality.ledger_fixes(self.p, self.p.tracks["ui"], NOW), 0)
        self.worktree("ui")
        self.assertEqual(self.quality.ledger_fixes(self.p, self.p.tracks["ui"], NOW), 0)


class VerifyTest(QualityBase):
    def test_record_and_count(self):
        q = self.quality
        q.record_verify("myapp", 5, "ui", False, ts=NOW - 1 * DAY)
        q.record_verify("myapp", 6, "ui", False, ts=NOW - 8 * DAY)     # too old
        q.record_verify("myapp", 7, "ui", True, ts=NOW - 1 * DAY)      # passed
        q.record_verify("myapp", 8, "api", False, ts=NOW - 1 * DAY)    # other track
        q.record_verify("other", 9, "ui", False, ts=NOW - 1 * DAY)     # other project
        q.record_verify("myapp", 10, "ui", False, ts=NOW - 7 * DAY)    # window edge counts
        self.assertEqual(q.verify_failures("myapp", "ui", NOW), 2)
        self.assertEqual(q.verify_failures("myapp", "api", NOW), 1)
        self.assertEqual(q.verify_failures("myapp", "ui", NOW, days=2), 1)

    def test_line_format(self):
        self.quality.record_verify("myapp", 5, "ui", False, ts=12.5)
        with open(os.path.join(self.paths.state_dir(), "verify.jsonl")) as f:
            rec = json.loads(f.read().splitlines()[0])
        self.assertEqual(rec, {"ts": 12.5, "project": "myapp", "pr": 5, "track": "ui", "ok": False})

    def test_track_resolved_from_snapshot(self):
        from fleetlib import ghwatch
        ghwatch.save_snapshot("myapp", {"5": {"number": 5, "headRefName": "base-ui", "track": "ui"}})
        self.quality.record_verify("myapp", 5, None, False, ts=NOW)
        self.quality.record_verify("myapp", 99, None, False, ts=NOW)
        with open(os.path.join(self.paths.state_dir(), "verify.jsonl")) as f:
            recs = [json.loads(x) for x in f.read().splitlines()]
        self.assertEqual([r["track"] for r in recs], ["ui", None])
        self.assertEqual(self.quality.verify_failures("myapp", "ui", NOW), 1)

    def test_default_ts_is_now_and_garbage_lines_tolerated(self):
        import time
        self.quality.record_verify("myapp", 1, "ui", False)
        with open(os.path.join(self.paths.state_dir(), "verify.jsonl"), "a") as f:
            f.write("not json\n[1]\n")
        self.assertEqual(self.quality.verify_failures("myapp", "ui", time.time() + 5), 1)

    def test_no_log_is_zero(self):
        self.assertEqual(self.quality.verify_failures("myapp", "ui", NOW), 0)


class SuggestionTest(QualityBase):
    def setUp(self):
        super().setUp()
        self.st = self.events.load_state()

    def fixes(self, track, n):
        """n in-window fix lines for the track's plan, with real commits."""
        wt = self.worktree(track)
        lines = []
        for i in range(n):
            sha = gitrepo.commit_file_at(wt, f"f{i}.txt", os.urandom(4).hex(), f"c{i}", NOW - DAY)
            lines.append(f"- Task {i + 1} - {sha[:10]} - review: fixes")
        with open(os.path.join(wt, "PLAN.md"), "w") as f:
            f.write("\n".join(lines) + "\n")

    def fails(self, track, n):
        for i in range(n):
            self.quality.record_verify("myapp", 100 + i, track, False, ts=NOW - DAY)

    def sug(self, now=NOW):
        return self.quality.suggestions(self.cfg, self.p, self.st, now)

    def test_two_plus_zero_none(self):
        self.fixes("ui", 2)
        self.assertEqual(self.sug(), [])
        self.assertEqual(self.st["quality_sent"], {})

    def test_two_plus_one_exact_text(self):
        self.fixes("ui", 2)
        self.fails("ui", 1)
        self.assertEqual(self.sug(), [
            "myapp/ui: quality: 2 reviews needed fixes and 1 PR check failed this week; "
            "suggest tracks.ui.model: opus (controller) or tracks.ui.reviewer: opus"])

    def test_three_reviews_plural_and_singular(self):
        self.fixes("ui", 3)
        self.fails("ui", 1)
        self.assertIn("quality: 3 reviews needed fixes and 1 PR check failed this week;", self.sug()[0])
        self.st["quality_sent"].clear()
        self.fixes("ui", 1)
        self.fails("ui", 2)
        self.assertIn("quality: 1 review needed fixes and 3 PR checks failed this week;", self.sug()[0])

    def test_only_one_kind_omits_the_other(self):
        self.fails("ui", 3)
        self.assertIn("quality: 3 PR checks failed this week;", self.sug()[0])

    def test_once_per_seven_days(self):
        self.fixes("ui", 3)
        self.assertEqual(len(self.sug()), 1)
        self.assertEqual(self.st["quality_sent"], {"myapp/ui": NOW})
        self.assertEqual(self.sug(NOW + 60), [])
        self.assertEqual(self.sug(NOW + 7 * DAY - 1), [])

    def test_again_after_eight_days(self):
        self.fixes("ui", 3)
        self.sug()
        later = NOW + 8 * DAY
        self.assertEqual(self.sug(later), [])  # the fixes have left the window
        for i in range(3):
            self.quality.record_verify("myapp", 200 + i, "ui", False, ts=later - DAY)
        self.assertEqual(len(self.sug(later)), 1)
        self.assertEqual(self.st["quality_sent"]["myapp/ui"], later)

    def test_exactly_seven_days_old_entry_allows_again(self):
        self.fixes("ui", 3)
        self.st["quality_sent"]["myapp/ui"] = NOW - 7 * DAY
        self.assertEqual(len(self.sug()), 1)

    def test_controller_already_opus(self):
        self.fixes("api", 3)
        self.assertEqual(self.sug()[0].split("; ", 1)[1], "suggest tracks.api.reviewer: opus")

    def test_reviewer_already_opus(self):
        self.p.tracks["ui"].reviewer_model = "opus"  # controller stays sonnet
        self.fixes("ui", 3)
        self.assertEqual(self.sug()[0].split("; ", 1)[1], "suggest tracks.ui.model: opus (controller)")

    def test_both_already_opus(self):
        self.fails("web", 3)
        self.assertEqual(self.sug(), [
            "myapp/web: quality: 3 PR checks failed this week; already on opus for both, look at the brief instead"])

    def test_tracks_are_independent(self):
        self.fixes("ui", 3)
        self.fixes("db", 3)
        out = self.sug()
        self.assertEqual(sorted(x.split(":")[0] for x in out), ["myapp/db", "myapp/ui"])
        self.assertEqual(sorted(self.st["quality_sent"]), ["myapp/db", "myapp/ui"])

    def test_never_edits_fleet_yaml(self):
        self.fixes("ui", 3)
        with open(self.yaml_path) as f:
            before = f.read()
        mtime = os.stat(self.yaml_path).st_mtime_ns
        self.sug()
        with open(self.yaml_path) as f:
            self.assertEqual(f.read(), before)
        self.assertEqual(os.stat(self.yaml_path).st_mtime_ns, mtime)
