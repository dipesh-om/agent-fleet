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


def rules_block(cfg) -> str:
    """The standing human rules (config authority) as a markdown block for the top of state.md."""
    a = config.authority_for(cfg)
    ask = ", ".join(a["ask_before"]) or "(nothing listed)"
    return (f"{RULES_HEADING}\n"
            f"- ask before: {ask}\n"
            f"- may merge PRs: {'yes' if a['may_merge'] else 'no'} (only the human merges)\n\n")


def ensure_governor(cfg) -> str:
    """Register the governor if it is missing, make sure its files exist, enable it and sync."""
    gdir = paths.governor_dir()
    os.makedirs(os.path.join(gdir, "log"), exist_ok=True)
    state = os.path.join(gdir, "state.md")
    if not os.path.exists(state):
        with open(state, "w") as f:
            head = _header()  # only when created: an existing state.md is the governor's
            f.write(head if RULES_HEADING in head else rules_block(cfg) + head)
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
