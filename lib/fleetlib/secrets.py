"""What looks like a secret: file names to keep out of snapshots, key patterns to flag in diffs.

tests/leak_check.py imports KEY_PATTERNS from here so both use one definition.
"""
import re

KEY_PATTERNS = [
    ("aws-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY[A-Z ]*-----")),
]
PASSWORD_RE = re.compile(r"password\s*=\s*\S{6,}", re.I)

# matched against every path component, case-insensitively
SECRET_FILE_RE = re.compile(r"^(\.env.*|.*\.pem|.*\.key|id_rsa.*|.*credentials.*|.*\.p12|.*secret.*)$", re.I)


def is_secret_path(path) -> bool:
    return any(SECRET_FILE_RE.match(part) for part in str(path).replace("\\", "/").split("/") if part)


def scan_added_lines(diff_text) -> list:
    """Findings ('rule: text') in the added lines of a unified diff."""
    found = []
    for line in diff_text.splitlines():
        if not line.startswith("+") or line.startswith("+++"):
            continue
        body = line[1:]
        for rule, rx in KEY_PATTERNS + [("password", PASSWORD_RE)]:
            for m in rx.finditer(body):
                found.append(f"{rule}: {m.group(0)}")
    return found
