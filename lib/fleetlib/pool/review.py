"""Parallel PR reviewers: one read-only `claude -p` per PR in a detached checkout.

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
        f = str(f).lower().lstrip("./")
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


def _git(args, **kw):
    return subprocess.run(["git", *args], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120, **kw)


def _env():
    env = {k: v for k, v in os.environ.items()
           if investigator.SCRUB_KEEP.match(k) or not (k in investigator.SCRUB or investigator.SCRUB_PATTERN.match(k))}
    env.update(investigator.harden_env())
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _alive(pid):
    try:
        os.kill(pid, 0)
        with open("/proc/%d/stat" % pid) as f:
            if f.read().rsplit(")", 1)[1].split()[0] == "Z":
                return False
        return True
    except (OSError, IndexError, ValueError, TypeError):
        return False


def _stop(pid):
    """Stop the reviewer we started: its own process group, and only if the pid is still a claude run."""
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            if b"claude" not in f.read():
                return
        os.killpg(pid, signal.SIGTERM)
    except (OSError, TypeError, ValueError):
        pass


def start(cfg, repo_key, pr, head_sha) -> str:
    repo = (cfg.get("repos") or {}).get(repo_key)
    if not isinstance(repo, dict) or not repo.get("path"):
        raise ReviewError("unknown repo " + str(repo_key))
    if not re.fullmatch(r"[0-9a-fA-F]{7,64}", str(head_sha)):
        raise ReviewError("bad head sha")
    rdir = _review_dir()
    base = f"{repo_key}-{int(pr)}"
    wt, out, meta = (os.path.join(rdir, base), os.path.join(rdir, base + ".json"), os.path.join(rdir, base + ".meta.json"))
    _discard(repo["path"], wt)
    add = ["-C", repo["path"], "worktree", "add", "--detach", wt, head_sha]
    r = _git(add)
    if r.returncode != 0:  # the head may not be fetched yet
        _git(["-C", repo["path"], "fetch", "-q", "origin", head_sha])
        r = _git(add)
    if r.returncode != 0:
        raise ReviewError("cannot check out " + head_sha[:8])
    full = _git(["-C", wt, "rev-parse", "HEAD"]).stdout.strip()
    with open(_share("review-brief.md")) as f:
        brief = f.read().rstrip() + f"\n\nThis review is for PR #{int(pr)}. The head commit is {full}.\n"
    with open(_share("review.schema.json")) as f:
        schema = json.dumps(json.load(f))
    argv = [paths.claude_cmd(), "-p", "--model", "opus", "--permission-mode", "plan", "--output-format", "json",
            "--json-schema", schema, "--disallowedTools", ",".join(investigator.DENY_PLAN),
            "--setting-sources", "user", "--strict-mcp-config", brief]
    fo = paths.open_private(out, "w")
    try:
        proc = subprocess.Popen(argv, cwd=wt, stdin=subprocess.DEVNULL, stdout=fo, stderr=subprocess.DEVNULL,
                                env=_env(), start_new_session=True)
    except OSError as e:
        fo.close()
        _discard(repo["path"], wt)
        raise ReviewError("cannot start claude: %s" % e.__class__.__name__)
    fo.close()
    with paths.open_private(meta, "w") as f:
        json.dump({"repo": repo_key, "pr": int(pr), "head_sha": head_sha, "full_sha": full, "pid": proc.pid}, f)
    return f"{base}-{full[:8]}"


def _discard(repo_path, wt):
    if os.path.lexists(wt):
        _git(["-C", repo_path, "worktree", "remove", "--force", wt])
        shutil.rmtree(wt, ignore_errors=True)
    _git(["-C", repo_path, "worktree", "prune"])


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
    """None while the reviewer runs; else {verdict, findings, head_sha}. The worktree is removed."""
    m = re.fullmatch(r"(.+)-(\d+)-([0-9a-f]{8})", str(run_id))
    if not m:
        return _escalate("unknown review run")
    repo_key, pr, sha8 = m.group(1), m.group(2), m.group(3)
    rdir = _review_dir()
    base = f"{repo_key}-{pr}"
    out, metaf, wt = (os.path.join(rdir, base + ".json"), os.path.join(rdir, base + ".meta.json"), os.path.join(rdir, base))
    try:
        with open(metaf) as f:
            meta = json.load(f)
        want = meta["head_sha"]
        full = meta["full_sha"]
        pid = meta.get("pid")
    except (OSError, ValueError, KeyError, TypeError):
        return _escalate("review run has no record")
    if not full.startswith(sha8):
        return _escalate("review run was superseded by a newer head", want)
    try:
        age = now - os.stat(out).st_mtime
        with open(out) as f:
            text = f.read()
    except OSError:
        text, age = "", TIMEOUT_S + 1
    alive = _alive(pid)
    if alive and age <= TIMEOUT_S:
        return None
    if alive:
        _stop(pid)
        result = _escalate("reviewer timed out after 30 minutes", want)
    elif age > TIMEOUT_S and not text.strip():
        result = _escalate("reviewer timed out after 30 minutes", want)
    elif not text.strip():
        result = _escalate("reviewer produced no output", want)
    else:
        result, why = _parse(text, {want, full})
        if result is None:
            result = _escalate(why, want)
    repo = (cfg.get("repos") or {}).get(repo_key) or {}
    if repo.get("path"):
        _discard(repo["path"], wt)
    return result
