"""fleet-rebase: rebase a branch that has no running session onto the project's base.

Only the rebased branch is ever force-pushed (with an explicit lease); base and main never are.
"""
import os
import shutil
import subprocess
import tempfile

from . import gitops, paths, project, supervisor

CHECK_TIMEOUT = 20 * 60
PROTECTED = ("main",)
MAX_STOPS = 500


class RebaseError(Exception):
    pass


def _run(cwd, *args, env=None, text=True):
    e = dict(os.environ, **(env or {}))
    return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=text,
                          stdin=subprocess.DEVNULL, env=e)


def _out(cwd, *args):
    r = _run(cwd, *args)
    if r.returncode != 0:
        raise RebaseError(f"git {' '.join(args)}: {(r.stderr or r.stdout).strip()}")
    return r.stdout.strip()


def _tail(text, n=20):
    return text.strip().splitlines()[-n:]


def push_lease(cwd, base, branch, sha):
    """Force-push HEAD to origin/<branch>, only if origin still has `sha`. Never for base or main."""
    if branch == base or branch in PROTECTED:
        raise RebaseError(f"refusing to force-push {branch}")
    r = _run(cwd, "push", f"--force-with-lease={branch}:{sha}", "origin", f"HEAD:refs/heads/{branch}")
    if r.returncode != 0:
        err = (r.stderr or r.stdout).strip()
        if "stale info" in err or "rejected" in err or "lease" in err:
            raise RebaseError(f"origin/{branch} moved since it was fetched; nothing was overwritten")
        raise RebaseError(f"push failed: {err}")


def running_track(p, branch):
    tracks = {t.name for t in p.tracks.values() if t.branch == branch}
    for s in supervisor.all_sessions():
        if s.get("kind") == "track" and s.get("project") == p.name and s.get("track") in tracks \
                and s.get("enabled", True):
            return s["track"]
    return None


def owner_of(p, branch, path):
    for t in p.tracks.values():
        if t.branch == branch:
            continue
        r = _run(p.repo, "log", f"origin/{p.base}..origin/{t.branch}", "--name-only", "--format=")
        if r.returncode == 0 and path in r.stdout.splitlines():
            return t.name
    return "unknown"


def _resolve_notes(wt, path):
    """Keep both sides of a conflicted notes file (merge-file --union over stages 1/2/3)."""
    stages = []  # bytes end to end: no decoding, CRLF and odd encodings stay as they are
    for n in (1, 2, 3):
        r = _run(wt, "show", f":{n}:{path}", text=False)
        if r.returncode != 0:
            if n == 1:  # added on both sides: no common ancestor
                stages.append(b"")
                continue
            return False
        stages.append(r.stdout)
    tmp = tempfile.mkdtemp(prefix="fleet-merge-")
    try:
        files = []
        for name, data in zip(("base", "ours", "theirs"), stages):
            fp = os.path.join(tmp, name)
            with open(fp, "wb") as f:
                f.write(data)
            files.append(fp)
        r = subprocess.run(["git", "merge-file", "--union", "-p", files[1], files[0], files[2]],
                           capture_output=True)
        if r.returncode < 0 or r.returncode > 127:
            return False
        with open(os.path.join(wt, path), "wb") as f:
            f.write(r.stdout)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return _run(wt, "add", "--", path).returncode == 0


def _do_rebase(p, wt, branch):
    notes = {os.path.normpath(n) for n in p.notes}
    try:
        _resolve_stops(p, wt, branch, notes)
    except BaseException:
        _run(wt, "rebase", "--abort")  # never leave a rebase in progress, whatever went wrong
        raise


def _resolve_stops(p, wt, branch, notes):
    r = _run(wt, "rebase", f"origin/{p.base}")
    for _ in range(MAX_STOPS):
        if r.returncode == 0:
            return
        conflicted = _out(wt, "diff", "--name-only", "--diff-filter=U").splitlines()
        bad = [f for f in conflicted if os.path.normpath(f) not in notes]
        if not conflicted or bad:
            if bad:
                raise RebaseError(f"conflict in {bad[0]} (owned by {owner_of(p, branch, bad[0])})")
            raise RebaseError("rebase failed: " + " ".join(_tail(r.stderr or r.stdout, 3)))
        for f in conflicted:
            if not _resolve_notes(wt, f):
                raise RebaseError(f"conflict in {f} (owned by {owner_of(p, branch, f)})")
        r = _run(wt, "rebase", "--continue", env={"GIT_EDITOR": "true"})
    raise RebaseError("rebase did not finish")


def _checks(p, wt):
    for cmd in p.checks:
        try:
            r = subprocess.run(["bash", "-lc", cmd], cwd=wt, capture_output=True, text=True,
                               stdin=subprocess.DEVNULL, timeout=CHECK_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise RebaseError(f"check failed: {cmd} (timed out after 20 minutes); nothing was pushed")
        if r.returncode != 0:
            from .verify import _redact  # secrets in check output must not reach the report
            tail = "\n".join(l[:300] for l in _tail(_redact(r.stdout + "\n" + r.stderr)))[-4000:]
            raise RebaseError(f"check failed: {cmd} (exit {r.returncode}); nothing was pushed\n{tail}")


def _rebase_dir():
    d = os.path.join(paths.state_dir(), "rebase")
    os.makedirs(d, exist_ok=True)
    return d


def _unsafe_to_reset(p, wt, branch, new_tip):
    """Why `reset --hard` must not run now (the worktree was used meanwhile), or ''."""
    if _run(wt, "symbolic-ref", "--short", "HEAD").stdout.strip() != branch:
        return f"{wt} is no longer on {branch}"
    if _run(wt, "rev-parse", "HEAD").stdout.strip() != new_tip:
        return f"{branch} moved while the checks ran"
    who = running_track(p, branch)
    if who:
        return f"{who} is running"
    return ""


def _rebase(p, branch, lines):
    if branch == p.base or branch in PROTECTED:
        raise RebaseError(f"refusing to rebase {branch}: it is a base branch")
    track = next((t for t in p.tracks.values() if t.branch == branch), None)
    if track is None:
        raise RebaseError(f"{branch} is not a track branch of {p.name}")
    who = running_track(p, branch)
    if who:
        raise RebaseError(f"{who} is running — tell it to rebase instead")
    repo = p.repo
    r = _run(repo, "fetch", "origin")
    if r.returncode != 0:
        raise RebaseError("git fetch origin: " + (r.stderr or r.stdout).strip())
    r = _run(repo, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}")
    if r.returncode != 0:
        raise RebaseError(f"{branch} is not on origin")
    lease = r.stdout.strip()
    _out(repo, "rev-parse", "--verify", f"refs/remotes/origin/{p.base}")

    wt = project.worktree_path(p, track)
    tmp = None
    old_tip = None
    try:
        if wt and os.path.realpath(wt) in gitops.worktrees(repo):
            if _out(wt, "status", "--porcelain"):
                raise RebaseError(f"{wt} has uncommitted changes; commit or stash them first")
            head = _run(wt, "symbolic-ref", "--short", "HEAD").stdout.strip()
            if head != branch:
                raise RebaseError(f"{wt} is on '{head or 'a detached HEAD'}', not {branch}")
            if _run(wt, "merge-base", "--is-ancestor", lease, "HEAD").returncode != 0:
                raise RebaseError(f"{branch} in {wt} is behind origin (or has diverged); update it first")
            old_tip = _out(wt, "rev-parse", "HEAD")
        else:
            tmp = tempfile.mkdtemp(prefix="w-", dir=_rebase_dir())
            wt = os.path.join(tmp, "wt")
            _out(repo, "worktree", "add", "--detach", wt, lease)
        _do_rebase(p, wt, branch)
        new_tip = _out(wt, "rev-parse", "HEAD")
        try:
            _checks(p, wt)
            push_lease(wt, p.base, branch, lease)
        except RebaseError as e:
            if old_tip:
                unsafe = _unsafe_to_reset(p, wt, branch, new_tip)
                if unsafe:
                    raise RebaseError(f"{e}\nlocal branch not restored: {unsafe}") from e
                if _run(wt, "reset", "--hard", old_tip).returncode == 0:
                    raise RebaseError(f"{e}\nlocal branch restored to {old_tip}") from e
            raise
        lines.append(f"rebased {branch} onto origin/{p.base} and pushed")
    finally:
        if tmp:
            _run(repo, "worktree", "remove", "--force", wt)
            shutil.rmtree(tmp, ignore_errors=True)


def rebase(p, branch):
    """(ok, lines). Expected refusals and failures are returned, not raised."""
    lines = []
    try:
        _rebase(p, branch, lines)
    except (RebaseError, gitops.GitError) as e:
        return False, str(e).splitlines() or ["failed"]
    except Exception as e:  # report, never a traceback
        return False, [f"unexpected error: {e!r}"]
    return True, lines
