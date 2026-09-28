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

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
ALLOWED_EMAILS = {"noreply@anthropic.com"}
ALLOWED_EMAIL_DOMAINS = {"example.com"}
IPV4 = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.]*\d)(?:/\d+)?")
ALLOWED_IPS = {"127.0.0.1", "0.0.0.0", "35.235.240.0"}
TLDS = "com|io|net|org|in|co|dev|ai|app|cloud|internal"
DOMAIN = re.compile(r"(?<![A-Za-z0-9-])((?:[A-Za-z0-9-]+\.)+(?:%s))(?![A-Za-z0-9-])" % TLDS, re.I)
ALLOWED_DOMAINS = {"github.com", "claude.ai", "code.claude.com", "anthropic.com",
                   "claude.com", "example.com",
                   "fonts.googleapis.com", "fonts.gstatic.com"}
KEY_PATTERNS = [
    ("aws-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
]
LONG_RUN = re.compile(r"[A-Za-z0-9+/=_-]{40,}")
HEX = re.compile(r"^[0-9a-fA-F]+$")
UUID = re.compile(r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")


def _classes(s):
    return sum(bool(re.search(p, s)) for p in ("[a-z]", "[A-Z]", "[0-9]", r"[+/=_-]"))


def _long_run_findings(text):
    out = []
    for m in LONG_RUN.finditer(text):
        run = m.group(0)
        if HEX.match(run) or UUID.match(run):
            continue
        segs = run.split("/")
        words = sum(bool(re.match(r"^[a-z][a-z0-9_.-]*$", x)) for x in segs)
        if len(segs) > 1 and max(map(len, segs)) < 40 and words * 2 >= len(segs):
            continue  # ordinary path
        if _classes(run) >= 3:
            tokens = re.split(r"[-_/=+]", run)
            if max(len(t) for t in tokens) < 20 and "-" in run and not re.search(r"[A-Z]", run):
                continue  # kebab-case slug
            out.append("key-like: " + run)
    return out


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


def _git(*args):
    return subprocess.run(["git", "-C", REPO, *args], capture_output=True, text=True)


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

    for path in _git("ls-files").stdout.splitlines():
        try:
            with open(os.path.join(REPO, path), encoding="utf-8") as fh:
                text = fh.read()
        except (OSError, UnicodeDecodeError):
            continue
        scan(path, text)
    has_origin = _git("rev-parse", "--verify", "-q", "origin/main").returncode == 0
    rng = ["origin/main..HEAD"] if has_origin else ["HEAD"]
    log = _git("log", "--format=%H%n%B%x00", *rng).stdout
    for entry in log.split("\x00"):
        entry = entry.lstrip("\n")
        if not entry:
            continue
        sha, _, body = entry.partition("\n")
        scan("commit " + sha[:7], body)
    for f in findings:
        print(f, file=sys.stderr)
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
