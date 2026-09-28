"""fleet-verify: trial-merge a PR into a throwaway worktree off base and run the project's checks.

Nothing is ever pushed. The worktree lives under the state dir and is removed in a finally block;
no other worktree is touched. The PR and base are fetched into private refs (refs/fleet-verify/...),
also removed at the end, so concurrent runs never share FETCH_HEAD or origin/<base>.
The gate must never pass falsely: a git failure while scanning, an empty `checks` list and a check
that cannot run all fail the run. Findings from the secret scan name the file and the rule, never the text.
An unknown PR exits 1 with `PR not found` and records nothing (there is no track to blame).
"""
import os
import shutil
import signal
import subprocess
from dataclasses import dataclass

from . import paths, quality, secrets

CHECK_TIMEOUT = 20 * 60
KILL_GRACE = 5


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


def _redact(text):
    for _, rx in secrets.KEY_PATTERNS + [("password", secrets.PASSWORD_RE)]:
        text = rx.sub("[redacted]", text)
    return text


def _tail(text, n=20):
    return _redact("\n".join(text.strip().splitlines()[-n:]))


def _killpg(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def _run_check(cmd, cwd):
    """(ok, detail). Own process group so a timeout also stops what the check started."""
    proc = subprocess.Popen(["bash", "-lc", cmd], cwd=cwd, stdin=subprocess.DEVNULL, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=CHECK_TIMEOUT)
    except subprocess.TimeoutExpired:
        _killpg(proc)
        try:
            out, _ = proc.communicate(timeout=KILL_GRACE)
        except subprocess.TimeoutExpired:  # a daemonised grandchild still holds the pipe: abandon it
            out = ""
            proc.stdout.close()
            proc.wait()
        return False, f"timed out after {CHECK_TIMEOUT}s\n" + _tail(out or "")
    except BaseException:
        _killpg(proc)
        raise
    return proc.returncode == 0, _tail(out or "")


def _diff(wt, *args):
    """git diff that ignores user diff config; None on any failure."""
    r = _git(wt, "-c", "diff.noprefix=false", "-c", "diff.mnemonicprefix=false", "-c", "diff.external=",
             "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "--text",
             "--src-prefix=a/", "--dst-prefix=b/", *args)
    return r.stdout if r.returncode == 0 else None


def _names(wt, span, *flags):
    out = _diff(wt, "--name-only", "-z", *flags, span)
    return None if out is None else [f for f in out.split("\0") if f]


def _scan(wt, span):
    """(hits, error). hits are 'path: rule' (or 'path: secret-looking file'); never the matched text."""
    paths_ = _names(wt, span, "--diff-filter=d")
    if paths_ is None:
        return [], "could not scan (git diff failed)"
    hits = [f"{f}: secret-looking file" for f in paths_ if secrets.is_secret_path(f)]
    for f in paths_:
        text = _diff(wt, span, "--", f":(literal){f}")
        if text is None:
            return [], "could not scan (git diff failed)"
        rules = sorted({x.split(":", 1)[0] for x in secrets.scan_added_lines(text)})
        hits += [f"{f}: {rule}" for rule in rules]
    return hits, None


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


def matching_tracks(p, sha):
    heads = branch_heads(p)
    return [t.name for t in p.tracks.values() if sha and heads.get(t.branch) == sha]


def infer(projects, pr, track=None):
    """(Project, track name) when exactly one track (of one project) has the PR's head sha.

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
        hits += [(q, t) for t in matching_tracks(q, sha) if track in (None, t)]
    if not found:
        raise PRNotFound(f"PR not found: #{pr}")
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise LookupError(f"no project has a track on the head branch of #{pr}; pass --project P")
    if len({q.name for q, _ in hits}) > 1:
        raise LookupError(f"several projects have a track on the head of #{pr}; pass --project P")
    raise LookupError(f"several tracks ({', '.join(t for _, t in hits)}) have the head of #{pr}; "
                      "pass --track T")


def track_of(p, pr):
    """The one track whose branch head equals the PR head, else None."""
    try:
        names = matching_tracks(p, pr_head(p, pr))
    except RuntimeError:
        return None
    return names[0] if len(names) == 1 else None


def _drop_refs(repo, refs):
    for ref in refs:
        _git(repo, "update-ref", "-d", ref)


def _refs_left(repo, refs):
    return [r for r in refs if _git(repo, "rev-parse", "--verify", "--quiet", r).returncode == 0]


def _fetch(p, pr, pr_ref, base_ref, steps):
    """True when both refs are in place and the PR head is the one origin advertises."""
    repo = p.repo
    r = _git(repo, "fetch", "--no-tags", "origin", f"+refs/pull/{pr}/head:{pr_ref}",
             f"+refs/heads/{p.base}:{base_ref}")
    if r.returncode != 0:
        try:
            if pr_head(p, pr) is None:
                raise PRNotFound(f"PR not found: #{pr}")
        except RuntimeError:
            pass
        steps.append(Step("fetch", False, _err(r)))
        return None
    sha = _git(repo, "rev-parse", "--verify", pr_ref).stdout.strip()
    try:
        advertised = pr_head(p, pr)
    except RuntimeError as e:
        steps.append(Step("fetch", False, str(e)))
        return None
    if not sha or sha != advertised:
        steps.append(Step("fetch", False, f"PR #{pr} head changed while fetching; run again"))
        return None
    steps.append(Step("fetch", True, sha[:12]))
    return sha


def _steps(p, pr, steps):
    repo = p.repo
    tag = f"{pr}-{os.getpid()}"
    pr_ref, base_ref = f"refs/fleet-verify/{tag}", f"refs/fleet-verify/{tag}-base"
    try:
        sha = _fetch(p, pr, pr_ref, base_ref, steps)
        if sha is None:
            return
        tmp = os.path.join(paths.state_dir(), "verify", tag)
        wt = os.path.join(tmp, "wt")
        try:
            os.makedirs(tmp, exist_ok=True)
            r = _git(repo, "worktree", "add", "--detach", wt, base_ref)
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
            if merged and not p.checks:
                steps.append(Step("checks", False, "none configured"))
            for cmd in (p.checks if merged else []):
                try:
                    ok, detail = _run_check(cmd, wt)
                except Exception as e:  # the check could not run at all: a failure, not a crash
                    ok, detail = False, f"error: {_redact(repr(e))}"
                steps.append(Step(cmd, ok, detail))
            rev = "HEAD" if merged else sha
            span = f"{base_ref}...{rev}"
            changed = _names(wt, span)
            steps.append(Step("files", changed is not None,
                              "\n".join(changed) if changed is not None else "git diff failed"))
            if merged:
                hits, err = _scan(wt, span)
                steps.append(Step("secrets", not hits and not err, err or "\n".join(hits)))
        finally:
            _git(repo, "worktree", "remove", "--force", wt)
            shutil.rmtree(tmp, ignore_errors=True)
            _git(repo, "worktree", "prune")
            _drop_refs(repo, [pr_ref, base_ref])
            left = [tmp] if os.path.exists(tmp) else []
            left += _refs_left(repo, [pr_ref, base_ref])
            steps.append(Step("cleanup", not left, f"could not remove {', '.join(left)}" if left else ""))
    finally:
        _drop_refs(repo, [pr_ref, base_ref])


def verify(p, pr, track=None) -> list:
    """Steps for PR `pr`; records the outcome in verify.jsonl. Raises PRNotFound for an unknown PR."""
    steps = []
    _steps(p, pr, steps)
    if track is None:
        track = track_of(p, pr)
    quality.record_verify(p.name, pr, track, all(s.ok for s in steps))
    return steps


def render(steps) -> list:
    """One line per step, then the changed-file list last."""
    lines, files = [], []
    for s in steps:
        if s.name == "files":
            files = [f"{'✓' if s.ok else '✗'} files ({len(s.detail.splitlines())})" if s.ok
                     else f"✗ files — {s.detail}"]
            if s.ok:
                files += ["  " + f for f in s.detail.splitlines()]
            continue
        lines.append(f"{'✓' if s.ok else '✗'} {s.name}")
        if not s.ok and s.detail:
            lines[-1] += " — " + s.detail.splitlines()[0]
            lines += ["    " + d for d in s.detail.splitlines()[1:]]
    return lines + files
