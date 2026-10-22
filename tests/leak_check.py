#!/usr/bin/env python3
"""Public-repo hygiene check: emails, IPs, domains, key-like strings, private terms.

Scans tracked files and commit messages. Reads an optional untracked
.leak-deny (one case-insensitive term per line); its contents are only ever
shown as the matched finding text.
"""
import os
import re
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "lib"))

from fleetlib.secrets import KEY_PATTERNS, looks_like_key  # noqa: E402  (one definition of the key patterns)

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
ALLOWED_EMAILS = {"noreply@anthropic.com"}
ALLOWED_EMAIL_DOMAINS = {"example.com", "users.noreply.github.com"}
IPV4 = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.]*\d)(?:/\d+)?")
ALLOWED_IPS = {"127.0.0.1", "0.0.0.0", "35.235.240.0"}
TLDS = "com|io|net|org|in|co|dev|ai|app|cloud|internal"
DOMAIN = re.compile(r"(?<![A-Za-z0-9-])((?:[A-Za-z0-9-]+\.)+(?:%s))(?![A-Za-z0-9-])" % TLDS, re.I)
ALLOWED_DOMAINS = {"github.com", "claude.ai", "code.claude.com", "anthropic.com",
                   "claude.com", "example.com",
                   "fonts.googleapis.com", "fonts.gstatic.com"}
LONG_RUN = re.compile(r"[A-Za-z0-9+/=_-]{40,}")


def _long_run_findings(text):
    return ["key-like: " + m.group(0) for m in LONG_RUN.finditer(text) if looks_like_key(m.group(0))]


def scan_text(text, deny):
    found = []
    for m in EMAIL.finditer(text):
        if m.group(0).lower() in ALLOWED_EMAILS or m.group(1).lower() in ALLOWED_EMAIL_DOMAINS:
            continue
        found.append("email: " + m.group(0))
    for m in IPV4.finditer(text):
        ip = m.group(1)
        if ip in ALLOWED_IPS or not all(int(p) < 256 for p in ip.split(".")):
            continue
        found.append("ipv4: " + ip)
    email_spans = [m.span() for m in EMAIL.finditer(text)]
    for m in DOMAIN.finditer(text):
        if any(a <= m.start() < b for a, b in email_spans):
            continue
        d = m.group(1).lower()
        if d in ALLOWED_DOMAINS or any(d.endswith("." + a) for a in ALLOWED_DOMAINS):
            continue
        found.append("domain: " + m.group(1))
    for rule, rx in KEY_PATTERNS:
        for m in rx.finditer(text):
            found.append("%s: %s" % (rule, m.group(0)))
    found.extend(_long_run_findings(text))
    low = text.lower()
    for term in deny:
        if term and term.lower() in low:
            found.append("deny-list: " + term)
    return found


def identity_findings(email):
    """Author and committer addresses must be noreply ones (never a personal address)."""
    e = (email or "").strip().lower()
    if "noreply" in e:
        return []
    return ["identity: " + (email or "(empty)")]


def scan_names(names, deny):
    """Findings in file or branch names (they ship with the repo like any text)."""
    return ["name %s: %s" % (n, f) for n in names for f in scan_text(n, deny)]


def read_text(path):
    """File text; bytes that are not UTF-8 become U+FFFD so a bad byte cannot hide a secret."""
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read()


def _git(*args, repo=None):
    return subprocess.run(["git", "-C", repo or REPO, *args], capture_output=True, text=True)


def commit_range(repo):
    """Log arguments for the commits to check: those not reachable from main.

    The base is origin/main, else a local main. Anything already on main (an old merge commit
    with a personal address, say) is history the maintainer owns and is never flagged. With
    neither branch every commit is checked, and a note says so."""
    for base in ("origin/main", "main"):
        if _git("rev-parse", "--verify", "-q", base + "^{commit}", repo=repo).returncode == 0:
            return ["HEAD", "--not", base]
    print("leak_check: no origin/main or main to compare with; checking every commit", file=sys.stderr)
    return ["HEAD"]


def github_made_merge(committer_email, parents):
    """True for a merge commit GitHub itself made: the pull_request test merge (refs/pull/N/merge)
    or an "Update branch" merge. GitHub writes the account's address as author there; such a commit
    never lands on main (the real merge is a separate commit), so its identity is not checked."""
    return (committer_email or "").strip().lower() == "noreply@" + "github.com" and len(parents) >= 2


def commit_findings(repo, deny):
    """Personal identities and leaks in the messages of the commits not yet on main."""
    findings = []
    rng = commit_range(repo)
    for line in _git("log", "--format=%h %ae %ce %p", *rng, repo=repo).stdout.splitlines():
        sha, ae, ce, *parents = line.split(" ")
        if github_made_merge(ce, parents):
            continue
        for e in (ae, ce):
            findings.extend("commit %s: %s" % (sha, f) for f in identity_findings(e))
    log = _git("log", "--format=%H%n%B%x00", *rng, repo=repo).stdout
    for entry in log.split("\x00"):
        entry = entry.lstrip("\n")
        if not entry:
            continue
        sha, _, body = entry.partition("\n")
        for i, text in enumerate(body.splitlines(), 1):
            findings.extend("commit %s:%d: %s" % (sha[:7], i, f) for f in scan_text(text, deny))
    return findings


def _deny_list():
    try:
        with open(os.path.join(REPO, ".leak-deny")) as f:
            return [x.strip() for x in f if x.strip() and not x.startswith("#")]
    except OSError:
        return []


def main(argv):
    deny = _deny_list()
    findings = []

    def scan(label, text):
        for i, line in enumerate(text.splitlines(), 1):
            for f in scan_text(line, deny):
                findings.append("%s:%d: %s" % (label, i, f))

    tracked = _git("ls-files").stdout.splitlines()
    findings.extend(scan_names(tracked, deny))
    for path in tracked:
        try:
            text = read_text(os.path.join(REPO, path))
        except OSError:
            continue
        scan(path, text)
    branches = _git("for-each-ref", "--format=%(refname:short)", "refs/heads", "refs/remotes").stdout.split()
    findings.extend(scan_names(branches, deny))
    findings.extend(commit_findings(REPO, deny))
    for f in findings:
        print(f, file=sys.stderr)
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
