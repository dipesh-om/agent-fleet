"""The on-demand investigator: a one-off session that answers one question with a report.

`start` registers it (kind `investigator`, name `<project>/investigate`) in its own tmux window with a
throwaway worktree of origin/<base> as its cwd. It writes `<worktree>/.fleet-report.md`; the tick
(`check`) notices it (or a death, or the time limit), returns one event line, moves the report to
the reports folder and cleans up: kill our window, remove the worktree, unregister last (so a
failed step is retried by the next tick). The supervisor never restarts it.

Nothing here makes it read-only: it runs in auto mode with a full shell. The brief, its cwd, an
env that blocks `git push` and blanks TMUX only make misuse harder.
"""
import contextlib
import fcntl
import os
import re
import stat
import time
import uuid

from . import config, events, gitops, paths, project, supervisor, tmux, transcript

KIND = "investigator"
SUFFIX = "investigate"
# The only permission mode this codebase launches sessions with. Anything stricter (plan, default)
# cannot run tests, or stalls on the first unattended prompt.
MODE = "auto"
QUESTION_MAX = 2000
MAX_RUNTIME = 3600     # seconds; then the tick ends it
START_GRACE = 90       # seconds after start in which a window without Claude is not yet "dead"
STALE_TRANSCRIPT = 300  # a dead window whose transcript is this old is dead at once
REPORT_SETTLE = 60     # a report this old counts as final even while the session lingers
SUMMARY_LINES = 5
SUMMARY_LINE_MAX = 160
WORK_REPORT = ".fleet-report.md"
REPORT_CAP = 1024 * 1024   # bytes of the report that are read and copied
PUBLISH_TRIES = 5          # copy failures before the investigation is given up on
# Makes a plain `git push` to the usual GitHub URLs fail (url.nopush:// has no transport) and points
# a bare `git push` at a remote that does not exist. It is not a wall: other URL forms (userinfo in
# an https URL, another host, a remote set with a config file) still push. TMUX is blanked, which
# only removes the implicit current-session target of tmux; it does not stop `tmux -L ...` reaching
# the fleet server.
_NOPUSH = "url.nopush://.pushInsteadOf"
_HARDEN_GIT = (
    (_NOPUSH, "git@" + "github.com:"),
    (_NOPUSH, "https://github.com/"),
    (_NOPUSH, "ssh://git@" + "github.com/"),
    ("remote.pushDefault", "nopush"),
)


def harden_env(environ=None) -> dict:
    """Env for the investigator. GIT_CONFIG_* entries already in `environ` come first, ours after."""
    environ = os.environ if environ is None else environ
    try:
        n = int(environ.get("GIT_CONFIG_COUNT", "0"))
    except ValueError:
        n = 0
    env = {}
    for i in range(max(0, min(n, 100))):
        k, v = environ.get(f"GIT_CONFIG_KEY_{i}"), environ.get(f"GIT_CONFIG_VALUE_{i}")
        if k is None or v is None:
            n = i
            break
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = k, v
    else:
        n = max(0, min(n, 100))
    for j, (k, v) in enumerate(_HARDEN_GIT):
        env[f"GIT_CONFIG_KEY_{n + j}"], env[f"GIT_CONFIG_VALUE_{n + j}"] = k, v
    env["GIT_CONFIG_COUNT"] = str(n + len(_HARDEN_GIT))
    env["TMUX"] = env["TMUX_PANE"] = ""
    return env


# control characters, bidi overrides and isolates, zero-width characters and the BOM
_CTRL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f​-‏‪-‮⁦-⁩﻿]")
_LIST = object()


class InvestigateError(Exception):
    pass


def clean(text) -> str:
    """One line: control characters gone, whitespace collapsed."""
    return " ".join(_CTRL.sub("", re.sub(r"[\t\r\n\f\v]", " ", text or "")).split())


def clean_question(text) -> str:
    q = clean(text)
    if not q:
        raise InvestigateError("the question is empty")
    if len(q) > QUESTION_MAX:
        raise InvestigateError(f"the question is {len(q)} characters; at most {QUESTION_MAX}")
    return q


def name_for(p) -> str:
    return f"{p.name}/{SUFFIX}"


def reports_dir() -> str:
    return os.path.join(paths.governor_dir(), "reports")


def report_path(question, date) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", question.lower()).strip("-")[:40].strip("-") or "investigation"
    d = reports_dir()
    path = os.path.join(d, f"{date}-{slug}.md")
    n = 2
    while os.path.exists(path):
        path = os.path.join(d, f"{date}-{slug}-{n}.md")
        n += 1
    return path


def _records():
    return [s for s in supervisor.all_sessions() if s.get("kind") == KIND]


def running():
    """The registered investigator record, or None."""
    return next(iter(_records()), None)


def _busy(rec):
    if rec.get("reported"):
        return InvestigateError("a previous investigation still needs cleanup; see the tick log")
    return InvestigateError(f"an investigation is already running: {rec.get('question')}")


def worktree_of(p) -> str:
    return project.worktree_path(p, SUFFIX)


@contextlib.contextmanager
def _lock():
    with open(os.path.join(paths.state_dir(), "investigate.lock"), "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _usage_paused():
    if any(s.get("paused_by") == "usage" for s in supervisor.all_sessions()):
        return True
    return "usage:pause" in (events.load_state().get("active") or {})


def _make_worktree(p) -> str:
    repo, path = p.repo, worktree_of(p)
    busy = next(iter(_records()), None)
    if busy:  # checked again here, on the records themselves: never touch a live run's folder
        raise _busy(busy)
    gitops.exclude_line(repo, gitops.EXCLUDE_LINE)
    gitops.exclude_line(repo, WORK_REPORT)
    gitops.git(repo, "fetch", "origin")  # offline or no origin: carry on with what is local
    if os.path.lexists(path):  # ours by name (a track may not be called investigate): left by a crash
        if os.path.realpath(path) not in gitops.worktrees(repo):
            raise InvestigateError(f"{path} exists but is not a worktree of {repo}; move it away, "
                                   "nothing was deleted")
        gitops.git(repo, "worktree", "remove", "-f", "-f", path)
        gitops.git(repo, "worktree", "prune")
    ref = next((r for r in (f"origin/{p.base}", p.base) if gitops._ref_exists(repo, r)), None)
    if ref is None:
        raise InvestigateError(f"neither origin/{p.base} nor {p.base} exists in {repo}")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        gitops.git(repo, "worktree", "add", "--detach", path, ref, check=True)
    except gitops.GitError as e:
        raise InvestigateError(f"worktree error: {e}")
    return path


def _remove_worktree(repo, path):
    """Remove our throwaway worktree; raises OSError if it is still there afterwards."""
    if not path or not repo:
        return
    gitops.git(repo, "worktree", "remove", "-f", "-f", path)
    if os.path.isdir(path) and os.path.basename(path) == SUFFIX and \
            os.path.basename(os.path.dirname(path)) == "worktrees":
        import shutil
        shutil.rmtree(path, ignore_errors=True)
    gitops.git(repo, "worktree", "prune")
    if os.path.lexists(path):
        raise OSError(f"{path} is still there")


def _bullets(items):
    return "\n".join(f"- {x}" for x in items) if items else "- (none)"


def render_brief(p, question, worktree, work_report, template=None) -> str:
    if template is None:
        with open(os.path.join(paths.share_dir(), "templates", "investigator-brief.md")) as f:
            template = f.read()
    tracks = [f"`{project.worktree_path(p, t)}` (track `{t.name}`, branch `{t.branch}`; its transcripts: "
              f"`{paths.claude_project_dir(project.worktree_path(p, t))}`)" for t in p.tracks.values()]
    values = {
        "project": p.name, "base": p.base, "repo": p.repo, "worktree": worktree, "report": work_report,
        "tracks": _bullets(tracks), "transcripts": os.path.join(paths.home(), ".claude", "projects"),
        "checks": _bullets(p.checks), "forbidden": _bullets(p.forbidden),
        "question": question,  # last: nothing in it is ever expanded
    }
    for k, v in values.items():
        template = template.replace("{{" + k + "}}", v)
    return template


def start(cfg, p, question, now=None) -> dict:
    """Register and launch the investigator for project `p`; raises InvestigateError."""
    from .commands import launch
    now = time.time() if now is None else now
    question = clean_question(question)
    with _lock():
        other = running()
        if other:
            raise _busy(other)
        if _usage_paused():
            raise InvestigateError("usage is paused; not starting an investigation (run: fleet resume "
                                   "once usage has recovered)")
        if not launch.is_trusted(p.repo):
            raise InvestigateError(f"repo not trusted — ask the human to run: fleet-trust {p.repo}")
        model = config.model_for(cfg, "investigator", p.default_models)
        effort = config.effort_for(cfg, "investigator", p.default_effort)
        worktree = _make_worktree(p)  # under the lock and with no record: ours
        work_report = os.path.join(worktree, WORK_REPORT)
        report = report_path(question, time.strftime("%Y-%m-%d", time.localtime(now)))
        brief = os.path.join(paths.state_dir(), "investigate", f"{p.name}-brief.md")
        rec = {
            "name": name_for(p), "cwd": worktree, "rc": SUFFIX, "mode": MODE, "model": model, "effort": effort,
            "env": {"CLAUDE_CODE_SUBAGENT_MODEL": config.model_for(cfg, "subagents", p.default_models),
                    "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": str(cfg["compactAt"]), **harden_env()},
            "prompt": "Read and follow your brief: " + brief,
            "kind": KIND, "project": p.name, "question": question, "report": report,
            "work_report": work_report, "brief": brief, "repo": p.repo,
            "started": now, "session_id": str(uuid.uuid4()),
        }
        try:
            os.makedirs(os.path.dirname(brief), exist_ok=True)
            with open(brief, "w") as f:
                f.write(render_brief(p, question, worktree, work_report))
            rec = supervisor.replace(rec)
        except BaseException:
            _remove_worktree(p.repo, worktree)
            raise
        try:
            tmux.ensure_server()
            if rec["name"] in tmux.windows():  # a leftover window of ours with this name
                tmux.kill_window(rec["name"])
            supervisor.start_window(rec)
        except BaseException:
            cleanup(rec)
            raise
    return rec


def cleanup(rec) -> bool:
    """Kill our window, remove the worktree and the brief, unregister last.

    False when a step failed: the record stays, so the next attempt (the tick) retries."""
    from . import tick
    try:
        tmux.kill_window(rec["name"])
    except Exception as e:
        tick.log(f"investigator cleanup (window): {e}")
    try:
        _remove_worktree(rec.get("repo"), rec.get("cwd"))
    except Exception as e:
        tick.log(f"investigator cleanup (worktree): {e}")
        return False
    if rec.get("brief"):
        try:
            os.unlink(rec["brief"])
        except OSError:
            pass
    supervisor.unregister(rec["name"])
    return True


def stop(rec) -> bool:
    """End it now. A report that is already finished is kept (published) first; nothing else is written.

    Once its event went out (`reported`) this is just the cleanup."""
    if not rec.get("reported"):
        try:
            if _regular(rec.get("work_report") or "").st_size > 0:
                _publish(rec)
        except OSError:
            pass
        supervisor.update(rec["name"], {"reported": True})
    return cleanup(rec)


def stopped_line(rec) -> str:
    return f"{rec.get('project')}: investigation stopped (paused) without a report"


def summary_of(text) -> list:
    """The lines under `## Summary` (at most 5, each capped), sanitised; [] when there is none."""
    out, inside = [], False
    for raw in (text or "").splitlines():
        if re.match(r"^#{1,6}\s", raw):
            if inside:
                break
            inside = bool(re.match(r"^##\s+summary\s*$", raw.strip(), re.I))
            continue
        if not inside:
            continue
        line = clean(re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", raw)).replace('"', "'").replace("|", "/")
        if line:
            out.append(line if len(line) <= SUMMARY_LINE_MAX else line[:SUMMARY_LINE_MAX - 1].rstrip() + "…")
        if len(out) == SUMMARY_LINES:
            break
    return out


def _regular(path):
    """os.lstat of `path`, only if it is a regular file (not a symlink, directory, fifo...)."""
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise OSError(f"{path} is not a regular file")
    return st


def _read_report(path) -> bytes:
    """Up to REPORT_CAP bytes of a regular file, opened without following a link (checked on the
    descriptor, so a swap after the lstat does not help)."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path} is not a regular file")
        chunks, left = [], REPORT_CAP
        while left > 0:
            b = os.read(fd, min(left, 65536))
            if not b:
                break
            chunks.append(b)
            left -= len(b)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _read(path):
    try:
        return _read_report(path)[:64 * 1024].decode("utf-8", "replace")
    except OSError:
        return ""


def _dead(rec, info, live, now) -> bool:
    """Window listed, Claude gone from it, on two ticks in a row (or its transcript is stale).

    Never true when the window listing failed (live is None) or the window is not listed."""
    name = rec["name"]
    if live is None or not live or name not in live or live[name]:
        if rec.get("dead_seen"):
            supervisor.update(name, remove=("dead_seen",))
        return False
    if now - (rec.get("started") or now) <= START_GRACE:
        return False
    if rec.get("dead_seen") or (info.exists and info.mtime and now - info.mtime > STALE_TRANSCRIPT):
        return True
    supervisor.update(name, {"dead_seen": now})
    return False


def _outcome(rec, live, now):
    """(event line, publish the report) once the investigation is over, else None."""
    work, proj = rec.get("work_report") or "", rec.get("project")
    try:
        st = _regular(work)
        has_report, settled = st.st_size > 0, now - st.st_mtime >= REPORT_SETTLE
    except OSError:
        has_report = settled = False
    info = transcript.read(rec.get("cwd") or "", rec.get("session_id") or "")
    said_done = info.last_is_final and (info.last_text or "").strip() == "DONE"
    dead = _dead(rec, info, live, now)
    if has_report and (said_done or dead or settled):
        lines = summary_of(_read(work)) or ["(no summary section)"]
        return f'{proj}: investigation done: {rec["report"]} — summary: "{" | ".join(lines)}"', True
    if said_done:
        return f"{proj}: investigation ended without a report", False
    if now - (rec.get("started") or now) > MAX_RUNTIME:
        return f"{proj}: investigation timed out after {MAX_RUNTIME // 60} min without a report", False
    if dead:
        return f"{proj}: investigation ended without a report", False
    return None


def _publish(rec):
    """Copy (at most REPORT_CAP bytes of) the worktree's report to the reports folder, atomically."""
    final = rec["report"]
    data = _read_report(rec["work_report"])
    os.makedirs(os.path.dirname(final), exist_ok=True)
    tmp = final + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, final)


def check(cfg, now, live=_LIST) -> list:
    """Event lines for finished investigations; each is reported once, then cleaned up.

    `live` is tmux.windows(); None means the listing failed, so nothing is judged dead."""
    from . import tick
    if live is _LIST:
        try:
            live = tmux.windows()
        except Exception:
            live = None
    lines = []
    for rec in _records():
        if rec.get("reported"):  # its event went out already; only cleanup is left to retry
            cleanup(rec)
            continue
        got = _outcome(rec, live, now)
        if not got:
            continue
        line, publish = got
        if publish:
            try:
                _publish(rec)
            except OSError as e:
                fails = int(rec.get("publish_fails") or 0) + 1
                supervisor.update(rec["name"], {"publish_fails": fails})
                tick.log(f"investigator: cannot publish {rec['work_report']} to {rec['report']}: {e} "
                         f"(try {fails} of {PUBLISH_TRIES})")
                if fails < PUBLISH_TRIES and now - (rec.get("started") or now) <= MAX_RUNTIME:
                    continue  # retried next tick; past the limit it ends as "without a report"
                line = f"{rec.get('project')}: investigation ended without a report"
        supervisor.update(rec["name"], {"reported": True})
        cleanup(rec)
        lines.append(line)
    return lines


def status_lines(now=None) -> list:
    rec = running()
    if rec is None:
        return []
    now = time.time() if now is None else now
    mins = int(max(0, now - (rec.get("started") or now)) // 60)
    return [f"{rec['name']}: running {mins}m: {rec.get('question')}", f"report: {rec.get('report')}"]
