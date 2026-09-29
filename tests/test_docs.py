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
        for rel in md_files():  # the learning page links a product URL, so it is not scanned
            hit = re.search(r"claude-(?:\d|sonnet|opus|haiku|fable|[a-z]+-\d)", read(rel))
            self.assertIsNone(hit, rel)

    def test_spec_commands_in_readme(self):
        names = spec_commands()
        self.assertIn("set-model", names)
        self.assertGreaterEqual(len(names), 9)
        r = read("README.md")
        for n in names:
            self.assertIn("fleet " + n, r, n)

    def test_relative_links_resolve(self):
        for rel in md_files():
            base = os.path.dirname(os.path.join(REPO, rel))
            for target in re.findall(r"\]\(([^)\s]+)\)", read(rel)):
                if re.match(r"[a-z]+:", target) or target.startswith("#"):
                    continue
                path = target.split("#", 1)[0]
                if path.startswith("examples/") or path.endswith("examples/demo/"):
                    continue  # the demo is built separately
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
