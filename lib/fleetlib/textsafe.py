"""Text from untrusted places (a track's transcript, branch names, a report) on its way into an event.

Events are typed into the governor's input box, so such text must arrive without control, format or
bidi characters, quoted with its quote marks escaped, and unable to fake an entry separator (` / `),
a new event header (`[event`) or a list item.
"""
import json
import re
import unicodedata

_STRIP = ("Cc", "Cf", "Zl", "Zp", "Cs", "Co", "Cn")


def strip(text) -> str:
    """`text` without control, format (bidi, zero-width), separator and unassigned characters; a
    whitespace-like control (tab, newline, line separator) becomes one space."""
    out = []
    for c in str(text):
        cat = unicodedata.category(c)
        if cat in ("Zl", "Zp") or c in "\t\n\r\x0b\x0c\x85":
            out.append(" ")
        elif cat not in _STRIP:
            out.append(c)
    return re.sub(r"\s+", " ", "".join(out)).strip()


def neutral(text) -> str:
    """Break the strings that could pass as structure of the batch: ` / ` and `[event`."""
    text = re.sub(r"(?<!\S)/(?!\S)", "\\\\/", text)
    return re.sub(r"\[(?=\s*event)", "\\\\u005b", text, flags=re.I)


def clean(text, n=None) -> str:
    """One safe line (unquoted), optionally capped to `n` characters."""
    text = neutral(strip(text))
    return text if n is None or len(text) <= n else text[:n - 1] + "…"


def quote(text) -> str:
    """The inside of a quoted string: JSON-escaped, `;` escaped, nothing that looks like structure."""
    return neutral(json.dumps(strip(text), ensure_ascii=False)[1:-1].replace(";", "\\u003b"))
