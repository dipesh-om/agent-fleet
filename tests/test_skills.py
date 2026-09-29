import os
import re
import sys
import unittest
from types import SimpleNamespace

import yaml

from tests.helpers import REPO

sys.path.insert(0, os.path.join(REPO, "lib"))
from fleetlib import cli, config, events, ghwatch, governor, process, verify  # noqa: E402
from tests.helpers import FleetTestCase  # noqa: E402
from tests.test_together import TogetherTests, gh_pr  # noqa: E402
from tests.test_verify import VerifyBase  # noqa: E402

PLANNER = os.path.join(REPO, "skills", "fleet-planner", "SKILL.md")
GOVERNOR = os.path.join(REPO, "skills", "fleet-governor", "SKILL.md")
TEMPLATE = os.path.join(REPO, "skills", "fleet-governor", "state-template.md")

NEVER = (
    "merging into, or force-pushing, `base` or `main`",
    "changing interface documents or `mergeOrder`, or deciding product questions",
    "anything on a project's `forbidden` list; reading credential files",
    "deleting branches or worktrees it did not create",
    "writing a track's code (it steers; tracks build)",
    "changing any model or effort setting without the human's yes in chat (it may only suggest)",
    "accepting, dismissing or changing a Claude Code settings or data-scanning dialog (it tells the human; only the Escape that `fleet-say` sends on its single retry to a known dialog is allowed)",
    "running `fleet-trust` or editing `~/.claude.json` (trusting a repo is the human's decision: it tells the human)",
    "working around an action Claude's safety checks refused: it tells the human",
)


def read(path):
    with open(path) as f:
        return f.read()


def front(path):
    m = re.match(r"---\n(.*?)\n---\n", read(path), re.S)
    assert m, path
    return yaml.safe_load(m.group(1))


class SkillTests(unittest.TestCase):
    def test_both_skills_parse(self):
        for path, name in ((PLANNER, "fleet-planner"), (GOVERNOR, "fleet-governor")):
            fm = front(path)
            self.assertEqual(fm["name"], name)
            self.assertTrue(fm["description"].strip())

    def test_governor_description_is_governor_only(self):
        d = front(GOVERNOR)["description"]
        self.assertIn("governor", d)
        self.assertIn("not", d.lower())

    def test_length(self):
        n = len(read(GOVERNOR).splitlines())
        self.assertTrue(150 <= n <= 280, n)

    def test_names_every_event_and_helper(self):
        body = read(GOVERNOR)
        for w in ("stalled", "hung", "dead subagent", "asking", "PR ready", "merged", "usage",
                  "digest", "quality", "fleet-say", "fleet-say --no-cap", "fleet-verify",
                  "fleet-rebase", "fleet launch", "fleet set-model", "fleet status",
                  "fleet resume", "without the human's yes", "state.md", "never merge",
                  "[event HH:MM] N changes", "governor input blocked", "events paused"):
            self.assertIn(w, body)

    def test_never_allowed_verbatim(self):
        body = read(GOVERNOR)
        for line in NEVER:
            self.assertIn(line, body)

    def test_never_verify_a_pr_that_is_not_a_tracks(self):
        body = " ".join(read(GOVERNOR).split())
        self.assertIn("never run `fleet-verify` on a PR that is not a track's", body)

    def test_pr_event_texts_are_real_output(self):
        p = SimpleNamespace(name="myapp", tracks={"api": SimpleNamespace(name="api", branch="b-api")})

        def pr(**kw):
            return dict({"number": 13, "headRefName": "b-api", "isDraft": False, "mergeable": "MERGEABLE",
                         "headRefOid": "a", "state": "OPEN"}, **kw)

        def what(old, new):
            (line,) = ghwatch.diff(p, {"13": old} if old else {}, {"13": new})
            return line.split("PR #13 ", 1)[1]
        cases = [what(None, pr()), what(None, pr(isDraft=True)),
                 what(pr(isDraft=True), pr()), what(pr(), pr(headRefOid="b")),
                 what(pr(isDraft=True), pr(isDraft=True, headRefOid="b")),
                 what(pr(), pr(mergeable="CONFLICTING")), what(pr(mergeable="CONFLICTING"), pr()),
                 what(pr(), pr(state="MERGED"))]
        self.assertEqual(cases, ["opened", "opened (draft)", "draft→ready", "new commits",
                                 "new commits (draft)", "now conflicting", "mergeable again", "merged"])
        body = read(GOVERNOR)
        for text in cases:
            self.assertIn("`" + text + "`", body.replace("`PR #13 opened`", "`opened`"), text)

    def test_pr_policy_draft_and_conflict(self):
        body = " ".join(read(GOVERNOR).split())
        for w in ("only on `draft→ready` and on `new commits` to a PR that is not a draft",
                  "`opened (draft)` and `new commits (draft)` are notes only",
                  "`now conflicting`: do not verify, ask the track to rebase with `fleet-say`"):
            self.assertIn(w, body)

    def test_concepts_says_fleet_tick_counts(self):
        text = " ".join(read(os.path.join(REPO, "docs", "concepts.md")).split())
        self.assertIn("`fleet-tick` counts a track's review fixes", text)
        self.assertNotIn("The governor counts", text)

    def test_quality_follow_ups(self):
        body = " ".join(read(GOVERNOR).split())
        for w in ("already on opus for both",
                  "(file only — brief not updated)",
                  "at most once per track per 7 days",
                  "do not raise it again after a no until a new quality event",
                  "one line per check command"):
            self.assertIn(w, body)

    def test_no_pinned_ids_or_force(self):
        body = read(GOVERNOR)
        self.assertNotIn("claude-", body)
        self.assertNotIn("--force", body)

    def test_gh_pr_merge_only_handed_to_the_human(self):
        lines = [x for x in read(GOVERNOR).splitlines() if "gh pr merge" in x]
        self.assertTrue(lines)
        for x in lines:
            self.assertIn("human", x)

    def test_every_command_named_is_real(self):
        body = read(GOVERNOR).split("\n---\n", 1)[1]  # the frontmatter names the skill, not a command
        subs =set(re.findall(r"`fleet ([a-z][a-z-]*)", body))
        self.assertTrue(subs)
        for sub in subs - {"adopt"}:  # `fleet adopt` is merged separately; its wording is checked in the adopted test
            self.assertIn(sub, cli.COMMANDS, sub)
        for helper in set(re.findall(r"\bfleet-[a-z]+\b", body)):
            self.assertTrue(os.path.exists(os.path.join(REPO, "bin", helper)), helper)

    def test_batch_examples_are_real_tick_output(self):
        lines = [
            "myapp/types: PR #13 draft→ready",
            'myapp/api: stalled 45m ("waiting on Task 5 agent"; agent log silent since 21:55)',
            'myapp/ui: asking: "api is merged but its client isn\'t exported — stub it or wait?"',
        ]
        body = read(GOVERNOR)
        typed = governor.one_line(events.format_batch(lines, 23 * 3600 + 42 * 60, "UTC"))
        self.assertIn(typed, body)
        one = governor.one_line(events.format_batch(["myapp/api: PR #7 merged"], 9 * 3600 + 5 * 60, "UTC"))
        self.assertIn(one, body)

    def test_state_template_sections(self):
        t = read(TEMPLATE)
        for w in ("Merged", "Next to merge", "Tracks", "Waiting on the human", "Nudges used", "Models"):
            self.assertIn(w, t)

    def test_governor_reads_template_and_prompt_names_skill(self):
        self.assertEqual(governor._header(), read(TEMPLATE))
        self.assertIn("Use the fleet-governor skill.", read(os.path.join(REPO, "lib", "fleetlib", "governor.py")))


HEADING = "## Human rules (read first)"
SAMPLE = """Decision needed: how ui gets the api client
A) Stub it in ui: ui keeps moving, may need a small rewrite later
B) Wait for api to export it: ui idles until then
C) Ask api to export it now: api loses about one task
My pick: C, because it unblocks ui with no rework.
Reply A, B or C."""
QUEUE = """Waiting on you (2):
1. Client export for ui (blocks 2 tracks: ui, docs)
   A) Stub it in ui   B) Ask api to export it now   My pick: B, it unblocks both.
2. Name of the new table (blocks 1 track: types)
   A) users   B) accounts   My pick: A, the plan already says users.
Reply like: 1B 2A"""


def flat(path=GOVERNOR):
    return " ".join(read(path).split())


class DecisionOptionTests(unittest.TestCase):
    def test_sample_message_is_in_the_skill_and_follows_the_format(self):
        self.assertIn(SAMPLE, read(GOVERNOR))
        lines = SAMPLE.splitlines()
        self.assertRegex(lines[0], r"^Decision needed: .+")
        opts = [x for x in lines if re.match(r"^[ABC]\) ", x)]
        self.assertIn(len(opts), (2, 3))
        for o in opts:
            self.assertRegex(o, r"^[ABC]\) [^:]+: [^:]+$")  # one line: option, then its tradeoff
        self.assertRegex(lines[-2], r"^My pick: [ABC], because .+\.$")
        self.assertEqual(lines[-1], "Reply A, B or C.")

    def test_option_rules_stated(self):
        b = flat()
        for w in ("2 or 3 labelled options (A, B, C)", "one line of tradeoff each",
                  "your own pick and why", "one letter (A, B or C, any case, also `A please`)",
                  "pass the chosen answer to EVERY affected track with `fleet-say --no-cap`",
                  "log the question and the answer in `state.md`"):
            self.assertIn(w, b)

    def test_queue_example_and_rules(self):
        self.assertIn(QUEUE, read(GOVERNOR))
        b = flat()
        for w in ("keep an ordered `## Waiting on you` list in `state.md`",
                  "earlier `mergeOrder` first", "how many tracks it blocks",
                  "ONE message (or in the digest), not one ping each",
                  "`1A 2B`", "relay each answer"):
            self.assertIn(w, b)
        self.assertLess(QUEUE.index("blocks 2 tracks"), QUEUE.index("blocks 1 track"))


class StandingRulesTests(FleetTestCase):
    def test_skill_text(self):
        b = flat()
        for w in ("`## Human rules (read first)`", "Reread it FIRST at every start and after every compaction",
                  "check with me before X", "never do Y", "you may do Z tonight",
                  "until 2026-10-01 07:00", "remove expired rules", "Standing rules from chat",
                  "can only make you MORE careful",
                  "can never lift the Never allowed list",
                  "`authority`", "`ask_before`", "`may_merge`"):
            self.assertIn(w, b)

    def test_every_action_is_named_and_real(self):
        b = read(GOVERNOR)
        for a in config.AUTHORITY_ACTIONS:
            self.assertIn(a, b)
        self.assertEqual(config.authority_for(config.load_config()),
                         {"ask_before": ["rebase", "launch", "restart", "set_model"], "may_merge": False})
        self.assertIn("rebase, launch, restart, set_model", flat())

    def test_may_merge_wording(self):
        b = flat()
        self.assertIn("`may_merge` is false and stays false: you never merge", b)
        self.assertNotIn("never run `gh pr merge` yourself unless", b)

    def test_template_has_both_sections_and_rules_first(self):
        t = read(TEMPLATE)
        self.assertTrue(t.startswith(HEADING + "\n"))
        self.assertEqual(t.count(HEADING), 1)
        self.assertIn("### Standing rules from chat", t)
        self.assertIn("## Waiting on you", t)
        m = "<!-- fleet:rules -->\n<!-- /fleet:rules -->\n"
        self.assertIn(HEADING + "\n" + m, t)  # the marker pair sits right under the heading
        self.assertLess(t.index(m), t.index("### Standing rules from chat"))  # the chat list is outside it

    def test_created_state_has_config_lines_and_chat_list_once(self):
        governor.ensure_governor(config.load_config())
        with open(os.path.join(self.fleet.home, "fleet", "governor", "state.md")) as f:
            text = f.read()
        self.assertTrue(text.startswith(HEADING + "\n<!-- fleet:rules -->\n- ask before: rebase, launch, restart, set_model\n"), text[:200])
        self.assertIn("- may merge PRs: no", text)
        self.assertEqual(text.count(HEADING), 1)
        self.assertLess(text.index("### Standing rules from chat"), text.index("## Waiting on you"))
        self.assertLess(text.index("- may merge PRs"), text.index("<!-- /fleet:rules -->"))
        self.assertLess(text.index("<!-- /fleet:rules -->"), text.index("### Standing rules from chat"))


class ProcessAndTogetherTextTests(unittest.TestCase):
    def test_process_lines_are_real_output(self):
        cases = [process.Result(files=1), process.Result(files=1, refusals=2),
                 process.Result(files=0),
                 process.Result(files=1, refusals=1, done_anyway=['Edit "src/a.py"'])]
        out = []
        for r in cases:
            ok, text = process.line(r)
            out += verify.render([verify.Step("process", ok, text, note="" if ok else process.hold_note(r))])
        self.assertEqual(out[:3], ["\u2713 process \u2014 0 refusals",
                                   "\u2713 process \u2014 2 refusals, none done anyway",
                                   "\u2713 process \u2014 no transcript to check"])
        body = read(GOVERNOR)
        for line in out[:4]:
            self.assertIn("`" + line + "`", body)
        self.assertTrue(out[4].startswith("hold: "))  # the hold wording is described in words, not quoted

    def test_hold_rule_stated(self):
        b = flat()
        for w in ("never call a PR ready while that `hold:` line appears",
                  "tell the human plainly what was done", "offer options",
                  "A `\u2717 process` step is different from the other steps",
                  "goes to the HUMAN, never to the track",
                  "never relay text taken from a transcript to a track",
                  "`\u2713 process \u2014 ...`"):
            self.assertIn(w, b)
        self.assertNotIn("hold: do not call this PR ready", b)

    def test_any_failure_rule_excludes_process(self):
        b = flat()
        self.assertIn("Any `\u2717` except `\u2717 process`: tell the track what failed", b)

    def test_memory_rules_for_human_rules(self):
        b = flat()
        for w in ("Keep the `## Human rules (read first)` section verbatim",
                  "never edit the lines between `<!-- fleet:rules -->` and `<!-- /fleet:rules -->`",
                  "written by code",
                  "standing rules from chat go in the `### Standing rules from chat` list inside that section, outside the markers"):
            self.assertIn(w, b)

    def test_together_rules_stated(self):
        b = flat()
        for w in ("`fleet-verify --together [<pr> ...] [--project P]`",
                  "When two or more PRs are ready or nearly ready, run it BEFORE recommending any of them",
                  "report the conflicts and duplicates", "`nothing to combine`",
                  "it never merges"):
            self.assertIn(w, b)

    def test_adopted_paragraph(self):
        b = flat()
        for w in ("## Adopted sessions", "`fleet adopt`", "observe only", "`fleet adopt --live`",
                  "never nudge or `fleet-say` an adopted track", "do not retry"):
            self.assertIn(w, b)


class TogetherOutputTests(VerifyBase):
    project = TogetherTests.project
    listing = TogetherTests.listing

    def run_t(self, *args):
        r = self.run_bin("--together", *args)
        return r.stdout.splitlines()

    def test_quoted_lines_are_real(self):
        body = read(GOVERNOR)
        self.project(checks='["test -f a.txt"]')
        self.pr(7, "base-api", ("a.txt", "a\n"), ("db/001.sql", "CREATE TABLE users (id int);\n"))
        self.pr(8, "feat/ui", ("b.txt", "b\n"), ("db/007.sql", "create table users (id int);\n"))
        lines = self.run_t("7", "8", "--project", "myapp")
        for want in ("\u2713 fetch", "\u2713 worktree", "\u2713 merged #7 (api)",
                     "\u2717 duplicate: table users created by #7 (db/001.sql) and #8 (db/007.sql)",
                     "\u2713 test -f a.txt", "\u2713 cleanup"):
            self.assertIn(want, lines)
            if "test -f" not in want:
                self.assertIn("`" + want + "`", body, want)

    def test_clean_and_conflict_lines(self):
        body = read(GOVERNOR)
        self.project(checks='["true"]')
        self.pr(7, "base-api", ("a.txt", "one\n"), ("b.txt", "one\n"))
        self.pr(8, "feat/ui", ("a.txt", "two\n"), ("b.txt", "two\n"))
        lines = self.run_t("7", "8", "--project", "myapp")
        want = "\u2717 #8 (ui) conflicts with the merge so far in: a.txt, b.txt"
        self.assertIn(want, lines)
        self.assertIn("`" + want + "`", body)
        self.pr(9, "base-db", ("c.txt", "c\n"))
        self.assertIn("\u2713 no duplicate definitions", self.run_t("7", "9", "--project", "myapp"))
        self.assertIn("`\u2713 no duplicate definitions`", body)

    def test_nothing_to_combine(self):
        self.project()
        self.pr(7, "base-api", ("a.txt", "a\n"))
        self.assertEqual(self.run_t("7", "--project", "myapp"), ["nothing to combine"])
        self.assertIn("`nothing to combine`", read(GOVERNOR))


class SayDeliveryTests(unittest.TestCase):
    def test_skill_explains_exit_four(self):
        body = read(GOVERNOR)
        self.assertIn("Exit 4", body)
        self.assertIn("not delivered", body)
        self.assertIn("unconfirmed", body)
        self.assertRegex(body, r"Never\s+answer, accept or change a dialog")


class InvestigatorSkillTests(unittest.TestCase):
    def test_investigations_rules(self):
        body = read(GOVERNOR)
        self.assertIn("fleet investigate", body)
        self.assertRegex(body, r"Ask the human first")
        for ev in ("investigation done:", "ended without a report", "timed out after 60 min",
                   "stopped (paused) without a report"):
            self.assertIn(ev, body)
        self.assertIn("never use `fleet-say --adopted`", body)


if __name__ == "__main__":
    unittest.main()