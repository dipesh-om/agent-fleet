"""All filesystem locations used by agent-fleet, derived from $HOME."""
import os
import re
import shutil


def home() -> str:
    return os.environ.get("HOME") or os.path.expanduser("~")


LOCAL_BIN = os.path.join(".local", "bin")


def find_bin(name):
    """Full path of `name`: on PATH, else in ~/.local/bin (where the claude installer puts it, and
    a folder a timer or a minimal shell often lacks on PATH); None when neither has it."""
    found = shutil.which(name)
    if found:
        return found
    cand = os.path.join(home(), LOCAL_BIN, name)
    return cand if os.path.isfile(cand) and os.access(cand, os.X_OK) else None


def on_path(name):
    return shutil.which(name) is not None


def find_claude():
    return find_bin("claude")


def claude_cmd():
    """What to run for claude: the bare name when PATH has it (or it is nowhere, so the caller's
    not-found handling still applies), else the full ~/.local/bin path."""
    if on_path("claude"):
        return "claude"
    return find_claude() or "claude"


def config_path() -> str:
    return os.path.join(home(), ".config", "fleet", "config.yaml")


def private_dir(path) -> str:
    """Create `path` (mode 0700) and tighten it if it already exists and is ours: state, reports and
    the governor's folder can quote session transcripts, so other users on the host get no access."""
    os.makedirs(path, mode=0o700, exist_ok=True)
    try:
        st = os.stat(path)
        if st.st_uid == os.getuid() and st.st_mode & 0o077:
            os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def open_private(path, mode="w"):
    """open() that creates the file 0600 whatever the umask ('w', 'wb' or 'a')."""
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if mode.startswith("a") else os.O_TRUNC)
    fd = os.open(path, flags, 0o600)
    return os.fdopen(fd, mode)


def state_dir() -> str:
    return private_dir(os.path.join(home(), ".local", "state", "fleet"))


def sessions_path() -> str:
    return os.path.join(state_dir(), "sessions.json")


def tick_path() -> str:
    return os.path.join(state_dir(), "tick.json")


def projects_dir(cfg=None) -> str:
    p = (cfg or {}).get("projects") or "~/fleet"
    if p == "~" or p.startswith("~/"):
        p = home() + p[1:]
    return os.path.abspath(p)


def governor_dir() -> str:
    return os.path.join(projects_dir(), "governor")


def share_dir() -> str:
    """Installed share/agent-fleet folder, or the repo root in a checkout."""
    here = os.path.dirname(os.path.abspath(__file__))
    # installed: PREFIX/lib/agent-fleet/fleetlib -> PREFIX/share/agent-fleet
    installed = os.path.abspath(os.path.join(here, "..", "..", "..", "share", "agent-fleet"))
    if os.path.isdir(installed):
        return installed
    return os.path.abspath(os.path.join(here, "..", ".."))


def claude_project_dir(cwd: str) -> str:
    return os.path.join(home(), ".claude", "projects", re.sub(r"[^A-Za-z0-9]", "-", cwd.rstrip("/")))
