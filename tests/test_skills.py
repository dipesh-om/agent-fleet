import os
import re
import sys
import unittest
from types import SimpleNamespace

import yaml

from tests.helpers import REPO

sys.path.insert(0, os.path.join(REPO, "lib"))
from fleetlib import cli, events, ghwatch, governor  # noqa: E402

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
        self.assertTrue(150 <= n <= 260, n)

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
        for sub in subs:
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


class SayDeliveryTests(unittest.TestCase):
    def test_skill_explains_exit_four(self):
        body = read(GOVERNOR)
        self.assertIn("Exit 4", body)
        self.assertIn("not delivered", body)
        self.assertIn("unconfirmed", body)
        self.assertRegex(body, r"Never\s+answer, accept or change a dialog")


if __name__ == "__main__":
    unittest.main()