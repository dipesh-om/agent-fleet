import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib"))
from fleetlib import secrets  # noqa: E402


def added(line):
    return secrets.scan_added_lines("+++ b/f\n+" + line + "\n")


def k(*parts):
    return "".join(parts)


A36 = "aB3dE5gH7jK9mN1pQ3rS5tU7vW9xY1zA3bC5"


class TokenFormatsTest(unittest.TestCase):
    def test_more_token_formats_are_flagged(self):
        cases = {
            "github-pat": k("github", "_pat_", "11ABCDEFG0" + "a1b2c3d4e5f6g7h8i9j0k1"),
            "aws-sts": k("AS", "IA", "ABCDEFGHIJKLMNOP"),
            "slack": k("xo", "xb-", "1234567890-abcdefghij"),
            "openai": k("sk", "-", A36 + "abcd"),
            "openai-proj": k("sk", "-proj-", A36 + "_-abcd"),
            "google": k("AI", "za", "SyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q"),
            "gitlab": k("gl", "pat-", "abcdefghij0123456789"),
            "npm": k("npm", "_", A36),
            "stripe": k("sk", "_live_", "abcdefghijklmnop01234567"),
            "stripe-restricted": k("rk", "_live_", "abcdefghijklmnop01234567"),
            "jwt": k("ey", "JhbGciOiJIUzI1NiJ9", ".", "ey", "JzdWIiOiIxMjM0NTY3ODkwIn0", ".", "abcDEF123_-xyz789"),
        }
        for name, tok in cases.items():
            self.assertTrue(added("x = " + tok), name)
            self.assertTrue(any(rx.search(tok) for _, rx in secrets.KEY_PATTERNS), name)

    def test_yaml_style_assignments_are_flagged(self):
        for line in ("PASSWORD: hunter22", "password: 'correcthorse'", "  secret: abcd1234efgh", "token: 9f8e7d6c5b4a"):
            self.assertTrue(added(line), line)

    def test_high_entropy_assignment_is_flagged(self):
        self.assertTrue(added("api_secret = " + A36 + "Q7"))
        self.assertTrue(added('"auth": "' + A36 + 'Q7"'))

    def test_ordinary_text_is_not_flagged(self):
        for line in ("token: string", "token: Optional[str]", "password: ${DB_PASSWORD}", "secret: <your secret>",
                     "the sk-learn helper", "sk-short", "task: build the thing", "npm_config_cache=/tmp",
                     "commit: 2532f06ab2532f06ab2532f06ab2532f06ab2532", "path: src/very/long/path/to/some/module.py",
                     "name = internationalizationinternationalization", "sha256 = " + "ab12" * 16,
                     "token: null", "secret: true", "asia = 1", "xoxo hugs"):
            self.assertEqual(added(line), [], line)

    def test_leak_check_shares_the_entropy_heuristic(self):
        from tests import leak_check
        self.assertIs(leak_check.looks_like_key, secrets.looks_like_key)


class WordingTest(unittest.TestCase):
    def test_docs_call_the_scan_a_pattern_scan(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        text = open(os.path.join(root, "README.md"), encoding="utf-8").read()
        self.assertIn("pattern-scan", text)
        self.assertIn("not a guarantee", text)
        self.assertNotIn("safe to merge", text)
        self.assertNotIn("scan for secrets", text)


if __name__ == "__main__":
    unittest.main()
