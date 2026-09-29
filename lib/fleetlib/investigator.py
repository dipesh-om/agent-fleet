"""The on-demand investigator: a one-off session that answers one question with a report.

`start` registers it (kind `investigator`, name `<project>/investigate`) in its own tmux window, with
a detached checkout of origin/<base> as its cwd (a fresh remoteless clone with --run-tests). The tick
(`check`) notices the report (the final message between markers, or with --run-tests also
`<cwd>/.fleet-report.md`), a death, or the time limit, returns one event line, writes the report to
the reports folder and cleans up: kill our window, remove the folder, unregister last (so a failed
step is retried by the next tick). The supervisor never restarts it.

Default: Claude Code's plan mode plus deny rules (`--disallowedTools`) for the write tools, git push,
gh, fleet and tmux. That is enforced by Claude Code, but it is not a sandbox: read-only Bash commands,
commands allowed by the repo's or user's settings, hooks and MCP tools may still run, and remote
control lets whoever drives the session change the mode. With --run-tests it runs in auto mode with a
full shell in a throwaway clone; the rules in its brief are a request, not enforced.
"""
import contextlib
import fcntl
import json
import os
import re
import stat
import time
import uuid

from . import config, events, gitops, paths, project, supervisor, textsafe, tmux, transcript

KIND = "investigator"
SUFFIX = "investigate"
# Default: Claude Code's plan mode, which it enforces as read-only (no edits, no commands that change
# anything). --run-tests: auto mode with a full shell in a throwaway clone; nothing is enforced there.
PLAN_MODE = "plan"
DENY_BASH = ("Bash(git push:*)", "Bash(gh:*)", "Bash(fleet:*)", "Bash(fleet-*:*)", "Bash(tmux:*)")
DENY_PLAN = ("Edit", "Write", "NotebookEdit") + DENY_BASH
TEST_MODE = "auto"
MARK_START, MARK_END = "<<<FLEET-REPORT", "FLEET-REPORT>>>"
TAIL_BYTES = 3 * 1024 * 1024   # how much of the end of the transcript is searched for the final message
# variables the session should not inherit: tokens and agents that could push or call GitHub
SCRUB_PATTERN = re.compile(r".*(_TOKEN|_PASSWORD|_API_KEY|_SECRET.*|_PAT|_KEY|_CREDENTIALS)$|^DATABASE_URL$", re.I)
SCRUB_KEEP = re.compile(r"^(ANTHROPIC_|CLAUDE_)")   # Claude Code's own login
SCRUB = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GIT_ASKPASS",
         "SSH_ASKPASS", "SSH_AUTH_SOCK", "GIT_SSH", "GIT_SSH_COMMAND", "NPM_TOKEN", "AWS_ACCESS_KEY_ID",
         "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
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


# copied GIT_CONFIG entries that carry credentials or rewrite URLs are not passed on
_DROP_GIT = re.compile(r"extraheader|credential|^url\..*insteadof", re.I)


def refuse_adopted(old, everyone):
    """supervisor.replace guard: never overwrite an adopted record that happens to share our name."""
    if old is not None and old.get("adopted"):
        raise InvestigateError(f"{old.get('name')} is an adopted session; fleet adopt --remove it first")


def harden_env(environ=None) -> dict:
    """Env for the investigator. GIT_CONFIG_* entries already in `environ` come first, ours after."""
    environ = os.environ if environ is None else environ
    try:
        n = int(environ.get("GIT_CONFIG_COUNT", "0"))
    except ValueError:
        n = 0
    env, kept = {}, []
    for i in range(max(0, min(n, 100))):
        k, v = environ.get(f"GIT_CONFIG_KEY_{i}"), environ.get(f"GIT_CONFIG_VALUE_{i}")
        if k is None or v is None:
            break
        if not _DROP_GIT.search(k):
            kept.append((k, v))
    n = len(kept)
    for i, (k, v) in enumerate(kept):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = k, v
    for j, (k, v) in enumerate(_HARDEN_GIT):
        env[f"GIT_CONFIG_KEY_{n + j}"], env[f"GIT_CONFIG_VALUE_{n + j}"] = k, v
    env["GIT_CONFIG_COUNT"] = str(n + len(_HARDEN_GIT))
    env["TMUX"] = env["TMUX_PANE"] = ""
    return env


# control characters, bidi overrides and isolates, zero-width characters and the BOM
_KEEP = re.compile("[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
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


def scrub_names(environ=None) -> list:
    """Variables to unset: the fixed list plus every credential-looking name in `environ`."""
    environ = os.environ if environ is None else environ
    extra = [k for k in environ if SCRUB_PATTERN.match(k) and not SCRUB_KEEP.match(k)]
    return sorted(set(SCRUB) | set(extra))


def startup_text(rec) -> str:
    if rec.get("run_tests"):
        return (f"investigating ({rec['model']}; may run tests in a throwaway clone; "
                "asked not to edit the real repo (not enforced))")
    return f"investigating ({rec['model']}; read-only (enforced by plan mode); not a sandbox)"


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


def _is_our_clone(repo, path) -> bool:
    """A clone left by an earlier run: exactly our path (no links), a `.git` directory, no remotes."""
    want = os.path.join(os.path.realpath(repo), ".claude", "worktrees", SUFFIX)
    if os.path.islink(path) or os.path.realpath(path) != want or not os.path.isdir(os.path.join(path, ".git")):
        return False
    r = gitops.git(path, "remote")
    return r.returncode == 0 and not r.stdout.strip()


def _make_worktree(p, clone=False) -> str:
    """The investigator's folder: a detached worktree of origin/<base>, or (clone) a fresh clone of the
    local repo at that commit with no remote at all."""
    repo, path = p.repo, worktree_of(p)
    busy = next(iter(_records()), None)
    if busy:  # checked again here, on the records themselves: never touch a live run's folder
        raise _busy(busy)
    gitops.exclude_line(repo, gitops.EXCLUDE_LINE)
    gitops.exclude_line(repo, WORK_REPORT)
    gitops.git(repo, "fetch", "origin")  # offline or no origin: carry on with what is local
    if os.path.lexists(path):  # ours by name (a track may not be called investigate): left by a crash
        if os.path.realpath(path) in gitops.worktrees(repo):
            gitops.git(repo, "worktree", "remove", "-f", "-f", path)
            gitops.git(repo, "worktree", "prune")
        elif _is_our_clone(repo, path):
            import shutil
            shutil.rmtree(path)
        else:
            raise InvestigateError(f"{path} exists but is not a worktree of {repo}; move it away, "
                                   "nothing was deleted")
    ref = next((r for r in (f"origin/{p.base}", p.base) if gitops._ref_exists(repo, r)), None)
    if ref is None:
        raise InvestigateError(f"neither origin/{p.base} nor {p.base} exists in {repo}")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        if not clone:
            gitops.git(repo, "worktree", "add", "--detach", path, ref, check=True)
            return path
        src = "refs/remotes/" + ref if ref.startswith("origin/") else "refs/heads/" + ref
        gitops.git(repo, "clone", "-q", "--no-hardlinks", "--no-checkout", repo, path, check=True)
        gitops.git(path, "fetch", "-q", "--no-tags", repo, src, check=True)
        gitops.git(path, "checkout", "-q", "--detach", "FETCH_HEAD", check=True)
        gitops.git(path, "remote", "remove", "origin", check=True)
        gitops.exclude_line(path, WORK_REPORT)
    except gitops.GitError as e:
        _remove_worktree(repo, path)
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


def render_brief(p, question, worktree, work_report, template=None, run_tests=False) -> str:
    if template is None:
        name = "investigator-brief-tests.md" if run_tests else "investigator-brief.md"
        with open(os.path.join(paths.share_dir(), "templates", name)) as f:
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


def start(cfg, p, question, now=None, run_tests=False) -> dict:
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
        worktree = _make_worktree(p, clone=run_tests)  # under the lock and with no record: ours
        gh_dir = os.path.join(paths.state_dir(), "investigate", "gh-" + uuid.uuid4().hex[:12])
        os.makedirs(gh_dir, exist_ok=True)
        work_report = os.path.join(worktree, WORK_REPORT)
        report = report_path(question, time.strftime("%Y-%m-%d", time.localtime(now)))
        brief = os.path.join(paths.state_dir(), "investigate", f"{p.name}-brief.md")
        rec = {
            "name": name_for(p), "cwd": worktree, "rc": SUFFIX, "mode": TEST_MODE if run_tests else PLAN_MODE,
            "run_tests": bool(run_tests), "unset": scrub_names(), "gh_dir": gh_dir,
            "disallowed": list(DENY_BASH if run_tests else DENY_PLAN), "user_settings_only": True, "model": model, "effort": effort,
            "env": {"CLAUDE_CODE_SUBAGENT_MODEL": config.model_for(cfg, "subagents", p.default_models),
                    "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": str(cfg["compactAt"]), **harden_env(),
                    "GH_CONFIG_DIR": gh_dir, "GIT_TERMINAL_PROMPT": "0"},
            "prompt": "Read and follow your brief: " + brief,
            "kind": KIND, "project": p.name, "question": question, "report": report,
            "work_report": work_report, "brief": brief, "repo": p.repo,
            "started": now, "session_id": str(uuid.uuid4()),
        }
        try:
            os.makedirs(os.path.dirname(brief), exist_ok=True)
            with paths.open_private(brief) as f:
                f.write(render_brief(p, question, worktree, work_report, run_tests=run_tests))
            rec = supervisor.replace(rec, refuse_adopted)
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
    if rec.get("gh_dir"):
        import shutil
        shutil.rmtree(rec["gh_dir"], ignore_errors=True)
    supervisor.unregister(rec["name"])
    return True


def stop(rec) -> bool:
    """End it now. A report that is already finished is kept (published) first; nothing else is written.

    Once its event went out (`reported`) this is just the cleanup."""
    if not rec.get("reported"):
        try:
            data = _best_report(rec)
            if data:
                _publish(rec, data)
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


def event_summary(lines) -> str:
    """Summary lines as the inside of the quoted part of an event: no quote mark, no entry separator."""
    return " | ".join(textsafe.neutral(textsafe.strip(x).replace('"', "'")) for x in lines)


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


def _extract(text):
    """The report between the marker lines of a message (the last block), sanitised, capped; else None."""
    lines = (text or "").split("\n")
    starts = [i for i, l in enumerate(lines) if l.strip() == MARK_START]
    if len(starts) != 1:  # none, or a message that reproduces the marker: not a report
        return None
    ends = [i for i in range(starts[0] + 1, len(lines)) if lines[i].strip() == MARK_END]
    if not ends:
        return None
    return _clean_bytes("\n".join(lines[starts[0] + 1:ends[-1]]).encode("utf-8", "replace"))


def _clean_bytes(data):
    """Report bytes with control, bidi and zero-width characters removed, capped; None when empty."""
    body = _KEEP.sub("", data.decode("utf-8", "replace")).strip()
    return body.encode("utf-8", "replace")[:REPORT_CAP] or None


def _final_message(rec):
    """(final, text, pending): does the investigator's own transcript end on a finished assistant message
    (or an ExitPlanMode call holding a plan), what did it say, and is the last thing a tool call nobody
    has answered yet. Only its own session file, never through a link; never raises."""
    try:
        path = transcript.path_for(rec.get("cwd") or "", rec.get("session_id") or "")
        _regular(path)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return False, None, False
            start = max(0, st.st_size - TAIL_BYTES)
            os.lseek(fd, max(0, start - 1), os.SEEK_SET)  # one byte early: see transcript._tail_records
            chunks = []
            while True:
                b = os.read(fd, 1 << 20)
                if not b:
                    break
                chunks.append(b)
        finally:
            os.close(fd)
    except OSError:
        return False, None, False
    data = b"".join(chunks)
    if start > 0:
        nl = data.find(b"\n")
        data = b"" if nl < 0 else data[nl + 1:]
    texts, final, pending = [], False, False
    for raw in data.split(b"\n"):
        try:
            r = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(r, dict):
            continue
        if r.get("type") == "user":
            texts, final, pending = [], False, False
            continue
        msg = r.get("message")
        if r.get("type") != "assistant" or not isinstance(msg, dict):
            continue
        blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
        texts += [b["text"] for b in blocks if isinstance(b, dict) and b.get("type") == "text"
                  and isinstance(b.get("text"), str) and b["text"]]
        plans = [b["input"]["plan"] for b in blocks if isinstance(b, dict) and b.get("type") == "tool_use"
                 and b.get("name") == "ExitPlanMode" and isinstance(b.get("input"), dict)
                 and isinstance(b["input"].get("plan"), str)]
        texts += plans  # a report in the plan awaiting approval counts as the final message
        pending = any(isinstance(b, dict) and b.get("type") == "tool_use" for b in blocks)
        final = msg.get("stop_reason") == "end_turn" or bool(plans)
    return (final and bool(texts)), ("\n".join(texts) if texts else None), pending


def _transcript_report(rec):
    final, text, _pending = _final_message(rec)
    return _extract(text) if final else None


def _file_ok(rec):
    """(exists as a non-empty regular file, old enough to be final); run-tests mode only."""
    if not rec.get("run_tests"):
        return False, False
    try:
        st = _regular(rec.get("work_report") or "")
    except OSError:
        return False, False
    return st.st_size > 0, time.time() - st.st_mtime >= REPORT_SETTLE


def _best_report(rec):
    """Bytes of a finished report (the file first, else the final message), or None."""
    if _file_ok(rec)[0]:
        try:
            return _clean_bytes(_read_report(rec["work_report"]))
        except OSError:
            pass
    return _transcript_report(rec)


def _outcome(rec, live, now):
    """(event line, report bytes to publish or True for the file) once the investigation is over, else None."""
    proj = rec.get("project")
    has_file, settled = _file_ok(rec)
    if has_file:  # the settle time is measured against `now`, which tests move
        try:
            settled = now - os.lstat(rec["work_report"]).st_mtime >= REPORT_SETTLE
        except OSError:
            settled = False
    info = transcript.read(rec.get("cwd") or "", rec.get("session_id") or "")
    final, text, pending = _final_message(rec)
    tr = _extract(text) if final else None
    dead = _dead(rec, info, live, now)
    if has_file and (tr or (final and (text or "").strip() == "DONE") or dead or settled):
        lines = summary_of(_read(rec["work_report"])) or ["(no summary section)"]
        return f'{proj}: investigation done: {rec["report"]} \u2014 summary: "{event_summary(lines)}"', True
    if not has_file and tr:
        lines = summary_of(tr.decode("utf-8", "replace")) or ["(no summary section)"]
        return f'{proj}: investigation done: {rec["report"]} \u2014 summary: "{event_summary(lines)}"', tr
    if final and not has_file:
        return f"{proj}: investigation ended without a report", False
    if pending and not rec.get("run_tests") and info.mtime and now - info.mtime > STALE_TRANSCRIPT:
        # plan mode: a tool call nobody answers is a permission prompt (or ExitPlanMode) waiting for a human
        return f"{proj}: investigation ended without a report", False
    if now - (rec.get("started") or now) > MAX_RUNTIME:
        return f"{proj}: investigation timed out after {MAX_RUNTIME // 60} min without a report", False
    if dead:
        return f"{proj}: investigation ended without a report", False
    return None


def _publish(rec, data=None):
    """Write the report (the worktree's file unless `data` is given; at most REPORT_CAP bytes) to the
    reports folder, atomically."""
    final = rec["report"]
    if data is None:
        data = _clean_bytes(_read_report(rec["work_report"])) or b""
    paths.private_dir(os.path.dirname(final))
    tmp = final + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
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
                _publish(rec, None if publish is True else publish)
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
