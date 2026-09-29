"""The on-demand investigator: a one-off, read-only session that answers one question with a report.

`start` registers it (kind `investigator`, name `<project>/investigate`) in its own tmux window with a
throwaway worktree of origin/<base> as its cwd. The supervisor never restarts it; the tick calls
`check`, which notices the report (or a death, or the time limit), returns one event line and
cleans up: unregister, kill our window, remove the throwaway worktree.
"""
import os
import re
import shutil
import time
import uuid

from . import config, gitops, paths, project, supervisor, tmux, transcript

KIND = "investigator"
SUFFIX = "investigate"
# The only permission mode this codebase launches sessions with. Anything stricter (plan, default)
# cannot run tests, or stalls on the first unattended prompt; read-only rests on the brief, the
# throwaway cwd and this being one short session.
MODE = "auto"
QUESTION_MAX = 2000
MAX_RUNTIME = 3600     # seconds; then the tick ends it
START_GRACE = 90       # seconds after start in which a window without Claude is not yet "dead"
SUMMARY_LINES = 5
SUMMARY_LINE_MAX = 160

_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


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


def running():
    """The registered investigator record, or None."""
    return next((s for s in supervisor.all_sessions() if s.get("kind") == KIND), None)


def worktree_of(p) -> str:
    return project.worktree_path(p, SUFFIX)


def _make_worktree(p) -> str:
    repo, path = p.repo, worktree_of(p)
    gitops._exclude_worktrees(repo)
    gitops.git(repo, "fetch", "origin")  # offline or no origin: carry on with what is local
    if os.path.lexists(path):  # ours by name (a track may not be called investigate): left by a crash
        if os.path.realpath(path) not in gitops.worktrees(repo):
            raise InvestigateError(f"{path} exists but is not a worktree of {repo}; move it away, nothing was deleted")
        gitops.git(repo, "worktree", "remove", "--force", path)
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
    if not path or not repo:
        return
    gitops.git(repo, "worktree", "remove", "--force", path)
    if os.path.isdir(path) and os.path.basename(path) == SUFFIX and \
            os.path.basename(os.path.dirname(path)) == "worktrees":
        shutil.rmtree(path, ignore_errors=True)
    gitops.git(repo, "worktree", "prune")


def _bullets(items):
    return "\n".join(f"- {x}" for x in items) if items else "- (none)"


def render_brief(p, question, worktree, report, template=None) -> str:
    if template is None:
        with open(os.path.join(paths.share_dir(), "templates", "investigator-brief.md")) as f:
            template = f.read()
    tracks = [f"`{project.worktree_path(p, t)}` (track `{t.name}`, branch `{t.branch}`; its transcripts: "
              f"`{paths.claude_project_dir(project.worktree_path(p, t))}`)" for t in p.tracks.values()]
    values = {
        "project": p.name, "base": p.base, "repo": p.repo, "worktree": worktree, "report": report,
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
    if SUFFIX in p.tracks:
        raise InvestigateError(f"{p.name} has a track named {SUFFIX}; its name is needed for the investigator")
    other = running()
    if other:
        raise InvestigateError(f"an investigation is already running: {other.get('question')}")
    if not launch.is_trusted(p.repo):
        raise InvestigateError(f"repo not trusted — ask the human to run: fleet-trust {p.repo}")
    model = config.model_for(cfg, "investigator", p.default_models)
    effort = config.effort_for(cfg, "investigator", p.default_effort)
    worktree = _make_worktree(p)
    report = report_path(question, time.strftime("%Y-%m-%d", time.localtime(now)))
    sdir = os.path.join(paths.state_dir(), "investigate")
    os.makedirs(sdir, exist_ok=True)
    brief = os.path.join(sdir, f"{p.name}-brief.md")
    with open(brief, "w") as f:
        f.write(render_brief(p, question, worktree, report))
    rec = {
        "name": name_for(p), "cwd": worktree, "rc": SUFFIX, "mode": MODE, "model": model, "effort": effort,
        "env": {"CLAUDE_CODE_SUBAGENT_MODEL": config.model_for(cfg, "subagents", p.default_models),
                "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": str(cfg["compactAt"])},
        "prompt": "Read and follow your brief: " + brief,
        "kind": KIND, "project": p.name, "question": question, "report": report, "repo": p.repo,
        "started": now, "session_id": str(uuid.uuid4()),
    }

    def guard(old, recs):
        busy = next((s for s in recs if s.get("kind") == KIND), None)
        if busy:
            raise InvestigateError(f"an investigation is already running: {busy.get('question')}")
    try:
        rec = supervisor.replace(rec, guard)
    except BaseException:
        _remove_worktree(p.repo, worktree)
        raise
    tmux.ensure_server()
    supervisor.start_window(rec)
    return rec


def cleanup(rec):
    """Unregister, kill our window, remove the throwaway worktree. Never raises past the first step."""
    supervisor.unregister(rec["name"])
    for step in (lambda: tmux.kill_window(rec["name"]),
                 lambda: _remove_worktree(rec.get("repo"), rec.get("cwd"))):
        try:
            step()
        except Exception as e:  # keep going: the record is already gone
            from . import tick
            tick.log(f"investigator cleanup: {e}")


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
        line = clean(re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", raw))
        if line:
            out.append(line if len(line) <= SUMMARY_LINE_MAX else line[:SUMMARY_LINE_MAX - 1].rstrip() + "…")
        if len(out) == SUMMARY_LINES:
            break
    return out


def _read(path):
    try:
        with open(path, errors="replace") as f:
            return f.read(64 * 1024)
    except OSError:
        return ""


def _outcome(rec, live, now):
    """The event line once the investigation is over, else None."""
    report = rec.get("report") or ""
    try:
        has_report = os.path.getsize(report) > 0
    except OSError:
        has_report = False
    proj = rec.get("project")
    if has_report:
        lines = summary_of(_read(report)) or ["(no summary section)"]
        return f"{proj}: investigation done: {report} — " + " / ".join(lines)
    info = transcript.read(rec.get("cwd") or "", rec.get("session_id") or "")
    if info.last_is_final and (info.last_text or "").strip() == "DONE":
        return f"{proj}: investigation ended without a report"
    age = now - (rec.get("started") or now)
    if age > MAX_RUNTIME:
        return f"{proj}: investigation timed out after {MAX_RUNTIME // 60} min without a report"
    if age > START_GRACE and not live.get(rec["name"]):
        return f"{proj}: investigation ended without a report"
    return None


def check(cfg, now, live=None) -> list:
    """Event lines for finished investigations; each one is cleaned up as it is reported."""
    if live is None:
        live = tmux.windows()
    lines = []
    for rec in [s for s in supervisor.all_sessions() if s.get("kind") == KIND]:
        line = _outcome(rec, live, now)
        if line:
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
