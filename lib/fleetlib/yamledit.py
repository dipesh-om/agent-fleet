"""Comment-preserving edit of one key of one track in fleet.yaml.

Line based on purpose: a YAML round-trip would drop comments. Two layouts are
supported (a one-line flow track and a block track). The result is re-parsed
and compared with the original; anything unexpected raises ValueError.
"""
import copy
import re

import yaml

_PLAIN = re.compile(r"^[A-Za-z0-9_.-]+$")


def _scalar(value):
    if "\n" in value or "\r" in value:
        raise ValueError("value must be a single line")
    if _PLAIN.match(value):
        return value
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _indent(line):
    return len(line) - len(line.lstrip(" "))


def _blank_or_comment(line):
    s = line.strip()
    return not s or s.startswith("#")


def _split_eol(line):
    body = line.rstrip("\r\n")
    return body, line[len(body):]


def _split_flow(inner):
    """Top-level comma split of flow-mapping content, honouring quotes and brackets."""
    parts, depth, quote, cur = [], 0, None, []
    for ch in inner:
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            cur.append(ch)
        elif ch in "[{":
            depth += 1
            cur.append(ch)
        elif ch in "]}":
            depth -= 1
            cur.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return parts


def _find_flow_end(s, start):
    """Index of the `}` closing the `{` at `start`, or -1."""
    depth, quote = 0, None
    for i in range(start, len(s)):
        ch = s[i]
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
            if depth == 0:
                return i
    return -1


def _edit_flow(line, key, val):
    body, eol = _split_eol(line)
    open_i = body.index("{")
    close_i = _find_flow_end(body, open_i)
    if close_i < 0:
        raise ValueError("unsupported flow track (no closing brace on the line)")
    inner = body[open_i + 1:close_i]
    items = _split_flow(inner)
    pat = re.compile(r"""^(\s*)(["']?)""" + re.escape(key) + r"""\2(\s*):(\s*)(.*?)(\s*)$""", re.S)
    for n, item in enumerate(items):
        m = pat.match(item)
        if m:
            items[n] = f"{m.group(1)}{m.group(2)}{key}{m.group(2)}{m.group(3)}:{m.group(4) or ' '}{val}{m.group(6)}"
            return body[:open_i + 1] + ",".join(items) + body[close_i:] + eol
    if not inner.strip():
        new_inner = f" {key}: {val} "
    else:
        trail = re.search(r"\s*$", inner).group(0)
        new_inner = inner[:len(inner) - len(trail)] + f", {key}: {val}" + (trail or "")
    return body[:open_i + 1] + new_inner + body[close_i:] + eol


def _edit_block(lines, i, key, val):
    """`lines[i]` is `<track>:` (maybe with a comment); edit its indented children in place."""
    tind = _indent(lines[i])
    j = i + 1
    last = i  # last content (non-blank, non-comment) child line
    child_ind = None
    while j < len(lines):
        ln = lines[j]
        if not ln.strip():
            j += 1
            continue
        if _indent(ln) <= tind and not ln.strip().startswith("#"):
            break
        if ln.strip().startswith("#"):
            j += 1
            continue
        if _indent(ln) <= tind:
            break
        if child_ind is None:
            child_ind = _indent(ln)
        last = j
        j += 1
    if child_ind is None:
        raise ValueError("track has no properties")
    pat = re.compile(r"""^(""" + " " * child_ind + r"""["']?""" + re.escape(key) + r"""["']?\s*:[ \t]*)(.*?)(\s+#.*)?$""")
    for n in range(i + 1, last + 1):
        body, eol = _split_eol(lines[n])
        if _indent(body) != child_ind:
            continue
        m = pat.match(body)
        if m:
            lines[n] = f"{m.group(1)}{val}{m.group(3) or ''}{eol}"
            return
    body, eol = _split_eol(lines[last])
    new = " " * child_ind + f"{key}: {val}"
    if eol:
        lines.insert(last + 1, new + eol)
    else:  # last line of a file without a final newline
        nl = "\r\n" if lines[last - 1].endswith("\r\n") else "\n"
        lines[last] = body + nl
        lines.insert(last + 1, new)


def set_track_key(text: str, track: str, key: str, value: str) -> str:
    """Return `text` with tracks[track][key] set to `value` and everything else untouched."""
    val = _scalar(value)
    try:
        old = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ValueError(f"fleet.yaml does not parse: {e}")
    if not isinstance(old, dict) or not isinstance(old.get("tracks"), dict) or track not in old["tracks"] \
            or not isinstance(old["tracks"][track], dict):
        raise ValueError(f"no track '{track}' in fleet.yaml")

    lines = text.splitlines(keepends=True)
    start = next((n for n, ln in enumerate(lines) if re.match(r"^tracks\s*:\s*(#.*)?$", ln.rstrip("\r\n"))), None)
    if start is None:
        raise ValueError("unsupported layout: no block-style 'tracks:' section")
    end = len(lines)
    for n in range(start + 1, len(lines)):
        if lines[n].strip() and not lines[n].startswith((" ", "\t", "#")):
            end = n
            break
    seg_indent = None
    for n in range(start + 1, end):
        if not _blank_or_comment(lines[n]):
            seg_indent = _indent(lines[n])
            break
    tpat = re.compile(r"^" + " " * (seg_indent or 0) + r"""(["']?)""" + re.escape(track) + r"""\1\s*:(.*)$""")
    hit = None
    for n in range(start + 1, end):
        if _indent(lines[n]) != seg_indent:
            continue
        m = tpat.match(lines[n].rstrip("\r\n"))
        if m:
            hit = (n, m.group(2))
            break
    if hit is None:
        raise ValueError(f"unsupported layout: track '{track}' not found under 'tracks:'")
    n, rest = hit
    rest_s = rest.strip()
    if rest_s.startswith("{"):
        lines[n] = _edit_flow(lines[n], key, val)
    elif not rest_s or rest_s.startswith("#"):
        _edit_block(lines, n, key, val)
    else:
        raise ValueError(f"unsupported layout for track '{track}'")
    new = "".join(lines)

    try:
        parsed = yaml.safe_load(new)
    except yaml.YAMLError as e:
        raise ValueError(f"edit would break fleet.yaml: {e}")
    expected = copy.deepcopy(old)
    expected["tracks"][track][key] = value
    try:
        got = parsed["tracks"][track][key]
    except (KeyError, TypeError):
        got = None
    if got != value or parsed != expected:
        raise ValueError(f"edit of tracks.{track}.{key} did not come out as intended; nothing written")
    return new
