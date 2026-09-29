import unittest

from tests import leak_check
from tests.leak_check import scan_text


class LeakCheckTest(unittest.TestCase):
    def test_flags_email(self): self.assertTrue(scan_text("mail bob@" + "acme-corp" + ".io", []))
    def test_allows_noreply(self): self.assertEqual(scan_text("Co-Authored-By: Claude <noreply@anthropic.com>", []), [])
    def test_allows_example_email(self): self.assertEqual(scan_text("you@example.com", []), [])
    def test_flags_ipv4(self): self.assertTrue(scan_text("ssh 10.1." + "2.3", []))
    def test_allows_localhost_and_iap_range(self):
        self.assertEqual(scan_text("127.0.0.1 0.0.0.0 35.235.240.0/20", []), [])
    def test_flags_unknown_domain(self): self.assertTrue(scan_text("see https://intranet." + "acme-corp" + ".io/x", []))
    def test_allows_known_domains(self):
        self.assertEqual(scan_text("https://github.com/<owner>/agent-fleet claude.ai/admin-settings", []), [])
    def test_allows_google_fonts_for_the_learning_doc(self):
        self.assertEqual(scan_text("https://fonts.googleapis.com/css2 https://fonts.gstatic.com", []), [])
    def test_allows_filenames(self):
        self.assertEqual(scan_text("README.md fleet.yaml x.py", []), [])

    def test_flags_key_like(self):
        for s in ["AKIA" + "ABCDEFGHIJKLMNOP", "ghp_" + "a" * 36, "sk-ant-" + "x" * 30,
                  "-----BEGIN " + "OPENSSH PRIVATE KEY-----"]:
            self.assertTrue(scan_text(s, []), s)

    def test_allows_sha_uuid_paths(self):
        for s in ["2532f06ab" * 4 + "abcd", "123e4567-e89b-12d3-a456-426614174000",
                  "a/very/long/path/" * 4, "internationalizationinternationalizationinternationalization"]:
            self.assertEqual(scan_text(s, []), [], s)

    def test_flags_long_mixed_run(self):
        self.assertTrue(scan_text("Zx9" * 15, []))

    def test_deny_list_case_insensitive(self): self.assertTrue(scan_text("Built at MegaCorp", ["megacorp"]))

    def test_identity_must_be_noreply(self):
        self.assertEqual(leak_check.identity_findings("bot@" + "users.noreply.github.com"), [])
        self.assertEqual(leak_check.identity_findings("noreply@anthropic.com"), [])
        self.assertTrue(leak_check.identity_findings("bob@" + "acme-corp" + ".io"))
        self.assertTrue(leak_check.identity_findings(""))

    def test_names_are_scanned(self):
        self.assertTrue(leak_check.scan_names(["docs/" + "acme-corp" + ".io.md"], []))
        self.assertTrue(leak_check.scan_names(["zone/10.1." + "2.3.txt"], []))
        self.assertEqual(leak_check.scan_names(["docs/plain.md", "feature/x-1"], []), [])

    def test_non_utf8_files_are_still_scanned(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "f.bin")
            with open(path, "wb") as f:
                f.write(b"\xff\xfe junk " + ("Zx9" * 15).encode() + b"\n")
            text = leak_check.read_text(path)
            self.assertIn("Zx9", text)
            self.assertTrue(scan_text(text, []))

    def test_repo_is_clean(self):
        self.assertEqual(leak_check.main([]), 0)


if __name__ == "__main__":
    unittest.main()
