"""Reading a plan: task counts, ledger lines and picking a track's plan file.

How `fleet status` computes "tasks done/total" (count):
  * task ids come from task headings (`## Task 3`, `### Task 12a: title`, `## Task 3 - title`, any
    heading level) and from ledger lines (`- Task 12a - <sha or note> - review: clean|fixes`);
  * total = distinct task ids (headings and ledger lines together); done = distinct ids that have a
    ledger line. A task with two ledger lines counts once;
  * a ledger line ends its review part with `review: clean` or `review: fixes` (anything else, such as
    `review: pending`, is not done). Separators may be `-`, en dash, em dash or `:`; ids may carry a
    letter (12a) and are case-insensitive; a list marker (`-`, `1.`, `- [x]`) may precede `Task`;
  * a plan without any task id falls back to checkboxes: done = `- [x]`, total = all `- [ ]`/`- [x]`.
    Once task ids exist, checkboxes (the steps under each task) are ignored;
  * no ids and no checkboxes gives None (shown as "-").

The recommended ledger line is the one templates/brief.md prescribes: `- Task 3 - abc1234 - review: clean`.
"""
import os
import re

SEP = r"[ \t]*[-\u2013\u2014:][ \t]*"
ID = r"(\d+[a-z]?)"
SHA_RE = r"[0-9a-f]{7,40}"
# an optional list marker (`-`, `*`, `+`, `1.`), optionally with a checkbox, before `Task N`
_PREFIX = r"^[ \t]*(?:(?:[-*+]|\d+\.)[ \t]+(?:\[[ xX]\][ \t]+)?)?Task[ \t]+"
_REVIEW = r"review:[ \t]*"
LEDGER_LINE = re.compile(_PREFIX + ID + SEP + r"(.+?)" + SEP + _REVIEW + r"(?:clean|fixes)\b", re.M | re.I)
HEADING = re.compile(r"^#{1,6}[ \t]+Task[ \t]+" + ID + r"(?![0-9a-z])", re.M | re.I)
BOX = re.compile(r"^\s*- \[([ xX])\]", re.M)
FENCE = re.compile(r"^[ \t]*(```|~~~).*?(?:^[ \t]*\1[^\n]*$|\Z)", re.M | re.S)
# quality: a `review: fixes` ledger line with one or more shas (used to date the fix)
FIXES_RE = re.compile(_PREFIX + r"\d+[a-z]?" + SEP + "(" + SHA_RE + r"(?:,[ \t]*" + SHA_RE + r")*)"
                      + SEP + _REVIEW + r"fixes\b", re.I)


def count(text):
    """(done, total) for a plan's text, or None when it has no tasks or checkboxes. See the module docstring.
    Fenced code blocks (``` or ~~~) are ignored; ids are case-insensitive (12A is 12a)."""
    text = FENCE.sub("", text)
    ledger = {m.group(1).lower() for m in LEDGER_LINE.finditer(text)}
    ids = ledger | {m.group(1).lower() for m in HEADING.finditer(text)}
    if ids:
        return len(ledger), len(ids)
    boxes = BOX.findall(text)
    if not boxes:
        return None
    return sum(1 for b in boxes if b in "xX"), len(boxes)


def pick_in_folder(folder, track):
    """The markdown file in `folder` for track `track`, or None. Deterministic, in order:
    1. exactly `<track>.md` or `track-<letter>-<track>.md`;
    2. the same with a `-suffix` (api-v2.md, track-a-api-core.md);
    3. any other .md whose name, split on non-alphanumerics, contains the track name's words in a row.
    Ties go to the alphabetically first file name."""
    try:
        names = sorted(n for n in os.listdir(folder) if n.lower().endswith(".md")
                       and os.path.isfile(os.path.join(folder, n)))
    except OSError:
        return None
    want = [w for w in re.split(r"[^a-z0-9]+", track.lower()) if w]
    base = r"^(?:track-[a-z0-9]+-)?" + re.escape(track.lower())
    matchers = (re.compile(base + "$"), re.compile(base + "-.+$"))
    for rank in range(3):
        for n in names:
            stem = n[:-3].lower()
            if rank < 2:
                ok = bool(matchers[rank].match(stem))
            else:
                words = [w for w in re.split(r"[^a-z0-9]+", stem) if w]
                ok = bool(want) and any(words[i:i + len(want)] == want for i in range(len(words)))
            if ok:
                return os.path.join(folder, n)
    return None


def resolve(path, track, worktree):
    """Absolute plan file for a configured `plan:` value (file or folder, relative to the worktree)."""
    full = os.path.expanduser(path)
    if not os.path.isabs(full):
        full = os.path.join(worktree, full)
    if os.path.isdir(full):
        return pick_in_folder(full, track)
    return full
