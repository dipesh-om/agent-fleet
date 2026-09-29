"""Reading a plan: task counts, ledger lines and picking a track's plan file.

How `fleet status` computes "tasks done/total" (count):
  * task ids come from task headings (`## Task 3`, `### Task 12a: title`, `## Task 3 - title`, any
    heading level) and from ledger lines (`- Task 12a - <sha or note> - review: clean|fixes`);
  * total = distinct task ids (headings and ledger lines together); done = distinct ids that have a
    ledger line. A task with two ledger lines counts once;
  * separators in a ledger line may be `-`, en dash, em dash or `:`; ids may carry a letter (12a);
  * a plan without any task id falls back to checkboxes: done = `- [x]`, total = all `- [ ]`/`- [x]`.
    Once task ids exist, checkboxes (the steps under each task) are ignored;
  * no ids and no checkboxes gives None (shown as "-").

The recommended ledger line is the one templates/brief.md prescribes: `- Task 3 - abc1234 - review: clean`.
"""
import os
import re

SEP = r"\s*[-–—:]\s*"
ID = r"(\d+[a-z]?)"
SHA_RE = r"[0-9a-f]{7,40}"
LEDGER_LINE = re.compile(r"^\s*(?:[-*]\s+)?Task\s+" + ID + SEP + r"(.+?)" + SEP + r"review:\s*\w+", re.M)
HEADING = re.compile(r"^#{1,6}\s+Task\s+" + ID + r"(?![0-9a-z])", re.M)
BOX = re.compile(r"^\s*- \[([ xX])\]", re.M)
# quality: a `review: fixes` ledger line with one or more shas (used to date the fix)
FIXES_RE = re.compile(r"^\s*(?:[-*]\s+)?Task\s+\d+[a-z]?" + SEP + "(" + SHA_RE + r"(?:,\s*" + SHA_RE + r")*)"
                      + SEP + r"review:\s*fixes\b")


def count(text):
    """(done, total) for a plan's text, or None when it has no tasks or checkboxes. See the module docstring."""
    ledger = {m.group(1) for m in LEDGER_LINE.finditer(text)}
    ids = ledger | {m.group(1) for m in HEADING.finditer(text)}
    if ids:
        return len(ledger), len(ids)
    boxes = BOX.findall(text)
    if not boxes:
        return None
    return sum(1 for b in boxes if b in "xX"), len(boxes)


def pick_in_folder(folder, track):
    """The markdown file in `folder` for track `track`, or None. Deterministic, in order:
    1. `<track>.md` or `track-<letter>-<track>.md` (also with a `-suffix`, e.g. track-a-api-core.md);
    2. any other .md whose name, split on non-alphanumerics, contains the track name's words in a row.
    Ties go to the alphabetically first file name."""
    try:
        names = sorted(n for n in os.listdir(folder) if n.lower().endswith(".md")
                       and os.path.isfile(os.path.join(folder, n)))
    except OSError:
        return None
    want = [w for w in re.split(r"[^a-z0-9]+", track.lower()) if w]
    strict = re.compile(r"^(?:track-[a-z0-9]+-)?" + re.escape(track.lower()) + r"(?:-.*)?$")
    best = None
    for rank in (0, 1):
        for n in names:
            stem = n[:-3].lower()
            words = [w for w in re.split(r"[^a-z0-9]+", stem) if w]
            if rank == 0:
                ok = bool(strict.match(stem))
            else:
                ok = any(words[i:i + len(want)] == want for i in range(len(words))) if want else False
            if ok:
                best = os.path.join(folder, n)
                break
        if best:
            return best
    return None


def resolve(path, track, worktree):
    """Absolute plan file for a configured `plan:` value (file or folder, relative to the worktree)."""
    full = os.path.expanduser(path)
    if not os.path.isabs(full):
        full = os.path.join(worktree, full)
    if os.path.isdir(full):
        return pick_in_folder(full, track)
    return full
