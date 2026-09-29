"""The governor session: registration and safe delivery of event batches into its pane."""
import os
import time

from . import config, paths, say, supervisor, tmux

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


def rules_lines(cfg) -> str:
    """The auto-generated rules (config authority, then one line per project with its own override)."""
    a = config.authority_for(cfg)
    ask, merge = _rule_line(a)
    note = "only the human merges" if not a["may_merge"] else "the human allowed it in config.yaml"
    out = [f"- ask before: {ask}", f"- may merge PRs: {merge} ({note})"]
    try:
        from . import project
        projects = project.list_projects(cfg)
    except Exception:
        projects = []
    for p in projects:
        if p.authority is not None:
            ask, merge = _rule_line(config.authority_for(cfg, p.authority))
            out.append(f"- {p.name}: ask before {ask}, may merge: {merge}")
    return "\n".join(out) + "\n"


def _auto(cfg) -> str:
    return f"{RULES_BEGIN}\n{rules_lines(cfg)}{RULES_END}\n"


def refresh_rules(text, cfg) -> str:
    """`text` with the auto rules in place: only the marked lines are ever rewritten.

    A state.md whose Human rules section has the markers gets just that span replaced; one with the
    heading but no markers gets the markers right under the heading; one with no heading gets the
    whole section after the first H1 line. Everything else (the governor's own notes, standing rules
    written from chat) is left as it is.
    """
    h = text.find(RULES_HEADING)
    if h >= 0:
        b = text.find(RULES_BEGIN, h)
        e = text.find(RULES_END, b) if b >= 0 else -1
        if b >= 0 and e >= 0:
            end = e + len(RULES_END)
            end += 1 if text[end:end + 1] == "\n" else 0
            return text[:b] + _auto(cfg) + text[end:]
        eol = text.find("\n", h)
        eol = len(text) if eol < 0 else eol + 1
        head = text[:eol] + ("" if text[:eol].endswith("\n") else "\n")
        return head + _auto(cfg) + text[eol:]
    block = f"{RULES_HEADING}\n{_auto(cfg)}\n"
    if text.startswith("# "):
        eol = text.find("\n")
        eol = len(text) if eol < 0 else eol + 1
        rest = text[eol:]
        lead = text[:eol] + ("" if text[:eol].endswith("\n") else "\n")
        if rest.startswith("\n"):
            return lead + "\n" + block + rest[1:]
        return lead + "\n" + block + rest
    return block + text


def _write_atomic(path, text):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def ensure_governor(cfg) -> str:
    """Register the governor if it is missing, make sure its files exist, enable it and sync."""
    gdir = paths.governor_dir()
    os.makedirs(os.path.join(gdir, "log"), exist_ok=True)
    state = os.path.join(gdir, "state.md")
    try:
        with open(state) as f:
            old = f.read()
    except OSError:
        old = None
    new = refresh_rules(_header() if old is None else old, cfg)  # only the auto rules lines are ours
    if new != old:
        _write_atomic(state, new)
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
    msg = one_line(text)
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
