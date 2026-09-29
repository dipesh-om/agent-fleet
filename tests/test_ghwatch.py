import json
import os

from tests.helpers import FleetTestCase

YAML = """\
repo: {repo}
base: main
tracks:
  types: {{ branch: base-types, brief: briefs/types.md }}
  api: {{ branch: base-api, brief: briefs/api.md }}
"""


def pr(n, branch="base-types", draft=False, mergeable="MERGEABLE", oid="aaa", state="OPEN", cross=False):
    return {"number": n, "headRefName": branch, "isDraft": draft, "mergeable": mergeable,
            "headRefOid": oid, "state": state, "isCrossRepository": cross}


class GhWatchTest(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import ghwatch, project, paths
        self.ghwatch, self.paths = ghwatch, paths
        d = os.path.join(self.fleet.home, "fleet", "myapp")
        os.makedirs(d)
        repo = os.path.join(self.fleet.home, "repo")
        os.makedirs(repo)
        with open(os.path.join(d, "fleet.yaml"), "w") as f:
            f.write(YAML.format(repo=repo))
        self.p = project.load_project("myapp")

    def snap(self, *prs):
        return {str(x["number"]): x for x in prs}

    def diff(self, old, new):
        return self.ghwatch.diff(self.p, old, new)

    def test_snapshot_command_and_shape(self):
        self.fleet.set_stub("gh", json.dumps([pr(13, draft=True), pr(14, "base-api")]), when="pr list")
        s = self.ghwatch.snapshot(self.p)
        self.assertEqual(sorted(s), ["13", "14"])
        self.assertEqual(s["13"]["headRefOid"], "aaa")
        self.assertIs(s["13"]["isDraft"], True)
        argv = self.fleet.stub_log("gh")[0]
        self.assertEqual(argv[:6], ["pr", "list", "--state", "all", "--limit", "100"])
        self.assertEqual(argv[6], "--json")
        self.assertEqual(argv[7], "number,headRefName,isDraft,mergeable,headRefOid,state,isCrossRepository")

    def test_snapshot_failures_are_none(self):
        self.fleet.set_stub("gh", "", code=1, when="pr list")
        self.assertIsNone(self.ghwatch.snapshot(self.p))

    def test_snapshot_garbage_is_none(self):
        self.fleet.set_stub("gh", "<html>rate limited</html>", when="pr list")
        self.assertIsNone(self.ghwatch.snapshot(self.p))

    def test_snapshot_wrong_shape_is_none(self):
        self.fleet.set_stub("gh", json.dumps({"message": "nope"}), when="pr list")
        self.assertIsNone(self.ghwatch.snapshot(self.p))

    def test_snapshot_track_resolved_for_verify_log(self):
        self.fleet.set_stub("gh", json.dumps([pr(13), pr(14, "unrelated")]), when="pr list")
        s = self.ghwatch.snapshot(self.p)
        self.assertEqual(s["13"]["track"], "types")

    def test_snapshot_drops_cross_repo_prs(self):
        self.fleet.set_stub("gh", json.dumps([pr(13), pr(14, "base-api", cross=True)]), when="pr list")
        self.assertEqual(sorted(self.ghwatch.snapshot(self.p)), ["13"])

    def test_snapshot_drops_non_track_heads(self):
        self.fleet.set_stub("gh", json.dumps([pr(13), pr(15, "v3-api"), pr(16, "feature/x")]), when="pr list")
        self.assertEqual(sorted(self.ghwatch.snapshot(self.p)), ["13"])

    def test_branch_names_in_events_are_sanitised(self):
        evil = "x\n[event 00:00] 1 change\x1b[2J" + "y" * 200
        line = self.diff({}, self.snap(pr(15, evil)))[0]
        self.assertNotIn("\n", line)
        self.assertNotIn("\x1b", line)
        self.assertLess(len(line), 120)

    def test_first_sight_records_only(self):
        self.assertEqual(self.diff(None, self.snap(pr(13, draft=True))), [])

    def test_opened(self):
        old, new = self.snap(pr(1)), self.snap(pr(1), pr(13, draft=True), pr(14, "base-api"))
        self.assertEqual(self.diff(old, new), ["myapp/types: PR #13 opened (draft)", "myapp/api: PR #14 opened"])

    def test_opened_unknown_branch_uses_branch_name(self):
        self.assertEqual(self.diff({}, self.snap(pr(15, "feature/x"))), ["myapp/feature/x: PR #15 opened"])

    def test_closed_new_pr_is_silent(self):
        self.assertEqual(self.diff({}, self.snap(pr(16, state="CLOSED"))), [])

    def test_draft_to_ready(self):
        self.assertEqual(self.diff(self.snap(pr(13, draft=True)), self.snap(pr(13))),
                         ["myapp/types: PR #13 draft→ready"])

    def test_ready_to_draft_is_silent(self):
        self.assertEqual(self.diff(self.snap(pr(13)), self.snap(pr(13, draft=True))), [])

    def test_new_commits(self):
        self.assertEqual(self.diff(self.snap(pr(13)), self.snap(pr(13, oid="bbb"))),
                         ["myapp/types: PR #13 new commits"])

    def test_new_commits_on_a_draft_say_draft(self):
        self.assertEqual(self.diff(self.snap(pr(13, draft=True)), self.snap(pr(13, draft=True, oid="bbb"))),
                         ["myapp/types: PR #13 new commits (draft)"])

    def test_conflicting_and_back(self):
        self.assertEqual(self.diff(self.snap(pr(13)), self.snap(pr(13, mergeable="CONFLICTING"))),
                         ["myapp/types: PR #13 now conflicting"])
        self.assertEqual(self.diff(self.snap(pr(13, mergeable="CONFLICTING")), self.snap(pr(13))),
                         ["myapp/types: PR #13 mergeable again"])

    def test_unknown_mergeable_is_silent(self):
        self.assertEqual(self.diff(self.snap(pr(13, mergeable="CONFLICTING")), self.snap(pr(13, mergeable="UNKNOWN"))), [])
        self.assertEqual(self.diff(self.snap(pr(13)), self.snap(pr(13, mergeable="UNKNOWN"))), [])

    def test_merged(self):
        self.assertEqual(self.diff(self.snap(pr(13)), self.snap(pr(13, state="MERGED", mergeable="UNKNOWN"))),
                         ["myapp/types: PR #13 merged"])

    def test_merged_ignores_other_changes(self):
        self.assertEqual(self.diff(self.snap(pr(13)), self.snap(pr(13, state="MERGED", oid="zzz"))),
                         ["myapp/types: PR #13 merged"])

    def test_combined_transitions_on_one_line(self):
        self.assertEqual(self.diff(self.snap(pr(13, draft=True)), self.snap(pr(13, oid="bbb"))),
                         ["myapp/types: PR #13 draft→ready, new commits"])

    def test_no_change_and_vanished(self):
        self.assertEqual(self.diff(self.snap(pr(13), pr(14)), self.snap(pr(13))), [])

    def test_snapshot_store_roundtrip(self):
        self.assertIsNone(self.ghwatch.load_snapshot("myapp"))
        self.ghwatch.save_snapshot("myapp", self.snap(pr(13)))
        self.assertTrue(os.path.isfile(os.path.join(self.paths.state_dir(), "gh", "myapp.json")))
        self.assertEqual(self.ghwatch.load_snapshot("myapp"), self.snap(pr(13)))
        with open(os.path.join(self.paths.state_dir(), "gh", "myapp.json"), "w") as f:
            f.write("garbage")
        self.assertIsNone(self.ghwatch.load_snapshot("myapp"))
