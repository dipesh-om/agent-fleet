"""fleet-verify --together: merge several PRs in order in a throwaway worktree, report duplicates, run checks."""
import json
import os

from tests.gitrepo import git
from tests.test_verify import VerifyBase

YAML = """\
repo: {repo}
base: base
checks: {checks}
mergeOrder: {order}
tracks:
  api: {{ branch: base-api, brief: briefs/api.md }}
  ui: {{ branch: feat/ui, brief: briefs/ui.md }}
  db: {{ branch: base-db, brief: briefs/db.md }}
"""
BOTH = '["test -f a.txt && test -f b.txt"]'


def gh_pr(n, branch, draft=False, fork=False, state="OPEN"):
    return {"number": n, "headRefName": branch, "isDraft": draft, "mergeable": "MERGEABLE",
            "headRefOid": "0" * 40, "state": state, "isCrossRepository": fork}


class TogetherBase(VerifyBase):
    def project(self, checks=BOTH, order="[api, ui, db]", name="myapp"):
        d = os.path.join(self.fleet.home, "fleet", name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "fleet.yaml"), "w") as f:
            f.write(YAML.format(repo=self.repo, checks=checks, order=order))

    def listing(self, *prs):
        self.fleet.set_stub("gh", json.dumps(list(prs)))

    def two(self):
        self.pr(7, "base-api", ("a.txt", "a\n"))
        self.pr(8, "feat/ui", ("b.txt", "b\n"))

    def together(self, *args, code=None):
        before = git(self.repo, "for-each-ref").stdout
        r = self.run_bin("--together", *args)
        self.assertEqual(git(self.repo, "for-each-ref").stdout, before, "main repo refs must not move")
        if code is not None:
            self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        self.assertEqual(self.records(), [], "a combined run is not a per-track record")
        return r


class TogetherTests(TogetherBase):
    def test_two_clean_prs(self):
        self.project()
        self.two()
        self.listing(gh_pr(7, "base-api"), gh_pr(8, "feat/ui"))
        r = self.together("--project", "myapp", code=0)
        lines = r.stdout.splitlines()
        self.assertIn("✓ merged #7 (api)", lines)
        self.assertIn("✓ merged #8 (ui)", lines)
        self.assertLess(lines.index("✓ merged #7 (api)"), lines.index("✓ merged #8 (ui)"))
        self.assertIn("✓ test -f a.txt && test -f b.txt", lines)
        self.assertIn("✓ no duplicate definitions", lines)
        self.assertNotIn("✗", r.stdout)

    def test_explicit_numbers_need_no_gh(self):
        self.project()
        self.two()
        self.fleet.set_stub("gh", "", code=1)
        r = self.together("8", "7", "--project", "myapp", code=0)
        self.assertIn("✓ merged #7 (api)", r.stdout)

    def test_conflict_stops_and_names_files(self):
        marker = os.path.join(self.fleet.home, "ran")
        self.project(checks=f'["touch {marker}"]')
        self.pr(7, "base-api", ("shared.txt", "one\n"))
        self.pr(8, "feat/ui", ("shared.txt", "two\n"), ("z.txt", "z\n"))
        self.pr(9, "base-db", ("c.txt", "c\n"))
        r = self.together("7", "8", "9", "--project", "myapp", code=1)
        lines = r.stdout.splitlines()
        self.assertIn("✓ merged #7 (api)", lines)
        self.assertIn("✗ #8 (ui) conflicts with the merge so far in: shared.txt", lines)
        self.assertNotIn("#9", r.stdout, "stops at the first conflict")
        self.assertFalse(os.path.exists(marker), "checks must not run on a conflicted merge")

    def test_duplicate_create_table(self):
        self.project(checks='["true"]')
        self.pr(7, "base-api", ("db/001.sql", "CREATE TABLE users (id int);\n"))
        self.pr(8, "feat/ui", ("db/007.sql", 'create table if not exists "Users" (id int);\n'))
        r = self.together("7", "8", "--project", "myapp", code=1)
        self.assertIn("✗ duplicate: table users created by #7 (db/001.sql) and #8 (db/007.sql)", r.stdout)
        self.assertIn("✓ merged #8 (ui)", r.stdout)

    def test_duplicate_index_and_view_variants(self):
        self.project(checks='["true"]')
        self.pr(7, "base-api", ("a.sql", "CREATE UNIQUE INDEX idx_a ON t (a);\nCREATE VIEW v1 AS select 1;\n"))
        self.pr(8, "feat/ui", ("b.sql", "create index if not exists `IDX_A` on t (a);\n"
                                        "CREATE VIEW public.v1 AS select 2;\n"))
        r = self.together("7", "8", "--project", "myapp", code=1)
        self.assertIn("✗ duplicate: index idx_a created by #7 (a.sql) and #8 (b.sql)", r.stdout)
        self.assertIn("✗ duplicate: view v1 created by #7 (a.sql) and #8 (b.sql)", r.stdout,
                      "the default schema is the same name")

    def test_different_names_are_not_duplicates(self):
        self.project(checks='["true"]')
        self.pr(7, "base-api", ("a.sql", "CREATE TABLE users (id int);\n"))
        self.pr(8, "feat/ui", ("b.sql", "CREATE TABLE users_audit (id int);\n"))
        self.together("7", "8", "--project", "myapp", code=0)

    def test_comment_is_not_a_definition(self):
        self.project(checks='["true"]')
        self.pr(7, "base-api", ("a.sql", "CREATE TABLE users (id int);\n"))
        self.pr(8, "feat/ui", ("b.sql", "-- CREATE TABLE users was here\n"))
        self.together("7", "8", "--project", "myapp", code=0)

    def test_same_path_added_by_two_prs(self):
        self.project(checks='["true"]')
        self.pr(7, "base-api", ("same.txt", "x\n"))
        self.pr(8, "feat/ui", ("same.txt", "x\n"))
        r = self.together("7", "8", "--project", "myapp", code=1)
        self.assertIn("✗ duplicate: path same.txt added by #7 and #8", r.stdout)

    def test_non_track_head_refused(self):
        marker = os.path.join(self.fleet.home, "ran")
        self.project(checks=f'["touch {marker}"]')
        self.pr(7, "base-api", ("a.txt", "a\n"))
        self.pr(9, "stranger", ("s.txt", "s\n"))
        r = self.together("7", "9", "--project", "myapp", code=1)
        self.assertIn("not a track", r.stderr)
        self.assertFalse(os.path.exists(marker))

    def test_fork_head_refused(self):
        self.project()
        self.two()
        git(self.g.origin, "branch", "-q", "-D", "feat/ui")  # only refs/pull/8/head is left, as for a fork
        r = self.together("7", "8", "--project", "myapp", code=1)
        self.assertIn("not a track", r.stderr)

    def test_unknown_pr(self):
        self.project()
        self.two()
        r = self.together("7", "99", "--project", "myapp", code=1)
        self.assertIn("PR not found: #99", r.stderr)

    def test_listing_skips_drafts_forks_closed_and_strangers(self):
        self.project()
        self.two()
        self.pr(9, "base-db", ("d.txt", "d\n"))
        self.pr(10, "stranger", ("s.txt", "s\n"))
        self.listing(gh_pr(7, "base-api"), gh_pr(8, "feat/ui"), gh_pr(9, "base-db", draft=True),
                     gh_pr(10, "stranger"), gh_pr(11, "base-db", fork=True), gh_pr(12, "base-db", state="MERGED"))
        r = self.together("--project", "myapp", code=0)
        self.assertEqual([l for l in r.stdout.splitlines() if l.startswith("✓ merged")],
                         ["✓ merged #7 (api)", "✓ merged #8 (ui)"])

    def test_merge_order_beats_pr_numbers(self):
        self.project(order="[ui, api, db]")
        self.pr(3, "base-api", ("a.txt", "a\n"))  # the lower number, but ui is first in mergeOrder
        self.pr(8, "feat/ui", ("b.txt", "b\n"))
        r = self.together("3", "8", "--project", "myapp", code=0)
        self.assertEqual([l for l in r.stdout.splitlines() if l.startswith("✓ merged")],
                         ["✓ merged #8 (ui)", "✓ merged #3 (api)"])

    def test_tracks_missing_from_merge_order_go_last_by_number(self):
        self.project(order="[ui]")
        self.pr(5, "base-db", ("d.txt", "d\n"))
        self.pr(4, "base-api", ("a.txt", "a\n"))
        self.pr(8, "feat/ui", ("b.txt", "b\n"))
        r = self.together("4", "5", "8", "--project", "myapp", code=0)
        self.assertEqual([l for l in r.stdout.splitlines() if l.startswith("✓ merged")],
                         ["✓ merged #8 (ui)", "✓ merged #4 (api)", "✓ merged #5 (db)"])

    def test_fewer_than_two(self):
        self.project()
        self.two()
        self.listing(gh_pr(7, "base-api"))
        r = self.together("--project", "myapp", code=0)
        self.assertEqual(r.stdout.strip(), "nothing to combine")
        r = self.together("7", "--project", "myapp", code=0)
        self.assertEqual(r.stdout.strip(), "nothing to combine")

    def test_failing_check_fails(self):
        self.project(checks='["test -f nope.txt"]')
        self.two()
        r = self.together("7", "8", "--project", "myapp", code=1)
        self.assertIn("✗ test -f nope.txt", r.stdout)

    def test_no_checks_fails(self):
        self.project(checks="[]")
        self.two()
        r = self.together("7", "8", "--project", "myapp", code=1)
        self.assertIn("✗ checks — none configured", r.stdout)

    def test_secret_in_combined_diff_fails_without_echo(self):
        key = "AK" + "IA" + "ABCDEFGHIJKLMNOP"
        self.project(checks='["true"]')
        self.pr(7, "base-api", ("a.txt", "a\n"))
        self.pr(8, "feat/ui", ("b.txt", f"k = {key}\n"))
        r = self.together("7", "8", "--project", "myapp", code=1)
        self.assertIn("✗ secrets", r.stdout)
        self.assertNotIn(key, r.stdout + r.stderr)

    def test_no_project_and_no_prs_is_a_usage_error(self):
        self.project()
        self.two()
        r = self.fleet.run(["fleet-verify", "--together"])
        self.assertEqual(r.returncode, 1)

    def test_infers_project_from_explicit_prs(self):
        self.project()
        self.two()
        r = self.together("7", "8", code=0)
        self.assertIn("✓ merged #8 (ui)", r.stdout)

    def test_track_flag_not_allowed(self):
        self.project()
        r = self.fleet.run(["fleet-verify", "--together", "7", "8", "--track", "api"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("--track", r.stderr)


class TogetherFixTests(TogetherBase):
    """Review fixes: same-file duplicates, migration numbers, hunk parsing, timeouts, redaction."""

    def test_same_file_different_hunks(self):
        self.project(checks='["true"]')
        base = "-- schema\n" + "".join(f"-- filler {i}\n" for i in range(30)) + "-- end\n"
        self.advance_base("db/schema.sql", base)
        top = base.replace("-- schema\n", "-- schema\nCREATE TABLE users (id int);\n")
        bottom = base.replace("-- end\n", "CREATE TABLE users (id int, n int);\n-- end\n")
        self.pr(7, "base-api", ("db/schema.sql", top))
        self.pr(8, "feat/ui", ("db/schema.sql", bottom))
        r = self.together("7", "8", "--project", "myapp", code=1)
        self.assertIn("✗ duplicate: table users created by #7 (db/schema.sql) and #8 (db/schema.sql)", r.stdout)

    def test_same_migration_number_in_one_directory(self):
        self.project(checks='["true"]')
        self.pr(7, "base-api", ("db/007_users.sql", "select 1;\n"))
        self.pr(8, "feat/ui", ("db/7_orders.sql", "select 2;\n"), ("db/007-audit.sql", "select 3;\n"))
        r = self.together("7", "8", "--project", "myapp", code=1)
        self.assertIn("✗ duplicate: migration number 007 in db/", r.stdout)

    def test_same_number_in_different_directories_is_fine(self):
        self.project(checks='["true"]')
        self.pr(7, "base-api", ("api/007_users.sql", "select 1;\n"))
        self.pr(8, "feat/ui", ("ui/007_orders.sql", "select 2;\n"))
        self.together("7", "8", "--project", "myapp", code=0)

    def test_content_that_looks_like_a_diff_header_is_content(self):
        self.project(checks='["true"]')
        self.pr(7, "base-api", ("notes.md", "++ b/db/002.sql\nCREATE TABLE things (id int);\n"))
        self.pr(8, "feat/ui", ("db/009.sql", "CREATE TABLE things (id int);\n"))
        r = self.together("7", "8", "--project", "myapp", code=1)
        self.assertIn("created by #7 (notes.md) and #8 (db/009.sql)", r.stdout)

    def test_rails_and_alembic_patterns(self):
        self.project(checks='["true"]')
        self.pr(7, "base-api", ("db/migrate/a.rb", "  create_table :orders do |t|\n"))
        self.pr(8, "feat/ui", ("versions/b.py", '    op.create_table("Orders",\n'))
        r = self.together("7", "8", "--project", "myapp", code=1)
        self.assertIn("✗ duplicate: table orders created by #7 (db/migrate/a.rb) and #8 (versions/b.py)", r.stdout)

    def test_duplicate_scan_timeout_is_a_failure(self):
        import subprocess
        from unittest import mock
        from fleetlib import verify
        p = self.load()
        self.two()
        chosen = verify.together_prs(p, [7, 8])
        with mock.patch("fleetlib.verify._diff", side_effect=subprocess.TimeoutExpired("git", 1)):
            steps = verify.together(p, chosen)
        self.assertIn(("could not scan for duplicates (timed out)", False), [(s.name, s.ok) for s in steps])

    def test_merge_error_text_is_redacted(self):
        import subprocess
        from unittest import mock
        from fleetlib import verify
        key = "AK" + "IA" + "ABCDEFGHIJKLMNOP"
        p = self.load()
        self.two()
        chosen = verify.together_prs(p, [7, 8])
        real = verify._git

        def fake(cwd, *args, **kw):
            if args[:1] == ("merge",) and "--abort" not in args:
                return subprocess.CompletedProcess(args, 1, "", f"fatal: bad {key}")
            return real(cwd, *args, **kw)
        with mock.patch("fleetlib.verify._git", side_effect=fake):
            steps = verify.together(p, chosen)
        text = "\n".join(verify.render(steps))
        self.assertIn("could not be merged", text)
        self.assertNotIn(key, text)

    def load(self):
        from fleetlib import config, project
        self.project()
        return project.load_project("myapp", config.load_config())

    def test_create_or_replace_is_not_a_duplicate(self):
        self.project(checks='["true"]')
        self.pr(7, "base-api", ("a.sql", "CREATE OR REPLACE VIEW v1 AS select 1;\n"))
        self.pr(8, "feat/ui", ("b.sql", "create or replace view v1 as select 2;\n"))
        self.together("7", "8", "--project", "myapp", code=0)

    def test_numbered_non_migrations_are_not_clashes(self):
        self.project(checks='["true"]')
        self.pr(7, "base-api", ("assets/01_a.png", "a\n"), ("db/02_a.png", "a\n"), ("docs/03_intro.md", "a\n"))
        self.pr(8, "feat/ui", ("assets/01_b.png", "b\n"), ("db/02_b.png", "b\n"), ("docs/03_more.md", "b\n"))
        self.together("7", "8", "--project", "myapp", code=0)

    def test_migration_folders_and_extensions(self):
        self.project(checks='["true"]')
        self.pr(7, "base-api", ("app/migrations/0002_x.py", "a = 1\n"), ("alembic/versions/12_a.py", "a = 1\n"))
        self.pr(8, "feat/ui", ("app/migrations/0002_y.py", "b = 1\n"), ("alembic/versions/12_b.py", "b = 1\n"))
        r = self.together("7", "8", "--project", "myapp", code=1)
        self.assertIn("✗ duplicate: migration number 0002 in app/migrations/", r.stdout)
        self.assertIn("✗ duplicate: migration number 12 in alembic/versions/", r.stdout)

    def test_duplicate_line_is_redacted_before_it_is_capped(self):
        key = "AK" + "IA" + "ABCDEFGHIJKLMNOP"
        self.project(checks='["true"]')
        name = "x" * 70 + "-" + key
        self.pr(7, "base-api", (name + ".txt", "a\n"))
        self.pr(8, "feat/ui", (name + ".txt", "a\n"))
        r = self.together("7", "8", "--project", "myapp", code=1)
        self.assertNotIn("AKIAABC", r.stdout)
