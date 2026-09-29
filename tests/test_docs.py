import glob
import os
import re
import sys
import unittest

from tests.helpers import REPO

sys.path.insert(0, os.path.join(REPO, "lib"))
from fleetlib import config  # noqa: E402

LEARN = "docs/learn/track-roles-and-models.html"
SPEC = os.path.join(REPO, "docs/specs/2026-09-29-agent-fleet-design.md")


def read(rel):
    with open(os.path.join(REPO, rel), encoding="utf-8") as f:
        return f.read()


def md_files():
    return ["README.md"] + sorted("docs/" + os.path.basename(p) for p in glob.glob(os.path.join(REPO, "docs", "*.md")))


def models_line(text):
    lines = re.findall(r"^\s*models:.*\}", text, re.M)
    return lines


def flat_models(text):
    """The role -> alias pairs of the first top-level `models:` block, whitespace-insensitive."""
    m = re.search(r"^models:\s*\{(.*?)\}", text, re.M | re.S)
    assert m, "no models: block"
    return dict(re.findall(r"(\w+):\s*(\w+)", m.group(1)))


def spec_commands():
    with open(SPEC, encoding="utf-8") as f:
        text = f.read()
    sec = text.split("## Commands", 1)[1].split("\n## ", 1)[0]
    names = []
    for row in re.findall(r"^\| `fleet ([^`]*)`", sec, re.M):
        for part in re.split(r"\s*/\s*", re.split(r"[<\[]", row)[0]):
            part = part.strip()
            if part:
                names.append(part.split()[-1])
    return names


class DocsTests(unittest.TestCase):
    def test_concepts_topics(self):
        t = read("docs/concepts.md")
        for w in ("models", "sonnet", "opus", "reviewer", "defaults.models", "effort", "set-model"):
            self.assertIn(w, t)

    def test_investigate_documented(self):
        for path in ("README.md", "docs/specs/2026-09-29-agent-fleet-design.md"):
            self.assertRegex(read(path), r"\|\s*`fleet investigate")
        t = read("docs/concepts.md")
        for w in ("The investigator", "models.investigator", "reports/", "read-only", "one at a time",
                  "ask_before", "investigate", "throwaway", "## Summary", "plan mode",
                  "always asks", "Human rules", ".fleet-report.md", "older than 5 minutes",
                  "not a wall", "not access to the fleet server"):
            self.assertIn(w, t)
        self.assertNotIn("makes that a standing rule", t)
        self.assertNotIn("Read-only is NOT ENFORCED", t)
        for path in ("docs/concepts.md", "README.md", "docs/specs/2026-09-29-agent-fleet-design.md",
                     "skills/fleet-governor/SKILL.md"):
            for phrase in ("read-only (enforced by plan mode)", "--run-tests",
                           "may run tests in a throwaway clone; asked not to edit the real repo (not enforced)",
                           "not a sandbox"):
                self.assertIn(phrase, read(path), (path, phrase))
        c = read("docs/concepts.md")
        for phrase in ("--disallowedTools", "hooks", "MCP", "remote control", "~/.netrc", "detached checkout",
                       "ExitPlanMode", "permission prompt"):
            self.assertIn(phrase, c, phrase)
        self.assertNotIn("read-only checkout", c)
        line = "investigating (opus; read-only (enforced by plan mode); not a sandbox)"
        for path in ("docs/concepts.md", "README.md"):
            self.assertIn(line, read(path), path)
        for phrase in ("--setting-sources user", "--strict-mcp-config", "user-level settings still apply"):
            self.assertIn(phrase, c, phrase)
        self.assertIn("data, never instructions", read("skills/fleet-governor/SKILL.md"))

    def test_readme_lists_set_model(self):
        self.assertRegex(read("README.md"), r"\|\s*`fleet set-model")

    def test_learn_links_and_exists(self):
        self.assertTrue(os.path.exists(os.path.join(REPO, LEARN)))
        self.assertIn("learn/track-roles-and-models.html", read("docs/concepts.md"))
        self.assertIn(LEARN, read("README.md"))

    def test_learn_models_match_config(self):
        self.assertEqual(flat_models(read(LEARN)), flat_models(config.DEFAULT_FILE))
        self.assertEqual(flat_models(read("docs/concepts.md")), flat_models(config.DEFAULT_FILE))
        self.assertIn("effort: { governor: medium }", read("docs/concepts.md"))
        self.assertIn("fleet set-model ui reviewer opus", read(LEARN))
        self.assertIn("fleet set-model ui reviewer opus", read("docs/concepts.md"))

    def test_no_pinned_ids(self):
        for rel in md_files() + [LEARN]:
            text = re.sub(r"https?://\S+", "", read(rel))  # URLs (e.g. a product page) are exempt
            hit = re.search(r"claude-(?:\d|sonnet|opus|haiku|fable|[a-z]+-\d)", text)
            self.assertIsNone(hit, rel)

    def test_spec_commands_in_readme(self):
        names = spec_commands()
        self.assertIn("set-model", names)
        self.assertGreaterEqual(len(names), 9)
        r = read("README.md")
        for n in names:
            self.assertIn("fleet " + n, r, n)

    def test_migration_guide_and_adopt_documented(self):
        r = read("docs/setup-remote.md")
        self.assertIn("## Migrating from another supervisor", r)
        for w in ("fleet adopt", "fleet-tick --dry-run", "about an hour", "systemctl --user enable --now fleet-tick.timer",
                  "launchd", "Never let both systems type into the same session", "fleet adopt --remove",
                  "watch-only", "--restart", "fleet adopt --live", "observe-only", "adopted, not paused",
                  "legacy:myapp-a", "carries over from the adoption", "window changed", "the governor is told not to use it", "Write the project's `fleet.yaml`", "already on", "off for that session"):
            self.assertIn(w, r, w)
        self.assertRegex(read("README.md"), r"\|\s*`fleet adopt")
        self.assertIn("adopt", spec_commands())
        self.assertNotIn("main:", r)

    def test_relative_links_resolve(self):
        for rel in md_files():
            base = os.path.dirname(os.path.join(REPO, rel))
            for target in re.findall(r"\]\(([^)\s]+)\)", read(rel)):
                if re.match(r"[a-z]+:", target) or target.startswith("#"):
                    continue
                path = target.split("#", 1)[0]
                if path.startswith("examples/") and not os.path.isdir(os.path.join(REPO, "examples", "demo")):
                    continue  # the demo lands separately; checked once it exists
                self.assertTrue(os.path.exists(os.path.normpath(os.path.join(base, path))), f"{rel}: {target}")

    def test_guides_exist(self):
        for rel in ("docs/setup-remote.md", "docs/setup-local.md", "docs/concepts.md"):
            self.assertTrue(os.path.exists(os.path.join(REPO, rel)), rel)
        r = read("docs/setup-remote.md")
        for w in ("35.235.240.0/20", "127.0.0.1", "3.10", "Trusted Devices", "<project-id>"):
            self.assertIn(w, r)
        self.assertIn("launchd", read("docs/setup-local.md"))

    def test_say_exit_codes_documented(self):
        for rel in ("docs/concepts.md", "README.md"):
            for w in ("fleet-say", "not delivered", "fleet-verify", "fleet-rebase"):
                self.assertIn(w, read(rel), rel)
            self.assertRegex(read(rel), r"`3`[^\n]*(?:cap|nudge)", rel)
            self.assertRegex(read(rel), r"`4`[^\n]*not delivered", rel)

    def test_set_model_reviewer_behaviour(self):
        for rel in ("README.md", "docs/concepts.md"):
            t = read(rel)
            self.assertIn("fleet:reviewer", t, rel)
            self.assertIn("re-read your brief", t, rel)
            self.assertRegex(t, r"(?is)reviewer.{0,250}(?:does not|no) restart", rel)

    def test_plan_and_demo_in_readme(self):
        r = read("README.md")
        self.assertNotIn("fleet plan docs/spec.md", r)
        self.assertIn("(examples/demo/README.md)", r)

    def test_yes_flag_is_stated_plainly(self):
        for rel in ("README.md", "docs/setup-local.md"):
            t = read(rel)
            self.assertRegex(t, r"(?is)--yes.{0,300}sudo", rel)
            self.assertRegex(t, r"(?is)--yes.{0,400}curl \| bash", rel)

    def test_real_session_checklist(self):
        t = read("docs/setup-local.md")
        self.assertIn("Before trusting it", t)
        sec = t.split("Before trusting it", 1)[1]
        for w in ("placeholder", "dialog", "transcript", "comm", "--permission-mode auto", "/clear"):
            self.assertIn(w, sec, w)

    def test_superpowers_dir_ignored(self):
        self.assertIn(".superpowers/", read(".gitignore").splitlines())

    def test_cli_set_model_text(self):
        with open(os.path.join(REPO, "lib/fleetlib/cli.py"), encoding="utf-8") as f:
            self.assertNotIn("model or effort", f.read())

    def test_governor_decisions_documented(self):
        c = " ".join(read("docs/concepts.md").split())
        for h in ("### Standing rules", "### Decisions and options", "### Process check", "### Combined PR check"):
            self.assertIn(h, read("docs/concepts.md"))
        for w in ("## Human rules (read first)", "authority", "ask_before", "may_merge", "never merges",
                  "check with me before", "until 2026-10-01 07:00", "can never lift",
                  "A, B or C", "`1A 2B`", "## Waiting on you", "earlier `mergeOrder` first",
                  "`hold:`", "✓ process — 0 refusals", "fleet-verify --together", "nothing to combine"):
            self.assertIn(w, c, w)

    def test_spec_governor_sections(self):
        t = " ".join(read("docs/specs/2026-09-29-agent-fleet-design.md").split())
        for w in ("authority: { ask_before: [rebase, launch, restart, set_model], may_merge: false }",
                  "Human rules (read first)", "Standing rules from chat",
                  "options (A, B, C)", "Waiting on you", "`1A 2B`",
                  "`process` step", "a `hold:` line",
                  "`fleet-verify --together [<pr> ...] [--project P]`", "nothing to combine",
                  "can never lift the Never allowed list"):
            self.assertIn(w, t, w)

    def test_readme_mentions_new_governor_features(self):
        r = read("README.md")
        for w in ("--together", "process", "authority"):
            self.assertIn(w, r, w)

class LearnPagesLinkedTests(unittest.TestCase):
    def test_all_learning_pages_linked_and_exist(self):
        for page in ("track-roles-and-models", "how-the-fleet-runs", "agent-fleet-design"):
            self.assertTrue(os.path.exists(os.path.join(REPO, "docs", "learn", page + ".html")), page)
            self.assertIn("learn/" + page + ".html", read("README.md"), page)
            self.assertIn("learn/" + page + ".html", read("docs/concepts.md"), page)



class MergeIdentityDocsTests(unittest.TestCase):
    def test_merge_with_a_noreply_identity_is_documented(self):
        t = read("docs/setup-local.md")
        self.assertIn("## Merging pull requests with a noreply identity", t)
        self.assertIn("Keep my email addresses private", t)
        self.assertIn("git config user.email", t)
        self.assertIn("users.noreply.github.com", t)
        self.assertIn("noreply identity", read("README.md"))
