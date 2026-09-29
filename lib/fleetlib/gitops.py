"""Git helpers: run git in a repo, ensure a track's worktree exists."""
import os
import subprocess


class GitError(Exception):
    pass


def git(repo, *args, check=False):
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if check and r.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {(r.stderr or r.stdout).strip()}")
    return r


def _ref_exists(repo, ref):
    return git(repo, "rev-parse", "--verify", "--quiet", ref).returncode == 0


def worktrees(repo):
    """Real paths of the repo's worktrees (the main one included)."""
    r = git(repo, "worktree", "list", "--porcelain")
    return [os.path.realpath(l.split(" ", 1)[1]) for l in r.stdout.splitlines() if l.startswith("worktree ")]


EXCLUDE_LINE = ".claude/worktrees/"


def _exclude_worktrees(repo):
    """Keep `git add -A` in the main checkout from adding the track worktrees (idempotent)."""
    exclude_line(repo, EXCLUDE_LINE)


def exclude_line(repo, line):
    """Add one line to the repo's shared info/exclude (idempotent; errors are ignored)."""
    r =git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if r.returncode != 0:
        return
    path = os.path.join(r.stdout.strip(), "info", "exclude")
    try:
        try:
            with open(path) as f:
                text = f.read()
        except FileNotFoundError:
            text = ""
        if line in text.splitlines():
            return
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as f:
            f.write(("\n" if text and not text.endswith("\n") else "") + line + "\n")
    except OSError:
        pass


def ensure_worktree(p, t):
    """(path, created). Reuses a valid worktree; never removes anything."""
    from .project import worktree_path
    repo, path = p.repo, worktree_path(p, t)
    _exclude_worktrees(repo)
    git(repo, "fetch", "origin")  # offline or no origin: carry on with what is local
    if os.path.lexists(path):
        if os.path.realpath(path) in worktrees(repo):
            return path, False
        raise GitError(f"{path} exists but is not a worktree of {repo} (not a worktree); "
                       "move or remove it yourself, nothing was deleted")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    remote, local = f"refs/remotes/origin/{t.branch}", f"refs/heads/{t.branch}"
    if _ref_exists(repo, local):
        cmd = ["worktree", "add", path, t.branch]
    elif _ref_exists(repo, remote):
        cmd = ["worktree", "add", "--track", "-b", t.branch, path, "origin/" + t.branch]
    else:
        cmd = ["worktree", "add", "--no-track", "-b", t.branch, path, "origin/" + p.base]
    try:
        git(repo, *cmd, check=True)
    except GitError as e:
        if os.path.realpath(path) in worktrees(repo):
            raise GitError(f"{path} is registered as a worktree but missing on disk; run: git worktree prune "
                           f"(in {repo}), then launch again") from e
        raise
    return path, True
