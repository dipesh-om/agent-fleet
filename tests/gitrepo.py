"""Temp git repos for tests: a bare origin plus a clone with a `base` branch.

Git identity comes from the environment, never from global git config.
"""
import os
import subprocess

IDENT = {
    "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
}


def git(repo, *args, check=True):
    env = dict(os.environ, **IDENT)
    return subprocess.run(["git", "-C", repo, *args], env=env, capture_output=True, text=True, check=check)


def commit_file(repo, path, text, msg):
    full = os.path.join(repo, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w") as f:
        f.write(text)
    git(repo, "add", "--", path)
    git(repo, "commit", "-q", "-m", msg)
    return git(repo, "rev-parse", "HEAD").stdout.strip()


class GitRepo:
    """origin (bare) and clone (working repo) under `root`; clone has `base` pushed to origin."""

    def __init__(self, root, clone_name="clone", base="base"):
        self.base = base
        self.origin = os.path.join(root, "origin.git")
        self.clone = os.path.join(root, clone_name)
        os.makedirs(root, exist_ok=True)
        subprocess.run(["git", "init", "-q", "--bare", "-b", base, self.origin], check=True,
                       env=dict(os.environ, **IDENT))
        subprocess.run(["git", "clone", "-q", self.origin, self.clone], check=True,
                       env=dict(os.environ, **IDENT), capture_output=True)
        git(self.clone, "checkout", "-q", "-B", base)
        commit_file(self.clone, "README.md", "hello\n", "initial")
        git(self.clone, "push", "-q", "-u", "origin", base)

    def git(self, *args, check=True):
        return git(self.clone, *args, check=check)

    def make_pr_ref(self, n, branch):
        """Write refs/pull/<n>/head in the bare origin, pointing at `branch` there."""
        sha = git(self.origin, "rev-parse", branch).stdout.strip()
        git(self.origin, "update-ref", f"refs/pull/{n}/head", sha)
        return sha

    def push_branch(self, branch, path="feature.txt", text="x\n"):
        """Create `branch` off base in a scratch clone-side checkout, push it to origin, and go back."""
        git(self.clone, "checkout", "-q", "-B", branch, self.base)
        sha = commit_file(self.clone, path, text, "work on " + branch)
        git(self.clone, "push", "-q", "origin", branch)
        git(self.clone, "checkout", "-q", self.base)
        git(self.clone, "branch", "-q", "-D", branch)
        return sha

    def worktrees(self):
        out = git(self.clone, "worktree", "list", "--porcelain").stdout
        return [l.split(" ", 1)[1] for l in out.splitlines() if l.startswith("worktree ")]


def init_repo(path):
    """A plain repo at `path` (no origin)."""
    os.makedirs(path, exist_ok=True)
    subprocess.run(["git", "init", "-q", path], check=True, env=dict(os.environ, **IDENT), capture_output=True)
    return path


def commit_file_at(repo, path, text, msg, ts):
    """Like commit_file, with author and committer date fixed to unix time `ts`."""
    full = os.path.join(repo, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w") as f:
        f.write(text)
    when = "%d +0000" % ts
    env = dict(os.environ, **IDENT, GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when)
    subprocess.run(["git", "-C", repo, "add", "--", path], env=env, check=True)
    subprocess.run(["git", "-C", repo, "commit", "-q", "-m", msg], env=env, check=True, capture_output=True)
    return subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], env=env, capture_output=True,
                          text=True, check=True).stdout.strip()
