"""Pool Stop and SessionStart hooks: claim the next task and hand the lane its card.

Hooks never write to stdout except the JSON dict the CLI prints, and carry no pane text.
A hook never creates or migrates the queue and is bounded end to end (DB_WAIT_S per lock wait, HOOK_DEADLINE_S
overall via SIGALRM in cli). With pool.yaml `mode: shadow` both hooks return nothing. A `changes` task whose lane
worktree HEAD differs from the reviewed head_sha is not handed out again: the lane already pushed fixes."""
import json
import os
import re
import sqlite3
import subprocess
import time

from .. import paths
from . import config, queue

CARD_MAX = 1500
DB_WAIT_S = 2  # a hook must not hang a lane on a busy queue; the whole hook has HOOK_DEADLINE_S (cli: SIGALRM)
HOOK_DEADLINE_S = 3
GIT_WAIT_S = 2
_DEFAULT_TEMPLATE = (
    "# Task $ID: $TITLE\n\nPlan: $PLAN_PATH ($HEADING)\nRepo: $REPO. Branch from origin/main.\n"
    "PR title must start with \"$ID: \". Rules: one PR per task; do not merge or approve; keep to the plan's scope.\n"
    "$FINDINGS\nWhen the PR is open, end your turn; the queue gives you the next task.\n")


def _template() -> str:
    """share/pool/card.md: PREFIX/share/agent-fleet/pool when installed, <repo>/share/pool in a checkout
    (paths.share_dir() is the first or the repo root); the built-in text when neither is readable."""
    root = paths.share_dir()
    for p in (os.path.join(root, "pool", "card.md"), os.path.join(root, "share", "pool", "card.md")):
        try:
            with open(p) as f:
                return f.read()
        except OSError:
            continue
    return _DEFAULT_TEMPLATE


def _clip(s, n):
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[:max(n - 3, 0)] + "..."


def _findings_text(note) -> str:
    if note is None:
        return ""
    try:
        data = json.loads(note)
    except (ValueError, TypeError):
        data = note
    if data is None:
        return ""
    if isinstance(data, list):
        items = [str(x.get("text") or x.get("finding") or x) if isinstance(x, dict) else str(x) for x in data
                 if x is not None]
        return "\n".join("- " + " ".join(i.split()) for i in items if i.strip())
    return " ".join(str(data).split())


_FIELDS = re.compile(r"\$(ID|TITLE|PLAN_PATH|HEADING|REPO|FINDINGS)\b")


def _render(vals):
    """Single-pass substitution: text inserted for one field is never scanned for the others."""
    return _FIELDS.sub(lambda m: vals[m.group(1)], _template())


def card(task_row, cfg) -> str:
    """The task card, at most CARD_MAX chars. The variable parts (title, paths, findings) are shrunk to fit;
    the template's own text, footer included, is kept."""
    gh = ((cfg or {}).get("repos") or {}).get(task_row["repo"])
    repo = task_row["repo"] or ""
    if isinstance(gh, dict) and gh.get("gh"):
        repo = "%s (%s)" % (repo, gh["gh"])
    limits = {"ID": 60, "TITLE": 200, "PLAN_PATH": 200, "HEADING": 200, "REPO": 100}
    raw = {"ID": task_row["id"], "TITLE": task_row["title"], "PLAN_PATH": task_row["plan_path"],
           "HEADING": task_row["heading"], "REPO": repo}
    body = _findings_text(task_row["note"]) if task_row["state"] == "changes" else ""
    head = "Review asked for changes. Fix these first:\n"
    for _ in range(12):
        vals = {k: _clip(raw[k], limits[k]) for k in raw}
        vals["FINDINGS"] = ""
        if body:
            room = CARD_MAX - len(_render(vals)) - len(head)
            if room > 20:
                vals["FINDINGS"] = head + (body if len(body) <= room else body[:room - 3] + "...")
        text = _render(vals)
        if len(text) <= CARD_MAX:
            return text
        for k in limits:  # template plus fixed fields too long: halve the variable fields and retry
            limits[k] = max(limits[k] // 2, 10)
    return text[:CARD_MAX]


def write_card(lane_cwd, text) -> None:
    """Atomic write of <cwd>/.claude/task-card.md that never follows a symlink."""
    d = os.path.join(lane_cwd, ".claude")
    if os.path.islink(d):
        raise OSError("refusing to write through symlinked %s" % d)
    paths.private_dir(d)
    tmp = os.path.join(d, ".task-card.%d.tmp" % os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, os.path.join(d, "task-card.md"))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _same_or_inside(cwd, root) -> bool:
    cwd, root = os.path.realpath(os.path.expanduser(cwd)), os.path.realpath(os.path.expanduser(root))
    return cwd == root or cwd.startswith(root.rstrip("/") + "/")


def lane_root(cfg, cwd):
    """(lane, root dir for its .claude) for a cwd inside a configured lane worktree, else (None, None)."""
    if not cwd:
        return None, None
    for name, spec in (cfg.get("lanes") or {}).items():
        wt = spec.get("worktree") if isinstance(spec, dict) else None
        if wt:
            if _same_or_inside(cwd, wt):
                return name, os.path.expanduser(wt)
        elif os.path.basename(os.path.normpath(cwd)) == name:  # fallback only when no worktree is configured
            return name, cwd
    return None, None


def lane_for(cfg, cwd):
    return lane_root(cfg, cwd)[0]


def _hooks_json():
    return os.path.join(queue.pool_dir(), "hooks.json")


def _last_card(lane):
    try:
        with open(_hooks_json()) as f:
            return (json.load(f) or {}).get(lane)
    except (OSError, ValueError, AttributeError):
        return None


def _remember(lane, text) -> None:
    try:
        with open(_hooks_json()) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data[lane] = text
    tmp = _hooks_json() + ".%d.tmp" % os.getpid()
    with paths.open_private(tmp) as f:
        json.dump(data, f)
    os.replace(tmp, _hooks_json())


def log_error(what, e) -> None:
    try:
        with paths.open_private(os.path.join(queue.pool_dir(), "hooks.log"), "a") as f:
            f.write("%d %s: %s: %s\n" % (time.time(), what, type(e).__name__, str(e)[:200]))
    except BaseException:
        pass


def _git(root, *args):
    """(returncode, stdout) of `git -C root ...`, or None when git cannot run or times out (never an error)."""
    try:
        r = subprocess.run(["git", "-C", root, *args], capture_output=True, text=True, timeout=GIT_WAIT_S,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.returncode, r.stdout.strip()


def _worktree_head(root):
    """git HEAD of the lane worktree, or None when git cannot say (never an error)."""
    r = _git(root, "rev-parse", "HEAD")
    return r[1] if r and r[0] == 0 and r[1] else None


def _fixes_pushed(root, reviewed):
    """True when the lane has moved past the reviewed commit AND those commits are pushed: HEAD differs from
    `reviewed`, the reviewed commit is an ancestor of HEAD (so it is the same line of work, not another branch),
    and HEAD has no commits missing from its upstream. False on any doubt: no upstream, a git failure, a local
    unpushed commit, another branch.

    Limitation: this does not know that the pushed commits are on the PR's branch, only that they extend the
    reviewed commit and are on whatever branch the worktree tracks. A rebase or force-push of the PR branch
    (reviewed commit no longer an ancestor) also gives False; ghsync then moves the task on from the new PR head."""
    head = _worktree_head(root)
    if not head or head == reviewed:
        return False
    unpushed = _git(root, "rev-list", "--count", "@{u}..HEAD")
    if not unpushed or unpushed[0] != 0 or unpushed[1] != "0":
        return False  # no upstream, git failed, or the new commits are local only
    anc = _git(root, "merge-base", "--is-ancestor", reviewed, head)
    return bool(anc) and anc[0] == 0


def stop_hook(payload, now):
    started = time.monotonic()
    cfg = config.load()
    cwd = payload.get("cwd")
    lane, root = lane_root(cfg, cwd)
    if lane is None or not config.is_live(cfg) or os.path.exists(os.path.join(queue.pool_dir(), "paused")):
        return None
    db = None
    try:
        db = queue.open_current(timeout=DB_WAIT_S)  # no create, no migration, bounded waits
        if db is None or time.monotonic() - started > HOOK_DEADLINE_S:
            return None
        held = queue.held_by(db, lane)
        row = next((r for r in held if r["state"] == "changes"), None)
        if row is not None and row["head_sha"]:
            if root and _fixes_pushed(root, row["head_sha"]):
                return None  # the lane already pushed new work after the review: let it stop, ghsync moves it on
        if row is None:
            if any(r["state"] == "claimed" for r in held):
                return None  # still working (or asking a question); the idle timer covers silence
            if time.monotonic() - started > HOOK_DEADLINE_S:
                return None
            repos = (cfg["lanes"][lane] or {}).get("repos") or []
            row = queue.claim(db, lane, repos, now)  # same call as the push fallback: idempotent per lane
            if row is None:
                return None
        text = card(row, cfg)
    except sqlite3.OperationalError as e:  # queue busy: let the lane stop rather than hang it
        log_error("hook stop db", e)
        return None
    finally:
        if db is not None:
            db.close()
    if payload.get("stop_hook_active") and text == _last_card(lane):
        return None
    # the claim is committed: a failed side file must not lose the card
    for what, fn in (("write_card", lambda: write_card(root, text)), ("remember", lambda: _remember(lane, text))):
        try:
            fn()
        except Exception as e:
            log_error("hook stop " + what, e)
    return {"decision": "block", "reason": text}


def _card_is_stale(text) -> bool:
    """True when the card names a task the queue says is no longer being worked on (PR open, merged, dropped, back in
    the queue). Re-injecting it would make the lane redo finished work. An unreadable queue or an unknown id keeps the card."""
    m = re.match(r"\s*# Task (\S+):", text)
    if not m:
        return False
    try:
        db = queue.open_current(timeout=DB_WAIT_S)
        if db is None:
            return False
        try:
            row = queue.get(db, m.group(1))
        finally:
            db.close()
    except Exception:
        return False
    return bool(row) and row["state"] not in ("claimed", "changes")


def session_start_hook(payload):
    if payload.get("source") not in ("compact", "clear", "resume"):
        return None
    cwd = payload.get("cwd")
    cfg = config.load()
    _, root = lane_root(cfg, cwd)
    if not root or not config.is_live(cfg):
        return None
    try:
        with open(os.path.join(root, ".claude", "task-card.md")) as f:
            text = f.read()
    except OSError:
        return None
    if not text.strip():
        return None
    if _card_is_stale(text):
        return None
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}
