"""Push tracks (branch plus a wip snapshot of uncommitted work), pause/resume, usage guard.

Pushes never force a real branch. The only forced push is the wip snapshot
ref `<branch>-wip-snap`, and `_force_push_snap` refuses any other ref.
"""
import os
import re
import shutil
import subprocess
import tempfile
import time

from . import paths, project, secrets, supervisor, textsafe

SNAP_SUFFIX = "-wip-snap"
USAGE_EVERY = 600
USAGE_TIMEOUT = 60
GIT_TIMEOUT = 120
_FALLBACK_IDENT = {"GIT_AUTHOR_NAME": "fleet", "GIT_AUTHOR_EMAIL": "noreply@example.com",
                   "GIT_COMMITTER_NAME": "fleet", "GIT_COMMITTER_EMAIL": "noreply@example.com"}
_BAD_REF_CHARS = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]")


def _git(cwd, *args, env=None, timeout=GIT_TIMEOUT):
    e = dict(os.environ, GIT_TERMINAL_PROMPT="0", **(env or {}))
    try:
        return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, env=e,
                              stdin=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", "timed out")


def _valid_snap_ref(ref) -> bool:
    """refs/heads/<branch>-wip-snap, branch may contain slashes; nothing git would find odd."""
    if not (isinstance(ref, str) and ref.startswith("refs/heads/") and ref.endswith(SNAP_SUFFIX)):
        return False
    if _BAD_REF_CHARS.search(ref) or ".." in ref or "@{" in ref:
        return False
    segs = ref[len("refs/heads/"):].split("/")
    return all(x and not x.startswith(("-", ".")) and not x.endswith((".", ".lock")) for x in segs)


def _force_push_snap(cwd, sha, ref):
    """The only forced push in fleet: refs/heads/<something>-wip-snap, nothing else."""
    if not _valid_snap_ref(ref):
        raise ValueError(f"refusing to force-push {ref}: only refs/heads/<branch>{SNAP_SUFFIX} may be forced")
    return _git(cwd, "push", "-f", "origin", f"{sha}:{ref}")


def _err(r):
    """The last line of git's complaint as one safe line: it goes into events the governor reads, so no control
    characters, no forged entries and no credentials embedded in a URL."""
    text = (r.stderr or r.stdout).strip().splitlines()
    if not text:
        return f"exit {r.returncode}"
    line = re.sub(r"(?<=://)[^/@\s]+@", "", text[-1])
    return textsafe.clean(line, 200)


def _restore_or_drop(wt, path, env):
    """In the temp index: put HEAD's version of a secret-looking path back, or drop it if HEAD has none."""
    r = _git(wt, "--literal-pathspecs", "ls-tree", "-z", "HEAD", "--", path)
    if r.returncode != 0:
        return r
    entry = r.stdout.split("\0")[0]
    if entry:
        meta = entry.split("\t", 1)[0].split()
        if meta[1] == "tree":
            # HEAD has a directory here: a tree can't be a cacheinfo entry (it corrupts the snapshot tree).
            # Drop the new file; the directory's own files come back one by one.
            return _git(wt, "--literal-pathspecs", "rm", "--cached", "-q", "-f", "--", path, env=env)
        return _git(wt, "update-index", "--add", "--cacheinfo", f"{meta[0]},{meta[2]},{path}", env=env)
    return _git(wt, "--literal-pathspecs", "rm", "--cached", "-q", "-f", "--", path, env=env)


def _has_secret_content(wt, path, env):
    """True when the snapshot's added lines for this path look like they hold a secret (pattern scan)."""
    r = _git(wt, "--literal-pathspecs", "diff", "--cached", "--no-renames", "--no-ext-diff", "--no-textconv",
             "HEAD", "--", path, env=env)
    return r.returncode == 0 and bool(secrets.scan_added_lines(r.stdout))


def _snapshot(wt, branch, name, lines):
    """Build and push a wip snapshot commit; the real index and worktree are never touched."""
    tmp = tempfile.mkdtemp(prefix="fleet-snap-")
    try:
        env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
        for step in (("read-tree", "HEAD"), ("add", "-A")):
            r = _git(wt, *step, env=env)
            if r.returncode != 0:
                lines.append(f"{name}: wip snapshot failed: {_err(r)}")
                return None
        changed = _git(wt, "diff", "--cached", "--name-only", "--no-renames", "-z", "HEAD", env=env)
        if changed.returncode != 0:
            lines.append(f"{name}: wip snapshot failed: {_err(changed)}")
            return None
        left_out = []
        for path in filter(None, changed.stdout.split("\0")):
            if not secrets.is_secret_path(path) and not _has_secret_content(wt, path, env):
                continue
            r = _restore_or_drop(wt, path, env)
            if r.returncode != 0:
                lines.append(f"{name}: wip snapshot failed: could not leave out {path}: {_err(r)}")
                return None
            left_out.append(path)
        wrote = _git(wt, "write-tree", env=env)
        head_tree = _git(wt, "rev-parse", "HEAD^{tree}")
        tree = wrote.stdout.strip()
        if wrote.returncode != 0 or not tree or head_tree.returncode != 0:
            lines.append(f"{name}: wip snapshot failed: {_err(wrote if wrote.returncode else head_tree)}")
            return None
        lines += [f"{name}: left out: {path}" for path in left_out]
        if tree == head_tree.stdout.strip():
            return None  # nothing but secrets differs from HEAD
        msg = "wip snapshot " + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        r = _git(wt, "commit-tree", tree, "-p", "HEAD", "-m", msg)
        if r.returncode != 0:  # no git identity configured
            r = _git(wt, "commit-tree", tree, "-p", "HEAD", "-m", msg, env=_FALLBACK_IDENT)
        sha = r.stdout.strip()
        if r.returncode != 0 or not sha:
            lines.append(f"{name}: wip snapshot failed: {_err(r)}")
            return None
        r = _force_push_snap(wt, sha, f"refs/heads/{branch}{SNAP_SUFFIX}")
        if r.returncode != 0:
            lines.append(f"{name}: wip snapshot failed: {_err(r)}")
            return None
        lines.append(f"{name}: wip snapshot -> {branch}{SNAP_SUFFIX} ({sha[:7]})")
        return f"{branch}{SNAP_SUFFIX}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _push_track(p, t):
    """(report lines, info); an unexpected error becomes a line, never an exception."""
    try:
        return _push_track_inner(p, t)
    except Exception as e:  # one broken track must not stop the others
        return [f"{p.name}/{t.name}: push failed: {e}"], {"pushed": False, "rejected": False, "snap": None}


def _push_track_inner(p, t):
    """(report lines, info) for one track; info: pushed / rejected / snap."""
    name = f"{p.name}/{t.name}"
    info = {"pushed": False, "rejected": False, "snap": None}
    rec = supervisor.get(name)
    if rec and rec.get("adopted"):  # its worktree is not the one fleet derives
        return [f"{name}: adopted, not pushed (push it from its own worktree)"], info
    wt = project.worktree_path(p, t)
    lines = []
    if not os.path.isdir(wt):
        return [f"{name}: nothing to push (no worktree yet)"], info
    if _git(wt, "rev-parse", "--verify", "--quiet", f"refs/heads/{t.branch}").returncode != 0:
        return [f"{name}: nothing to push (no branch {t.branch} yet)"], info
    r = _git(wt, "push", "origin", f"refs/heads/{t.branch}:refs/heads/{t.branch}")
    out = r.stdout + r.stderr
    if r.returncode == 0:
        if "Everything up-to-date" in out:
            lines.append(f"{name}: {t.branch} up to date")
        else:
            lines.append(f"{name}: pushed {t.branch}")
            info["pushed"] = True
    elif re.search(r"non-fast-forward|fetch first|\[rejected\]", out):
        lines.append(f"{name}: rejected (not fast-forward)")
        info["rejected"] = True
    else:
        lines.append(f"{name}: push failed: {_err(r)}")
    if _git(wt, "--no-optional-locks", "status", "--porcelain").stdout.strip():
        info["snap"] = _snapshot(wt, t.branch, name, lines)
    return lines, info


def push_track(p, t) -> list:
    return _push_track(p, t)[0]


def _registered(only_project=None, only_track=None):
    """(Project, Track) for every registered track session that still resolves."""
    out, cache = [], {}
    for rec in supervisor.all_sessions():
        if rec.get("kind") != "track" or not rec.get("project"):
            continue
        pn, tn = rec["project"], rec.get("track")
        if (only_project and pn != only_project) or (only_track and tn != only_track):
            continue
        if pn not in cache:
            try:
                cache[pn] = project.load_project(pn)
            except project.ProjectError:
                cache[pn] = None
        p = cache[pn]
        if p is not None and tn in p.tracks:
            out.append((p, p.tracks[tn]))
    return out


def push_all(only_project=None, only_track=None) -> list:
    lines = []
    for p, t in _registered(only_project, only_track):
        lines += push_track(p, t)
    return lines


def _pause(reason, stopped=None):
    """(lines, paused count, pushed branch names). Tracks only: the governor keeps running.

    A running investigator is ended too; its event line is also appended to `stopped` if given."""
    lines, pushed = [], []
    recs = [s for s in supervisor.all_sessions() if s.get("kind") == "track" and s.get("enabled", True)
            and not s.get("adopted")]
    for rec in recs:
        supervisor.update(rec["name"], {"enabled": False, "paused_by": reason})
        supervisor.stop(rec["name"])
        lines.append(f"{rec['name']}: paused")
    for rec in supervisor.all_sessions():
        if rec.get("kind") == "track" and rec.get("adopted"):
            lines.append(f"{rec['name']}: adopted, not paused")
        elif rec.get("kind") == "investigator":  # one-off, cannot resume: stop it and clean up
            from . import investigator
            done = rec.get("reported")  # its event went out already: only clean up, say nothing
            investigator.stop(rec)
            if not done:
                lines.append(investigator.stopped_line(rec))
                if stopped is not None:
                    stopped.append(investigator.stopped_line(rec))
    names = {r["name"] for r in recs}
    for p, t in _registered():
        if f"{p.name}/{t.name}" in names:
            l, info = _push_track(p, t)
            lines += l
            if info["pushed"]:
                pushed.append(t.branch)
            if info["snap"]:
                pushed.append(info["snap"])
    return lines, len(recs), pushed


def pause_all(reason) -> list:
    return _pause(reason)[0] or ["no running tracks to pause"]


def resume_all() -> list:
    lines = []
    for rec in supervisor.all_sessions():
        if rec.get("kind") == "track" and rec.get("paused_by"):
            supervisor.set_enabled(rec["name"], True)
            supervisor.update(rec["name"], remove=("paused_by",))
            lines.append(f"{rec['name']}: resumed")
    if not lines:
        return ["nothing to resume"]
    supervisor.sync()
    return lines


# Task 11 may switch this to detect.parse_usage (same contract).
def _parse_usage(text):
    """Highest 'N% used' under the 'Current session' / 'Current week' headings, or None."""
    best, in_section = None, False
    for line in text.splitlines():
        s = line.strip()
        if re.match(r"current (session|week)", s, re.I):
            in_section = True
        elif s and not re.search(r"\d", s) and not s.lower().startswith("resets"):
            in_section = False  # some other heading
        if in_section:
            for m in re.finditer(r"(\d+)%\s*used", s):
                best = max(best or 0, int(m.group(1)))
    return best


def _claude_usage():
    try:
        r = subprocess.run([paths.claude_cmd(), "-p", "/usage"], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=USAGE_TIMEOUT)
    except FileNotFoundError:
        from . import tick  # tick imports this module; import late
        tick.log("usage check skipped: claude not found on PATH (the timer's PATH may be too short)")
        return None
    except (OSError, subprocess.TimeoutExpired):
        return None
    return _parse_usage(r.stdout) if r.returncode == 0 else None


def _mark(st, key, on):
    """Keep `st["active"]` (tick.json's dict, or a list/set if the caller made one) in step."""
    cur = st.setdefault("active", {})
    if isinstance(cur, dict):
        if on and key not in cur:
            cur[key] = time.time()
        elif not on:
            cur.pop(key, None)
    elif on and key not in cur:
        cur.add(key) if isinstance(cur, set) else cur.append(key)
    elif not on and key in cur:
        cur.discard(key) if isinstance(cur, set) else cur.remove(key)


def usage_guard(cfg, st, now, force=False) -> list:
    last = st.get("last_usage_check")
    if not force and last is not None and now - last < USAGE_EVERY:
        return []
    st["last_usage_check"] = now
    pct = _claude_usage()
    if pct is None:
        return []
    warn, pause = cfg["usage"]["warn"], cfg["usage"]["pause"]
    active = st.get("active") or []
    lines = []
    if pct >= pause:
        stopped = []
        _, n, pushed = _pause("usage", stopped)
        lines += stopped
        if n or "usage:pause" not in active:
            lines.append(f"usage: {pct}% — paused {n} tracks, pushed "
                         + (", ".join(pushed) if pushed else "nothing new") + "; resume: fleet resume")
        _mark(st, "usage:pause", True)
        _mark(st, "usage:warn", True)
    elif pct >= warn:
        if "usage:warn" not in active:
            lines.append(f"usage: {pct}% (warn at {warn})")
        _mark(st, "usage:pause", False)
        _mark(st, "usage:warn", True)
    else:
        _mark(st, "usage:pause", False)
        _mark(st, "usage:warn", False)
    return lines
