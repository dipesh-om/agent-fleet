import json
import os
from unittest import mock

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
        ages = {"NEW1": 1 * DAY, "NEW2": 6 * DAY, "PASS": 1 * DAY, "OLD": 8 * DAY, "OLD2": 9 * DAY,
                "OLD3": 10 * DAY, "NEW4": 3 * DAY, "NEW5": 1 * DAY, "NEW6": 1 * DAY,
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
        # Tasks 1, 2, 6 (one sha), 8 (last sha new), 10 (last sha unknown, earlier one new), 11 (two new shas);
        # not: passed, old, unknown sha, non-ledger line, 9 and 12 (every resolvable sha old)
        self.assertEqual(self.quality.ledger_fixes(self.p, self.p.tracks["ui"], NOW), 6)

    def test_window_edge_is_inclusive(self):
        wt = self.worktree("ui")
        self.make(wt, boundary_age=7 * DAY)
        self.assertEqual(self.quality.ledger_fixes(self.p, self.p.tracks["ui"], NOW), 6)
        self.assertEqual(self.quality.ledger_fixes(self.p, self.p.tracks["ui"], NOW + 1), 5)

    def test_days_parameter(self):
        wt = self.worktree("ui")
        self.make(wt)
        self.assertEqual(self.quality.ledger_fixes(self.p, self.p.tracks["ui"], NOW, days=2), 4)

    def test_multi_sha_lines(self):
        wt = self.worktree("ui")
        new = gitrepo.commit_file_at(wt, "n.txt", "n", "n", NOW - DAY)
        old = gitrepo.commit_file_at(wt, "o.txt", "o", "o", NOW - 9 * DAY)
        cases = [
            (f"- Task 5 - {old[:7]}, {new[:7]} - review: fixes - several-projects scoping error, x", 1),
            (f"- Task 5 - {new[:7]}, {old[:7]} - review: fixes", 0),  # dated by the last sha
            (f"- Task 5 - {old[:7]}, {old[:9]}, {new[:40]} - review: fixes", 1),  # three shas
            (f"- Task 5 - {old[:7]}, {old[:9]}, {old[:12]} - review: fixes", 0),
            (f"- Task 5 - {new[:7]},{old[:7]} - review: passed", 0),
            (f"- Task 5 - {new[:7]}, deadbee - review: fixes", 1),  # last unknown: fall back
            ("- Task 5 - deadbee, cafebab - review: fixes", 0),
        ]
        for line, want in cases:
            with open(os.path.join(wt, "PLAN.md"), "w") as f:
                f.write(line + "\n")
            self.assertEqual(self.quality.ledger_fixes(self.p, self.p.tracks["ui"], NOW), want, line)

    def test_shared_plan_counts_only_this_tracks_lines(self):
        root = os.path.join(self.fleet.home, "shared")
        g = gitrepo.GitRepo(root, base="main")
        lines = []
        for i in range(3):  # track A's fixes, already merged into base
            sha = gitrepo.commit_file_at(g.clone, f"a{i}.txt", str(i), f"a{i}", NOW - DAY)
            lines.append(f"- Task {i + 1} - {sha[:10]} - review: fixes - a")
        gitrepo.commit_file_at(g.clone, "PLAN.md", "\n".join(lines) + "\n", "plan", NOW - DAY)
        gitrepo.git(g.clone, "push", "-q", "origin", "main")
        for name in ("ui", "api"):
            wt = project_worktree(self.p, name)
            gitrepo.git(root, "clone", "-q", g.origin, wt)
            gitrepo.git(wt, "checkout", "-q", "-b", "base-" + name)
        ui, api = project_worktree(self.p, "ui"), project_worktree(self.p, "api")
        sha = gitrepo.commit_file_at(ui, "u.txt", "u", "u", NOW - DAY)
        with open(os.path.join(ui, "PLAN.md"), "a") as f:
            f.write(f"- Task 4 - {sha[:10]} - review: fixes - mine\n")
        gitrepo.git(ui, "commit", "-q", "-am", "ledger")
        with open(os.path.join(ui, "PLAN.md"), "a") as f:  # not committed yet: still this track's
            f.write(f"- Task 5 - {sha[:10]} - review: fixes - mine too\n")
        self.assertEqual(self.quality.ledger_fixes(self.p, self.p.tracks["ui"], NOW), 2)
        self.assertEqual(self.quality.ledger_fixes(self.p, self.p.tracks["api"], NOW), 0)

    def test_plan_file_is_public_and_worktree_based(self):
        from fleetlib import status
        wt = self.worktree("ui")
        self.assertEqual(status.plan_file(self.p, self.p.tracks["ui"]), os.path.join(wt, "PLAN.md"))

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

    def test_old_records_pruned_on_append(self):
        q = self.quality
        q.record_verify("myapp", 1, "ui", False, ts=NOW - 40 * DAY)
        q.record_verify("myapp", 2, "ui", False, ts=NOW - 29 * DAY)
        q.record_verify("myapp", 3, "ui", False, ts=NOW)  # 31 days after #1 is gone; #2 is 29 days old
        with open(os.path.join(self.paths.state_dir(), "verify.jsonl")) as f:
            self.assertEqual([json.loads(x)["pr"] for x in f.read().splitlines()], [2, 3])
        q.record_verify("myapp", 4, "ui", False, ts=NOW + 30 * DAY)  # exactly 30 days: kept
        with open(os.path.join(self.paths.state_dir(), "verify.jsonl")) as f:
            self.assertEqual([json.loads(x)["pr"] for x in f.read().splitlines()], [3, 4])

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

    def test_skips_git_work_inside_the_seven_days(self):
        self.st["quality_sent"]["myapp/ui"] = NOW - DAY
        def boom(*a, **k):
            raise AssertionError("ledger_fixes called for a track still inside its 7 days")
        for name in ("api", "web", "db"):
            self.st["quality_sent"]["myapp/" + name] = NOW - DAY
        with mock.patch.object(self.quality, "ledger_fixes", boom), \
                mock.patch.object(self.quality, "verify_failures", boom):
            self.assertEqual(self.sug(), [])

    def test_never_edits_fleet_yaml(self):
        self.fixes("ui", 3)
        with open(self.yaml_path) as f:
            before = f.read()
        mtime = os.stat(self.yaml_path).st_mtime_ns
        self.sug()
        with open(self.yaml_path) as f:
            self.assertEqual(f.read(), before)
        self.assertEqual(os.stat(self.yaml_path).st_mtime_ns, mtime)


class LongLedgerTest(QualityBase):
    def test_review_fixes_from_a_realistic_ledger(self):
        wt = self.worktree("ui")
        sha = gitrepo.commit_file_at(wt, "a.txt", "a", "a", NOW - DAY)
        with open(os.path.join(REPO, "tests", "fixtures", "ledger_long.md")) as f:
            text = f.read().replace("@SHA@", sha[:12])
        with open(os.path.join(wt, "PLAN.md"), "w") as f:
            f.write(text)
        # 8 fixes lines carry a sha (any of - : en/em dash); "see next commit" lines cannot be dated
        self.assertEqual(self.quality.ledger_fixes(self.p, self.p.tracks["ui"], NOW), 8)

    def test_letter_ids_and_separators(self):
        m = self.quality.LEDGER_RE.match
        for sep in ("-", "–", "—", ":"):
            self.assertTrue(m(f"- Task 12a {sep} abc1234 {sep} review: fixes {sep} x"), sep)
        self.assertFalse(m("- Task 12a - abc1234 - review: clean"))
