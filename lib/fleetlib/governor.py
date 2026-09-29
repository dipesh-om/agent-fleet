"""The governor session: registration and safe delivery of event batches into its pane."""
import os
import re
import time

from . import config, paths, say, supervisor, textsafe, tmux

NAME = "governor"
DEFAULT_HEADER = "# Governor state\n"
TEMPLATE = os.path.join("skills", "fleet-governor", "state-template.md")


def _header():
    try:
        with open(os.path.join(paths.share_dir(), TEMPLATE)) as f:
            return f.read()
    except OSError:
        return DEFAULT_HEADER


RULES_HEADING = "## Human rules (read first)"
RULES_BEGIN, RULES_END = "<!-- fleet:rules -->", "<!-- /fleet:rules -->"


def _rule_line(a):
    ask = ", ".join(a["ask_before"]) or "(nothing listed)"
    return ask, "yes" if a["may_merge"] else "no"


def _project_lines(cfg):
    """One line per project that has its own authority; a project whose fleet.yaml cannot be read
    gets the strictest line instead of vanishing from the rules."""
    from . import project
    out = []
    try:
        names = sorted(os.listdir(paths.projects_dir(cfg)))
    except OSError:
        return out
    for name in names:
        if name == "governor" or not os.path.isfile(os.path.join(paths.projects_dir(cfg), name, "fleet.yaml")):
            continue
        try:
            p = project.load_project(name, cfg)
        except Exception:
            out.append(f"- {name}: fleet.yaml unreadable, ask before everything")
            continue
        if p.authority is not None:
            ask, merge = _rule_line(config.authority_for(cfg, p.authority))
            out.append(f"- {p.name}: ask before {ask}, may merge: {merge}")
    return out


def rules_lines(cfg) -> str:
    """The auto-generated rules (config authority, then one line per project with its own override)."""
    a = config.authority_for(cfg)
    ask, merge = _rule_line(a)
    note = "only the human merges" if not a["may_merge"] else "the human allowed it in config.yaml"
    out = [f"- ask before: {ask}", f"- may merge PRs: {merge} ({note})"]
    return "\n".join(out + _project_lines(cfg)) + "\n"


def _auto(cfg) -> str:
    return f"{RULES_BEGIN}\n{rules_lines(cfg)}{RULES_END}\n"


_B, _E = re.escape(RULES_BEGIN), re.escape(RULES_END)
_SPAN = re.compile(rf"[ \t]*{_B}(?:(?!{_B}).)*?{_E}[ \t]*\n?", re.S)
_ORPHAN_BEGIN = re.compile(rf"[ \t]*{_B}[^\n]*\n?(?:(?![ \t]*\n)(?!#)[^\n]*\n?)*")
_ORPHAN_END = re.compile(rf"[ \t]*{_E}[ \t]*\n?")


def refresh_rules(text, cfg) -> str:
    """`text` with exactly one auto-rules span, directly under the Human rules heading.

    Every existing span is removed wherever it is (also an orphan marker with its lines up to the next
    blank line or heading), then one fresh span goes under the heading; with no heading the whole
    section goes first, so a file with the section is always shaped like the template. Everything else
    (the governor's notes, the standing rules written from chat) is left as it is.
    """
    text = _SPAN.sub("", text)
    text = _ORPHAN_BEGIN.sub("", text)
    text = _ORPHAN_END.sub("", text)
    h = text.find(RULES_HEADING)
    if h >= 0:
        eol = text.find("\n", h)
        eol = len(text) if eol < 0 else eol + 1
        head = text[:eol] + ("" if text[:eol].endswith("\n") else "\n")
        return head + _auto(cfg) + text[eol:]
    return f"{RULES_HEADING}\n{_auto(cfg)}\n" + text


def _sig(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _write_atomic(path, text, mode=None):
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with paths.open_private(tmp) as f:
            f.write(text)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def update_state(state, cfg, tries=3):
    """Create state.md, or refresh its Human rules span, without losing a write made meanwhile.

    The file is compared (mtime, size) before it is read and again before it is replaced; a change in
    between means someone else wrote, so it reads again (at most `tries` times, then it leaves the file
    alone). It runs when the governor is launched or (re)registered, not while the governor is running.
    """
    for _ in range(tries):
        before = _sig(state)
        try:
            with open(state) as f:
                old = f.read()
        except OSError:
            old = None
        new = refresh_rules(_header() if old is None else old, cfg)
        if new == old:
            return True
        if _sig(state) != before:
            continue
        try:
            mode = os.stat(state).st_mode & 0o7777 if before else None
            _write_atomic(state, new, mode)
        except OSError:
            return False
        return True
    return False


def ensure_governor(cfg) -> str:
    """Register the governor if it is missing, make sure its files exist, enable it and sync."""
    gdir = paths.governor_dir()
    paths.private_dir(gdir)
    paths.private_dir(os.path.join(gdir, "log"))
    state = os.path.join(gdir, "state.md")
    update_state(state, cfg)  # only the auto rules span is ours
    if supervisor.get(NAME) is None:
        supervisor.register({
            "name": NAME, "cwd": gdir, "rc": NAME,
            "model": config.model_for(cfg, "governor"),
            "effort": config.effort_for(cfg, "governor"),
            "mode": "auto",
            "env": {"CLAUDE_CODE_SUBAGENT_MODEL": config.model_for(cfg, "subagents"),
                    "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": str(cfg["compactAt"])},
            "prompt": f"Use the fleet-governor skill. Read {state} first.",
            "kind": "governor",
        })
        line = f"{NAME}: registered"
    else:
        line = f"{NAME}: already registered"
    supervisor.set_enabled(NAME, True)
    supervisor.sync()
    return line


def one_line(text) -> str:
    return " / ".join(x for x in (s.strip() for s in text.splitlines()) if x)


blocked = False  # set by deliver: text was typed but Enter failed, so the input box now holds it


def _ok(r) -> bool:
    """A tmux send result: True, or a CompletedProcess with returncode 0."""
    return r is True or getattr(r, "returncode", 1) == 0


def deliver(text) -> bool:
    """Type one batch into the governor's input and submit it.

    False (nothing typed) when the governor is not registered, enabled and running Claude,
    is busy or in a dialog, or has unsent text (a placeholder is not unsent text).
    """
    global blocked
    blocked = False
    msg = textsafe.strip(one_line(text))
    if not msg or msg[0] in "/!#":  # a leading / ! # would be a command, a shell line or a note
        raise ValueError("event text must not start with / ! # or be empty")
    rec = supervisor.get(NAME)
    if rec is None or not rec.get("enabled", True):
        return False
    if not tmux.windows().get(NAME):
        return False
    pane = say.Pane(NAME)  # a placeholder (`Try "..."`, dim text) counts as an empty box
    if pane.unsafe or pane.cont or not pane.empty:
        return False
    if not _ok(tmux.send_literal(NAME, msg)):
        return False
    time.sleep(0.2)  # let the TUI take the text before Enter
    if not _ok(tmux.send_keys(NAME, "Enter")):
        blocked = True
        return False
    return True
