"""fleet-verify: trial-merge a PR into a throwaway worktree off base and run the project's checks.

Nothing is ever pushed. The worktree lives under the state dir and is removed in a finally block;
no other worktree is touched. Findings from the secret scan name the file and the rule, never the text.
"""
import os
import re
import shutil
import signal
import subprocess
from dataclasses import dataclass

from . import paths, quality, secrets

CHECK_TIMEOUT = 20 * 60


class PRNotFound(Exception):
    pass


@dataclass
class Step:
    name: str
    ok: bool
    detail: str = ""


def _git(cwd, *args):
    return subprocess.run(["git", "-C", cwd, "-c", "core.quotepath=off", *args], capture_output=True,
                          text=True, stdin=subprocess.DEVNULL)


def _err(r):
    return (r.stderr or r.stdout).strip()


def _tail(text, n=20):
    return "\n".join(text.strip().splitlines()[-n:])


def _run_check(cmd, cwd):
    """(ok, detail). Own process group so a timeout also stops what the check started."""
    proc = subprocess.Popen(["bash", "-lc", cmd], cwd=cwd, stdin=subprocess.DEVNULL, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=CHECK_TIMEOUT)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        out, _ = proc.communicate()
        return False, f"timed out after {CHECK_TIMEOUT}s\n" + _tail(out or "")
    except BaseException:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        raise
    return proc.returncode == 0, _tail(out or "")


def _scan(wt, base, rev):
    """Failure text for secret-looking files and added lines; file and rule only."""
    r = _git(wt, "diff", "--no-color", f"origin/{base}...{rev}")
    hits, path, chunks = [], None, {}
    for line in (r.stdout if r.returncode == 0 else "").splitlines():
        if line.startswith("+++ "):
            path = line[4:][2:] if line.startswith("+++ b/") else None
        elif path is not None:
            chunks.setdefault(path, []).append(line)
    for path, lines in chunks.items():
        rules = sorted({f.split(":", 1)[0] for f in secrets.scan_added_lines("\n".join(lines))})
        hits += [f"{path}: {rule}" for rule in rules]
    return hits


def pr_head(p, pr):
    """Sha of refs/pull/<pr>/head on origin; None when absent; raises RuntimeError when origin fails."""
    r = _git(p.repo, "ls-remote", "origin", f"refs/pull/{pr}/head")
    if r.returncode != 0:
        raise RuntimeError(_err(r))
    return r.stdout.split()[0] if r.stdout.split() else None


def branch_heads(p):
    r = _git(p.repo, "ls-remote", "--heads", "origin")
    heads = {}
    for line in r.stdout.splitlines() if r.returncode == 0 else []:
        sha, _, ref = line.partition("\t")
        heads[ref.removeprefix("refs/heads/")] = sha
    return heads


def infer(projects, pr):
    """(Project, track name) when exactly one project has a track on the PR's head branch.

    Raises PRNotFound when no project's origin has the PR, LookupError with a message otherwise.
    """
    found, hits = False, []
    for q in projects:
        try:
            sha = pr_head(q, pr)
        except RuntimeError:
            continue
        if not sha:
            continue
        found = True
        heads = branch_heads(q)
        for t in q.tracks.values():
            if heads.get(t.branch) == sha:
                hits.append((q, t.name))
                break
    if not found:
        raise PRNotFound(f"PR not found: #{pr}")
    if len(hits) != 1:
        raise LookupError(f"{'several projects have' if hits else 'no project has a track on'} "
                          f"the head branch of #{pr}; pass --project P")
    return hits[0]


def track_of(p, pr):
    """Track name whose branch head equals the PR head, else None."""
    try:
        sha = pr_head(p, pr)
    except RuntimeError:
        return None
    heads = branch_heads(p)
    return next((t.name for t in p.tracks.values() if sha and heads.get(t.branch) == sha), None)


def _steps(p, pr, steps):
    repo, base = p.repo, p.base
    r = _git(repo, "fetch", "origin", f"pull/{pr}/head", f"+refs/heads/{base}:refs/remotes/origin/{base}")
    if r.returncode != 0:
        try:
            if pr_head(p, pr) is None:
                raise PRNotFound(f"PR not found: #{pr}")
        except RuntimeError:
            pass
        steps.append(Step("fetch", False, _err(r)))
        return
    sha = _git(repo, "rev-parse", "FETCH_HEAD").stdout.strip()
    steps.append(Step("fetch", True, sha[:12]))

    tmp = os.path.join(paths.state_dir(), "verify", f"{pr}-{os.getpid()}")
    wt = os.path.join(tmp, "wt")
    try:
        os.makedirs(tmp, exist_ok=True)
        r = _git(repo, "worktree", "add", "--detach", wt, f"origin/{base}")
        if r.returncode != 0:
            steps.append(Step("worktree", False, _err(r)))
            return
        steps.append(Step("worktree", True, wt))
        r = _git(wt, "merge", "--no-edit", sha)
        merged = r.returncode == 0
        if merged:
            steps.append(Step("merge", True))
        else:
            files = _git(wt, "diff", "--name-only", "--diff-filter=U").stdout.split()
            _git(wt, "merge", "--abort")
            steps.append(Step("merge", False, "conflict in " + ", ".join(files) if files else _err(r)))
        if merged:
            for cmd in p.checks:
                ok, detail = _run_check(cmd, wt)
                steps.append(Step(cmd, ok, detail))
        rev = "HEAD" if merged else sha
        changed = _git(wt, "diff", "--name-only", f"origin/{base}...{rev}").stdout.split("\n")
        changed = [f for f in changed if f]
        steps.append(Step("files", True, "\n".join(changed)))
        if merged:
            bad = [f"{f}: secret-looking file" for f in changed if secrets.is_secret_path(f)]
            bad += _scan(wt, base, rev)
            steps.append(Step("secrets", not bad, "\n".join(bad)))
    finally:
        _git(repo, "worktree", "remove", "--force", wt)
        shutil.rmtree(tmp, ignore_errors=True)
        _git(repo, "worktree", "prune")
        gone = not os.path.exists(tmp)
        steps.append(Step("cleanup", gone, "" if gone else f"could not remove {tmp}"))


def verify(p, pr, track=None) -> list:
    """Steps for PR `pr`; records the outcome in verify.jsonl. Raises PRNotFound for an unknown PR."""
    steps = []
    _steps(p, pr, steps)
    if track is None:
        track = track_of(p, pr)
    quality.record_verify(p.name, pr, track, all(s.ok for s in steps))
    return steps


def render(steps) -> list:
    lines = []
    for s in steps:
        if s.name == "files":
            files = s.detail.splitlines()
            lines.append(f"✓ files ({len(files)})")
            lines += ["  " + f for f in files]
            continue
        lines.append(f"{'✓' if s.ok else '✗'} {s.name}")
        if not s.ok and s.detail:
            lines[-1] += " — " + s.detail.splitlines()[0]
            lines += ["    " + d for d in s.detail.splitlines()[1:]]
    return lines
