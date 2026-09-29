"""What looks like a secret: file names to keep out of snapshots, key patterns to flag in diffs.

tests/leak_check.py imports KEY_PATTERNS from here so both use one definition.
"""
import re

KEY_PATTERNS = [
    ("aws-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY[A-Z ]*-----")),
    ("github-pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}")),
    ("aws-sts-key", re.compile(r"\bASIA[0-9A-Z]{16}\b")),
    ("slack-token", re.compile(r"\bxox[abpors]-[A-Za-z0-9-]{10,}")),
    ("openai-key", re.compile(r"\bsk-(?:proj-[A-Za-z0-9_-]{32,}|[A-Za-z0-9]{32,})")),
    ("google-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("gitlab-token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}")),
    ("npm-token", re.compile(r"\bnpm_[A-Za-z0-9]{36}\b")),
    ("stripe-key", re.compile(r"\b[sr]k_live_[A-Za-z0-9]{16,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
]
PASSWORD_RE = re.compile(r"password\s*=\s*\S{6,}", re.I)
# YAML/JSON-style "password: x" (any value) and "secret:/token: x" (value with a digit, so type hints
# and prose stay quiet); placeholders like ${X}, <x>, [x] are not values.
YAML_PASSWORD_RE = re.compile(r"""\b(?:password|passwd)["']?[ \t]*:[ \t]*["']?(?![${<\[])[^\s"',]{6,}""", re.I)
YAML_SECRET_RE = re.compile(r"""\b(?:secret|token)["']?[ \t]*:[ \t]*["']?(?![${<\[])(?=[^\s"',]*\d)[^\s"',]{6,}""", re.I)
ASSIGN_LONG_RE = re.compile(r"""\b\w*(?:key|secret|token|passw\w*|pwd|auth|credential)\w*["']?[ \t]*[:=][ \t]*["']?"""
                            r"""([A-Za-z0-9+/=_-]{24,})""", re.I)

_HEX = re.compile(r"^[0-9a-fA-F]+$")
_UUID = re.compile(r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")


def _classes(s):
    return sum(bool(re.search(p, s)) for p in ("[a-z]", "[A-Z]", "[0-9]", r"[+/=_-]"))


def looks_like_key(run) -> bool:
    """True for a long run of base64/url-safe characters that reads like a random key, not a hash,
    uuid, path, slug or plain word. Shared with tests/leak_check.py."""
    if _HEX.match(run) or _UUID.match(run):
        return False
    segs = run.split("/")
    words = sum(bool(re.match(r"^[a-z][a-z0-9_.-]*$", x)) for x in segs)
    if len(segs) > 1 and max(map(len, segs)) < 40 and words * 2 >= len(segs):
        return False  # ordinary path
    if _classes(run) < 3:
        return False
    tokens = re.split(r"[-_/=+]", run)
    if max(len(t) for t in tokens) < 20 and "-" in run and not re.search(r"[A-Z]", run):
        return False  # kebab-case slug
    return True

# matched against every path component, case-insensitively
SECRET_FILE_RE = re.compile(r"^(\.env.*|.*\.pem|.*\.key|id_(?:rsa|ed25519|ecdsa|dsa)\w*.*|.*credentials.*|.*\.p12|.*secret.*"
                            r"|\.npmrc|\.netrc|_netrc|\.pgpass|\.pypirc|.*\.tfvars(?:\.json)?|kubeconfig.*|\.kube"
                            r"|service[-_]?account.*\.json)$", re.I)


def is_secret_path(path) -> bool:
    parts = [x for x in str(path).replace("\\", "/").split("/") if x]
    if any(SECRET_FILE_RE.match(part) for part in parts):
        return True
    return any(a.lower() == ".docker" and b.lower() == "config.json" for a, b in zip(parts, parts[1:]))


def scan_added_lines(diff_text) -> list:
    """Findings ('rule: text') in the added lines of a unified diff."""
    found = []
    for line in diff_text.splitlines():
        if not line.startswith("+") or line.startswith("+++"):
            continue
        body = line[1:]
        for rule, rx in KEY_PATTERNS + [("password", PASSWORD_RE), ("password", YAML_PASSWORD_RE),
                                        ("assignment", YAML_SECRET_RE)]:
            for m in rx.finditer(body):
                found.append(f"{rule}: {m.group(0)}")
        for m in ASSIGN_LONG_RE.finditer(body):
            if looks_like_key(m.group(1)):
                found.append(f"high-entropy: {m.group(0)}")
    return found
