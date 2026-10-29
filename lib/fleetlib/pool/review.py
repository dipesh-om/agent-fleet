"""Parallel PR reviewers: one read-only `claude -p` per PR in a throwaway detached clone.

Whatever the reviewer returns is data. Only a schema-valid answer for the requested head commit is
passed on; anything else (bad JSON, other fields, other sha, no output, timeout) is an ESCALATE.
"""
import fnmatch
import json
import os
import re
import shutil
import signal
import subprocess

from .. import investigator, paths
from . import queue

TIMEOUT_S = 1800
VERDICTS = ("MERGE-OK", "CHANGES", "ESCALATE")
KEYS = {"verdict", "findings", "head_sha"}


class ReviewError(Exception):
    pass


def _label(x):
    return str(x.get("name", "") if isinstance(x, dict) else x).strip().lower()


def is_sensitive(files, labels, cfg) -> bool:
    """True when a changed file matches `sensitive_paths`, or the PR carries the `security` label."""
    if any(_label(x) == "security" for x in labels or []):
        return True
    pats = [str(p).lower() for p in cfg.get("sensitive_paths") or []]
    for f in files or []:
        f = str(f).lower().removeprefix("./").lstrip("/")
        # a leading "/" lets `**/ledger/**` match a top-level ledger/ folder too
        if any(fnmatch.fnmatchcase(c, p) for p in pats for c in (f, "/" + f)):
            return True
    return False


def _share(name):
    for base in (os.path.join(paths.share_dir(), "pool"), os.path.join(paths.share_dir(), "share", "pool")):
        p = os.path.join(base, name)
        if os.path.exists(p):
            return p
    raise ReviewError("missing share/pool/" + name)


def _review_dir():
    return paths.private_dir(os.path.join(queue.pool_dir(), "review"))


def _git(args, timeout=120, **kw):
    return subprocess.run(["git", *args], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=timeout, **kw)


def _env(gh_dir=None):
    env = {k: v for k, v in os.environ.items()
           if investigator.SCRUB_KEEP.match(k) or not (k in investigator.SCRUB or investigator.SCRUB_PATTERN.match(k))}
    env.update(investigator.harden_env())
    env["GIT_TERMINAL_PROMPT"] = "0"
    if gh_dir:  # an empty gh config: the on-disk login of the user running the tick is not reachable
        env["GH_CONFIG_DIR"] = gh_dir
    return env


def _proc_start(pid):
    """Start time of `pid` in clock ticks since boot (field 22 of /proc/<pid>/stat), or None."""
    try:
        with open("/proc/%d/stat" % pid) as f:
            rest = f.read().rsplit(")", 1)[1].split()
        return None if rest[0] == "Z" else int(rest[19])  # a zombie is as good as gone
    except (OSError, IndexError, ValueError, TypeError):
        return None


def _ours(meta):
    """True only for the very process we started: same pid, same start time, and running in the clone."""
    pid, start = meta.get("pid"), meta.get("start")
    if not isinstance(pid, int) or start is None or _proc_start(pid) != start:
        return False
    try:
        return os.path.realpath(os.readlink("/proc/%d/cwd" % pid)) == os.path.realpath(meta.get("dir", ""))
    except OSError:
        return False


def _stop(meta):
    """SIGTERM the reviewer's process group (it is its own session), only if the pid is still ours."""
    if _ours(meta):
        try:
            os.killpg(meta["pid"], signal.SIGTERM)
        except OSError:
            pass


def _rmrun(wt):
    """Remove a run's clone and its private (empty) gh config dir."""
    shutil.rmtree(wt, ignore_errors=True)
    shutil.rmtree(wt + ".gh", ignore_errors=True)


def _names(rdir, run_id):
    base = os.path.join(rdir, run_id)
    return base, base + ".json", base + ".meta.json"


def _supersede(rdir, repo_key, pr):
    """Stop and delete every earlier run of this PR (any head): its files must never be mistaken for the new run's."""
    prefix = f"{repo_key}-{pr}-"
    for name in os.listdir(rdir):
        m = re.fullmatch(re.escape(prefix) + r"([0-9a-f]{8})\.meta\.json", name)
        if not m:
            continue
        d, out, meta = _names(rdir, prefix + m.group(1))
        try:
            with open(meta) as f:
                _stop(json.load(f))
        except (OSError, ValueError):
            pass
        _rmrun(d)
        for x in (out, meta):
            try:
                os.unlink(x)
            except OSError:
                pass


def start(cfg, repo_key, pr, head_sha, base_ref="main") -> str:
    """Start a read-only reviewer for `head_sha` of PR `pr`. Returns the run id `<repo>-<pr>-<sha8>`.

    The reviewer runs in a throwaway `git clone --shared --no-checkout` under review/<run id>, detached at the
    sha, with no remote. It is not a linked worktree: a linked one shares .git (refs, config, hooks) with the
    main repo, so any git write by the reviewer would land there. Earlier runs of the same PR are stopped
    first, and their files removed; file names carry the sha8 so runs never share a file.
    """
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", str(repo_key)) or ".." in str(repo_key):
        raise ReviewError("bad repo key")
    repo = (cfg.get("repos") or {}).get(repo_key)
    if not isinstance(repo, dict) or not repo.get("path"):
        raise ReviewError("unknown repo " + str(repo_key))
    if not re.fullmatch(r"[0-9a-fA-F]{8,64}", str(head_sha)):
        raise ReviewError("bad head sha")
    base_ref = "main" if base_ref is None else str(base_ref)
    if not BASE_RE.fullmatch(base_ref) or ".." in base_ref or base_ref.endswith((".lock", "/", ".")):
        raise ReviewError("bad base ref")
    rdir = _review_dir()
    pr = int(pr)
    _supersede(rdir, repo_key, pr)
    run_id = f"{repo_key}-{pr}-{str(head_sha)[:8].lower()}"
    wt, out, meta = _names(rdir, run_id)
    clone = ["clone", "-q", "--shared", "--no-checkout", repo["path"], wt]
    if _git(clone).returncode != 0:
        _rmrun(wt)
        raise ReviewError("cannot clone " + repo_key)
    try:
        _prepare(repo["path"], wt, head_sha, base_ref)
        full = _git(["-C", wt, "rev-parse", "HEAD"]).stdout.strip()
        with open(_share("review-brief.md")) as f:
            brief = f.read().replace("{base}", base_ref).rstrip() + f"\n\nThis review is for PR #{pr}. The head commit is {full}.\n"
        with open(_share("review.schema.json")) as f:
            schema = json.dumps(json.load(f))
    except Exception:
        _rmrun(wt)
        raise
    argv = [paths.claude_cmd(), "-p", "--model", "opus", "--permission-mode", "plan", "--output-format", "json",
            "--json-schema", schema, "--disallowedTools", ",".join(investigator.DENY_PLAN),
            "--setting-sources", "user", "--strict-mcp-config", brief]
    try:
        os.unlink(out)
    except OSError:
        pass
    gh_dir = wt + ".gh"
    shutil.rmtree(gh_dir, ignore_errors=True)
    os.makedirs(gh_dir, mode=0o700)
    fo = paths.open_private(out, "w")
    try:
        proc = subprocess.Popen(argv, cwd=wt, stdin=subprocess.DEVNULL, stdout=fo, stderr=subprocess.DEVNULL,
                                env=_env(gh_dir), start_new_session=True)
    except OSError as e:
        fo.close()
        _rmrun(wt)
        raise ReviewError("cannot start claude: %s" % e.__class__.__name__)
    fo.close()
    try:
        with paths.open_private(meta, "w") as f:
            json.dump({"repo": repo_key, "pr": pr, "head_sha": head_sha, "full_sha": full, "dir": wt,
                       "pid": proc.pid, "start": _proc_start(proc.pid)}, f)
    except BaseException as e:  # never leave a reviewer running that nothing records
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.wait()
        _rmrun(wt)
        raise ReviewError("cannot record the review run: %s" % e.__class__.__name__)
    return run_id


BASE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")


def _fetch_base(src, base_ref):
    """Bring the PR's base branch up to date in the source's refs/remotes/origin/<base>. A source without an
    origin remote has nothing to fetch (local-only repo); with one, a failed fetch is an error, never a stale base."""
    if _git(["-C", src, "remote", "get-url", "origin"]).returncode != 0:
        return
    try:
        r = _git(["-C", src, "fetch", "-q", "origin", "+refs/heads/%s:refs/remotes/origin/%s" % (base_ref, base_ref)],
                 timeout=30)
    except subprocess.TimeoutExpired:
        raise ReviewError("timed out fetching base " + base_ref)
    if r.returncode != 0:
        raise ReviewError("cannot fetch base " + base_ref)


def _prepare(src, wt, head_sha, base_ref="main"):
    """Check `head_sha` out detached in the clone; fetch it (and the base branch) into the source repo first."""
    if _git(["-C", wt, "cat-file", "-e", head_sha + "^{commit}"]).returncode != 0:
        try:
            _git(["-C", src, "fetch", "-q", "origin", head_sha], timeout=30)
        except subprocess.TimeoutExpired:
            raise ReviewError("timed out fetching " + head_sha[:8])
    _fetch_base(src, base_ref)
    # drop the remote first (this also deletes refs/remotes/origin/*), then copy the source's remote-tracking
    # refs in by explicit refspec, so `git diff origin/<base>...HEAD` works in the clone and nothing can be fetched
    _git(["-C", wt, "remote", "remove", "origin"])
    _git(["-C", wt, "fetch", "-q", src, "+refs/remotes/origin/*:refs/remotes/origin/*"])
    if _git(["-C", wt, "checkout", "-q", "--detach", head_sha]).returncode != 0:
        raise ReviewError("cannot check out " + head_sha[:8])


def _escalate(reason, sha=""):
    return {"verdict": "ESCALATE", "findings": [reason], "head_sha": sha}


def _parse(text, shas):
    """The reviewer's answer if it is exactly the schema for one of `shas`, else (None, reason)."""
    try:
        data = json.loads(text)
    except ValueError:
        return None, "reviewer output was not valid JSON"
    if isinstance(data, dict) and isinstance(data.get("structured_output"), dict):
        data = data["structured_output"]
    if not isinstance(data, dict) or set(data) != KEYS:
        return None, "reviewer output did not match the schema"
    if data["verdict"] not in VERDICTS or not isinstance(data["findings"], list) \
            or not all(isinstance(x, str) for x in data["findings"]) or not isinstance(data["head_sha"], str):
        return None, "reviewer output did not match the schema"
    if data["head_sha"] not in shas:
        return None, "reviewer reviewed a different commit"
    return {"verdict": data["verdict"], "findings": list(data["findings"]), "head_sha": data["head_sha"]}, ""


def collect(cfg, run_id, now):
    """None while the reviewer runs; else {verdict, findings, head_sha}. The clone is removed.

    Contract: a MERGE-OK or CHANGES result only proves the reviewer's answer is schema-valid and names the
    sha this run was started for. The caller (Task 9 tick) must re-check the PR's *current* head against
    that sha before posting or acting on it, and must treat a PR whose file list may be truncated (the
    `gh pr list --json files` list stops at 100 files) as sensitive, or page `gh pr view --json files`
    before calling is_sensitive. A run replaced by start() for a newer head yields ESCALATE here.
    """
    m = re.fullmatch(r"([A-Za-z0-9._-]+)-(\d+)-([0-9a-f]{8})", str(run_id))
    if not m or ".." in m.group(1) or m.group(1).startswith("."):
        return _escalate("unknown review run")
    repo_key, sha8 = m.group(1), m.group(3)
    rdir = _review_dir()
    wt, out, metaf = _names(rdir, run_id)
    try:
        with open(metaf) as f:
            meta = json.load(f)
        want, full = meta["head_sha"], meta["full_sha"]
    except (OSError, ValueError, KeyError, TypeError):
        return _escalate("review run has no record (replaced by a newer start?)", sha8)
    if not str(full).startswith(sha8):
        return _escalate("review run record does not match its id", want)
    alive = _ours(meta)  # before the output is read
    try:
        age = now - os.stat(out).st_mtime
    except OSError:
        age = TIMEOUT_S + 1
    if alive and age <= TIMEOUT_S:
        return None
    try:
        with open(out) as f:
            text = f.read()
    except OSError:
        text = ""
    if alive:
        _stop(meta)
        result = _escalate("reviewer timed out after 30 minutes", want)
    elif age > TIMEOUT_S and not text.strip():
        result = _escalate("reviewer timed out after 30 minutes", want)
    elif not text.strip():
        result = _escalate("reviewer produced no output", want)
    else:
        result, why = _parse(text, {want, full})
        if result is None:
            result = _escalate(why, want)
    _rmrun(wt)
    return result
