"""No personal or company names outside LICENSE (human decision H-2026-11-03-F3: neutral defaults before going public)."""
import re
import subprocess
import unittest

from tests.helpers import REPO

# Built from pieces so this file does not match itself.
WORDS = ["dip" + "esh", "car" + "rum", "gu" + "pta", "workflow" + "-builder", "dip" + "eshkumar"]
PATTERN = re.compile("|".join(re.escape(w) for w in WORDS), re.I)
ALLOWED = {"LICENSE"}


class NoPersonalNamesTests(unittest.TestCase):
    def test_no_personal_or_company_names_outside_license(self):
        files = subprocess.run(["git", "ls-files", "-z"], cwd=REPO, capture_output=True, check=True).stdout.decode().split("\0")
        hits = []
        for f in filter(None, files):
            if f in ALLOWED:
                continue
            try:
                text = open("%s/%s" % (REPO, f), encoding="utf-8").read()
            except (UnicodeDecodeError, OSError):
                continue
            hits += ["%s: %s" % (f, m.group(0)) for m in PATTERN.finditer(text)] + (["path: " + f] if PATTERN.search(f) else [])
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
