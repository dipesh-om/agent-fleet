"""fleet-verify: trial-merge a PR into a throwaway worktree off base and run the project's checks.

Nothing is ever pushed. The worktree lives under the state dir and is removed in a finally block;
no other worktree is touched. The PR and base are fetched into private refs (refs/fleet-verify/...),
also removed at the end, so concurrent runs never share FETCH_HEAD or origin/<base>.
The gate must never pass falsely: a git failure while scanning, an empty `checks` list and a check
that cannot run all fail the run. The secret scan is a pattern scan (not a guarantee that nothing sensitive is present). Its findings name the file and the rule, never the text.
`together` (fleet-verify --together) merges several track PRs in order onto base and checks the whole;
it records nothing in verify.jsonl, so quality never counts a combined run against one track.
An unknown PR exits 1 with `PR not found` and records nothing (there is no track to blame).
"""
import os
import re
import shutil
import signal
import subprocess
from dataclasses import dataclass

from . import paths, process, quality, secrets, supervisor, transcript

CHECK_TIMEOUT = 20 * 60
DIFF_TIMEOUT = 60
KILL_GRACE = 5


class PRNotFound(Exception):
    pass


class NotTrackPR(LookupError):
    """The PR head is not the head of a track branch on origin (a fork or a stranger's branch)."""


@dataclass
class Step:
    name: str
    ok: bool
    detail: str = ""
    nonrecord: bool = False  # a failure of fleet-verify itself: shown, but not counted against the track
    note: str = ""  # an extra plain line printed after the step when it fails (the process hold)


def _git(cwd, *args, timeout=None):
    return subprocess.run(["git", "-C", cwd, "-c", "core.quotepath=off", *args], capture_output=True,
                          text=True, stdin=subprocess.DEVNULL, timeout=timeout)


def _err(r):
    return (r.stderr or r.stdout).strip()


PEM_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY[A-Z ]*-----.*?(?:-----END [A-Z ]*PRIVATE KEY[A-Z ]*-----|\Z)", re.S)
ASSIGN_RE = re.compile(r"""(?<![A-Za-z0-9])(?:password|passwd|pwd|secret|token|api[_-]?key)[\w-]*["']?[ \t]*[:=][ \t]*"""
                       r"""(?:"[^"\n]*"|'[^'\n]*'|\S+)""", re.I)


def _redact(text):
    text = PEM_RE.sub("[redacted]", text)
    for _, rx in secrets.KEY_PATTERNS + [("password", secrets.PASSWORD_RE), ("assignment", ASSIGN_RE)]:
        text = rx.sub("[redacted]", text)
    return text


def _tail(text, n=20):
    """Last n lines, redacted first so a key block cut by the tail cannot leak its body."""
    return "\n".join(_redact(text).strip().splitlines()[-n:])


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
             "--src-prefix=a/", "--dst-prefix=b/", *args, timeout=DIFF_TIMEOUT)
    return r.stdout if r.returncode == 0 else None


def _names(wt, span, *flags):
    out = _diff(wt, "--name-only", "-z", *flags, span)
    return None if out is None else [f for f in out.split("\0") if f]


def _scan(wt, span):
    """(hits, error). hits are 'path: rule' (or 'path: secret-looking file'); never the matched text."""
    try:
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
    except subprocess.TimeoutExpired:
        return [], "could not scan (timed out)"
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


def _fetch(p, pr, pr_ref, base_ref, steps, track=None):
    """True when both refs are in place and the PR head is the one origin advertises."""
    repo = p.repo
    # --refmap= stops git's opportunistic update of refs/remotes/origin/*; nothing but the private refs moves
    r = _git(repo, "fetch", "--no-tags", "--no-write-fetch-head", "--refmap=", "origin",
             f"+refs/pull/{pr}/head:{pr_ref}", f"+refs/heads/{p.base}:{base_ref}")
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
    owners = matching_tracks(p, sha)
    if not owners or (track is not None and track not in owners):
        # checks run the PR's code: only ever a track's own branch, never a fork or a stranger's
        raise NotTrackPR(f"PR #{pr} is not a track's PR: its head is not the head of "
                         + (f"track '{track}'" if track else "any track branch") + " on origin; refusing to run checks")
    steps.append(Step("fetch", True, sha[:12]))
    return sha


def _branch_time(wt, base_ref, sha):
    """Commit time (epoch seconds) of the merge-base of base and the PR head; None when unknown."""
    mb = _git(wt, "merge-base", base_ref, sha)
    if mb.returncode != 0 or not mb.stdout.strip():
        return None
    t = _git(wt, "show", "-s", "--format=%ct", mb.stdout.strip())
    try:
        when = float(t.stdout.strip()) if t.returncode == 0 else None
    except ValueError:
        return None
    # a rebase moves the merge-base forward but keeps author dates: the earliest of them is the real start
    authored = _git(wt, "log", "--format=%at", f"{base_ref}..{sha}")
    for x in authored.stdout.split() if authored.returncode == 0 else []:
        if x.isdigit() and (when is None or float(x) < when):
            when = float(x)
    return when


def _process_step(p, track, wt, base_ref, sha):
    """The `process` step: safety refusals in the track's transcripts since the PR branched."""
    try:
        track = track or (matching_tracks(p, sha) or [None])[0]
        cwds = []
        if track:
            try:
                rec = supervisor.get(f"{p.name}/{track}")
            except Exception:
                rec = None
            if rec and rec.get("cwd"):
                cwds.append((rec["cwd"], rec.get("session_id")))
            from .project import worktree_path
            cwds.append((worktree_path(p, track), None))
        files = []
        for cwd, sid in cwds:
            files += [f for f in transcript.session_files(cwd, sid) if f not in files]
        res = process.check(files, _branch_time(wt, base_ref, sha), redact=_redact)
        ok, text = process.line(res)
        return Step("process", ok, text, note=process.hold_note(res) if not ok else "")
    except Exception as e:  # the check could not run: a failure, never a silent pass (and not the track's fault)
        return Step("process", False, f"could not check ({type(e).__name__})", nonrecord=True)


def _steps(p, pr, steps, track=None):
    repo = p.repo
    tag = f"{pr}-{os.getpid()}"
    pr_ref, base_ref = f"refs/fleet-verify/{tag}", f"refs/fleet-verify/{tag}-base"
    try:
        sha = _fetch(p, pr, pr_ref, base_ref, steps, track)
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
                if not cmd.strip():
                    steps.append(Step("checks", False, "empty check command"))
                    continue
                try:
                    ok, detail = _run_check(cmd, wt)
                except Exception as e:  # the check could not run at all: a failure, not a crash
                    ok, detail = False, f"error: {_redact(repr(e))}"
                steps.append(Step(cmd, ok, detail))
            rev = "HEAD" if merged else sha
            span = f"{base_ref}...{rev}"
            try:
                changed = _names(wt, span)
            except subprocess.TimeoutExpired:
                changed = None
            steps.append(Step("files", changed is not None,
                              "\n".join(changed) if changed is not None else "git diff failed"))
            if merged:
                hits, err = _scan(wt, span)
                steps.append(Step("secrets", not hits and not err, err or "\n".join(hits)))
            steps.append(_process_step(p, track, wt, base_ref, sha))
        finally:
            _git(repo, "worktree", "remove", "--force", wt)
            shutil.rmtree(tmp, ignore_errors=True)
            _drop_refs(repo, [pr_ref, base_ref])
            left = [tmp] if os.path.exists(tmp) else []
            left += _refs_left(repo, [pr_ref, base_ref])
            steps.append(Step("cleanup", not left, f"could not remove {', '.join(left)}" if left else ""))
    finally:
        _drop_refs(repo, [pr_ref, base_ref])


def verify(p, pr, track=None) -> list:
    """Steps for PR `pr`; records the outcome in verify.jsonl. Raises PRNotFound for an unknown PR."""
    steps = []
    _steps(p, pr, steps, track)
    if track is None:
        track = track_of(p, pr)
    if all(s.ok or s.nonrecord for s in steps) and not all(s.ok for s in steps):
        return steps  # only fleet-verify's own failure: nothing to count against the track
    quality.record_verify(p.name, pr, track, all(s.ok for s in steps))
    return steps


def render(steps) -> list:
    """One line per step, then the changed-file list last."""
    lines, files = [], []
    for s in steps:
        if s.name == "files":
            if s.ok:
                files = [f"✓ files ({len(s.detail.splitlines())})"] + ["  " + f for f in s.detail.splitlines()]
            else:
                files = [f"✗ files — {s.detail}"]
            continue
        if s.name == "process":
            lines.append(f"{'✓' if s.ok else '✗'} process — {s.detail}")
            if s.note:
                lines.append(_redact(s.note))
            continue
        lines.append(f"{'✓' if s.ok else '✗'} {s.name}")
        if not s.ok and s.detail:
            lines[-1] += " — " + s.detail.splitlines()[0]
            lines += ["    " + d for d in s.detail.splitlines()[1:]]
    return lines + files


# ---- fleet-verify --together: several PRs merged in order onto base, in one throwaway worktree ----

# What two PRs must not both add. Each entry is (regex, kind group, name group), matched against ADDED
# lines only, case-insensitively. Extend it for other ecosystems (e.g. a migration tool's own syntax).
DUP_PATTERNS = [
    # CREATE OR REPLACE is meant to be run again, so it is never a duplicate
    (re.compile(r"^\s*create\s+(?!or\s+replace\b)(?:unique\s+)?(?:materialized\s+)?"
                r"(table|index|view|type)\s+(?:concurrently\s+)?(?:if\s+not\s+exists\s+)?(?:only\s+)?"
                r"([\w.\"`\[\]$]+)", re.I), 1, 2),
    # Rails and Alembic: the kind is a literal, the name is group 1
    (re.compile(r"^\s*create_table\s*\(?\s*[:\"']([\w.]+)", re.I), "table", 1),
    (re.compile(r"^\s*op\.create_table\(\s*[\"']([\w.]+)[\"']", re.I), "table", 1),
]
MIGRATION_RE = re.compile(r"^(\d{2,})[_-]")  # 007_users.sql: two files in one folder with the same number clash
MIGRATION_DIR_RE = re.compile(r"migrat|^db$|^alembic$|^versions$", re.I)  # a folder that holds migrations
MIGRATION_EXTS = (".sql", ".py", ".rb")  # numbered images or docs are not migrations


def _is_migration(path):
    return path.endswith(MIGRATION_EXTS) and any(MIGRATION_DIR_RE.search(d) for d in path.split("/")[:-1])


def _dup_name(raw):
    return re.sub(r"[\"`\[\]]", "", raw).lower()


def _added(diff_text):
    """[(path, added line)] from a unified diff. Header lines only count before a file's first hunk."""
    out, path, header = [], None, False
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            path, header = None, True
        elif header and line.startswith("+++ "):
            path = line[4:].split("\t")[0]
            path = None if path == "/dev/null" else path[2:] if path.startswith("b/") else path
        elif line.startswith("@@"):
            header = False
        elif not header and line.startswith("+") and path:
            out.append((path, line[1:]))
    return out


def together_prs(p, numbers=None) -> list:
    """[(number, track, head sha)] in merge order. Only heads of origin track branches are ever accepted.

    With explicit numbers a PR that is unknown or not a track's raises (PRNotFound / NotTrackPR);
    without, every open non-draft PR of a track branch is taken (forks and strangers are left out).
    """
    from . import ghwatch
    picked = []
    if numbers:
        cand = [(n, None) for n in dict.fromkeys(numbers)]
    else:
        snap = ghwatch.snapshot(p)
        if snap is None:
            raise LookupError("could not list the open PRs (gh failed); pass PR numbers")
        cand = [(int(k), v["track"]) for k, v in snap.items() if v.get("state") == "OPEN" and not v.get("isDraft")]
    for n, want in cand:
        try:
            sha = pr_head(p, n)
        except RuntimeError as e:
            raise LookupError(f"cannot read PR #{n} from origin: {e}")
        if not sha:
            if numbers:
                raise PRNotFound(f"PR not found: #{n}")
            continue
        owners = matching_tracks(p, sha)
        if want is not None:
            owners = [o for o in owners if o == want]
        if not owners:
            if numbers:
                raise NotTrackPR(f"PR #{n} is not a track's PR: its head is not the head of any track branch "
                                 "on origin; refusing to run checks")
            continue
        if len(owners) > 1:
            raise LookupError(f"several tracks ({', '.join(owners)}) have the head of #{n}")
        picked.append((n, owners[0], sha))
    order = p.merge_order
    return sorted(picked, key=lambda x: (order.index(x[1]) if x[1] in order else len(order), x[0]))


def _duplicates(wt, base_ref, refs):
    """(lines, error): duplicate definitions, paths and migration numbers across the PRs' own diffs."""
    defs, added_paths, numbers, lines = {}, {}, {}, []
    for n, ref in refs:
        span = f"{base_ref}...{ref}"
        try:
            text = _diff(wt, span)
            names = _names(wt, span, "--diff-filter=A")
        except subprocess.TimeoutExpired:
            return [], "could not scan for duplicates (timed out)"
        if text is None or names is None:
            return [], "could not scan for duplicates (diff failed)"
        for path in names:
            added_paths.setdefault(path, []).append(n)
            m = MIGRATION_RE.match(os.path.basename(path))
            if m and _is_migration(path):
                numbers.setdefault((os.path.dirname(path), int(m.group(1))), []).append((n, path, m.group(1)))
        for path, line in _added(text):
            for rx, kind_g, name_g in DUP_PATTERNS:
                m = rx.match(line)
                if m:
                    kind = kind_g if isinstance(kind_g, str) else m.group(kind_g).lower()
                    name = _dup_name(m.group(name_g))
                    if name.startswith("public."):
                        name = name[len("public."):]  # the default schema is the same table
                    hits = defs.setdefault((kind, name), [])
                    if (n, path) not in hits:
                        hits.append((n, path))
    for (kind, name), hits in defs.items():
        first = hits[0]
        for other in hits[1:]:
            if other[0] != first[0]:
                lines.append(f"duplicate: {kind} {process.clean(name, 60, _redact)} created by #{first[0]} "
                             f"({process.clean(first[1], 80, _redact)}) and #{other[0]} "
                             f"({process.clean(other[1], 80, _redact)})")
    for path, ns in added_paths.items():
        if len(ns) > 1:
            lines.append(f"duplicate: path {process.clean(path, 80, _redact)} added by "
                         + " and ".join(f"#{n}" for n in ns))
    for (folder, _num), hits in sorted(numbers.items()):
        if len({h[0] for h in hits}) > 1 and len({h[1] for h in hits}) > 1:
            shown = (folder + "/") if folder else "./"
            lines.append(f"duplicate: migration number {hits[0][2]} in {process.clean(shown, 80, _redact)}")
    return lines, None


def together(p, prs) -> list:
    """Steps for merging `prs` [(number, track, sha)] in order onto origin/<base> and checking the result.

    Nothing is pushed and nothing is recorded in verify.jsonl (it is not a per-track result).
    """
    steps = []
    repo = p.repo
    tag = f"together-{os.getpid()}"
    base_ref = f"refs/fleet-verify/{tag}-base"
    refs = [(n, f"refs/fleet-verify/{tag}-{n}") for n, _t, _s in prs]
    try:
        r = _git(repo, "fetch", "--no-tags", "--no-write-fetch-head", "--refmap=", "origin",
                 *[f"+refs/pull/{n}/head:{ref}" for n, ref in refs], f"+refs/heads/{p.base}:{base_ref}")
        if r.returncode != 0:
            steps.append(Step("fetch", False, _err(r)))
            return steps
        for (n, ref), (_n, _t, sha) in zip(refs, prs):
            if _git(repo, "rev-parse", "--verify", ref).stdout.strip() != sha:
                steps.append(Step("fetch", False, f"PR #{n} head changed while fetching; run again"))
                return steps
        steps.append(Step("fetch", True, f"{len(prs)} PRs"))
        tmp = os.path.join(paths.state_dir(), "verify", tag)
        wt = os.path.join(tmp, "wt")
        try:
            os.makedirs(tmp, exist_ok=True)
            r = _git(repo, "worktree", "add", "--detach", wt, base_ref)
            if r.returncode != 0:
                steps.append(Step("worktree", False, _err(r)))
                return steps
            steps.append(Step("worktree", True, wt))
            merged = True
            for (n, ref), (_n, track, sha) in zip(refs, prs):
                r = _git(wt, "merge", "--no-edit", sha)
                if r.returncode == 0:
                    steps.append(Step(f"merged #{n} ({track})", True))
                    continue
                files = _git(wt, "diff", "--name-only", "--diff-filter=U").stdout.split()
                _git(wt, "merge", "--abort")
                what = ("conflicts with the merge so far in: " + ", ".join(process.clean(f, 80) for f in files)
                        if files else "could not be merged: " + process.clean(_err(r), 120, _redact))
                steps.append(Step(f"#{n} ({track}) {what}", False))
                merged = False
                break
            if merged:
                dups, err = _duplicates(wt, base_ref, refs)
                if err:
                    steps.append(Step(err, False))
                elif dups:
                    steps += [Step(_redact(d), False) for d in dups]
                else:
                    steps.append(Step("no duplicate definitions", True))
                if not p.checks:
                    steps.append(Step("checks", False, "none configured"))
                for cmd in p.checks:
                    if not cmd.strip():
                        steps.append(Step("checks", False, "empty check command"))
                        continue
                    try:
                        ok, detail = _run_check(cmd, wt)
                    except Exception as e:
                        ok, detail = False, f"error: {_redact(repr(e))}"
                    steps.append(Step(cmd, ok, detail))
                hits, err = _scan(wt, f"{base_ref}...HEAD")
                steps.append(Step("secrets", not hits and not err, err or "\n".join(hits)))
        finally:
            _git(repo, "worktree", "remove", "--force", wt)
            shutil.rmtree(tmp, ignore_errors=True)
            _drop_refs(repo, [base_ref] + [ref for _n, ref in refs])
            left = [tmp] if os.path.exists(tmp) else []
            left += _refs_left(repo, [base_ref] + [ref for _n, ref in refs])
            steps.append(Step("cleanup", not left, f"could not remove {', '.join(left)}" if left else ""))
    finally:
        _drop_refs(repo, [base_ref] + [ref for _n, ref in refs])
    return steps
