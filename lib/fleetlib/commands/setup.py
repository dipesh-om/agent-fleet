"""fleet setup [--check] [--yes]: idempotent machine setup, in spec order."""
import getpass
import os
import re
import shutil
import subprocess
import sys

from .. import config, paths

REMOTE_CONTROL = "! Remote Control: enable it for your org at claude.ai/admin-settings/claude-code"
CLAUDE_INSTALL = "curl -fsSL https://claude.ai/install.sh | bash"
PLIST = "dev.agent-fleet.tick.plist"
UNITS = ("fleet-tick.service", "fleet-tick.timer")


class Check:
    def __init__(self, name, ok, detail, fix=None, needs_consent=False, why="", soft=False):
        self.soft = soft  # not ok, but --check does not count it as a failure
        self.name, self.ok, self.detail = name, ok, detail
        self.fix, self.needs_consent, self.why = fix, needs_consent, why


def platform():
    p = os.environ.get("FLEET_PLATFORM")
    if p:
        return p
    return "mac" if sys.platform == "darwin" else "linux"


def out(cmd, check_code=False):
    """(exit code, stdout+stderr) of a command; (127, '') when it cannot run."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return 127, ""
    return r.returncode, r.stdout + r.stderr


def run_visible(cmd, **kw):
    print("  $ " + (cmd if isinstance(cmd, str) else " ".join(cmd)))
    return subprocess.run(cmd, **kw).returncode == 0


# ---- checks -------------------------------------------------------------

def _yaml_ok():
    try:
        import yaml  # noqa: F401
        return True
    except ImportError:
        return False


def check_packages(plat):
    missing = [b for b in ("git", "tmux", "gh", "python3") if not paths.find_bin(b)]
    if not _yaml_ok():
        missing.append("PyYAML")
    if plat == "mac":
        def fix():
            ok = True
            pk = [{"python3": "python"}.get(m, m) for m in missing if m != "PyYAML"]
            if pk:
                ok = run_visible(["brew", "install", *pk]) and ok
            if "PyYAML" in missing:
                ok = run_visible(["pip3", "install", "--user", "pyyaml"]) and ok
            return ok
        why = "installs the missing tools with brew and pip3"
    else:
        def fix():
            return (run_visible(["sudo", "apt-get", "update"])
                    and run_visible(["sudo", "apt-get", "install", "-y", "git", "tmux", "gh", "python3", "python3-yaml"]))
        why = "updates apt and installs the missing tools (needs sudo)"
    return Check("packages", not missing,
                 "tmux, git, python3, PyYAML" if not missing else "missing: " + ", ".join(missing),
                 fix, True, why)


OFF_PATH_NOTE = ('found in ~/.local/bin, which is not on PATH; add to your shell profile: '
                 'export PATH="$HOME/.local/bin:$PATH"')


def _off_path(name):
    return paths.find_bin(name) is not None and not paths.on_path(name)


def check_claude():
    claude = paths.find_claude()
    if not claude:
        def fix():
            return run_visible(CLAUDE_INSTALL, shell=True)
        return Check("claude", False, "claude: not installed", fix, True,
                     "downloads and runs the official installer: " + CLAUDE_INSTALL)
    note = f" ({OFF_PATH_NOTE})" if _off_path("claude") else ""
    _, ver = out([claude, "--version"])
    m = re.search(r"\d+\.\d+(\.\d+)*", ver)
    label = "claude " + m.group(0) if m else "claude"
    code, _ = out([claude, "auth", "status"])
    if code != 0:
        return Check("claude-login", False, "claude: logged out \u2014 run: claude  then /login" + note)
    return Check("claude-login", True, label + ", logged in" + note)


def check_gh():
    gh = paths.find_bin("gh")
    if not gh:
        return Check("gh-login", False, "gh: not installed")
    code, text = out([gh, "auth", "status"])
    if code != 0:
        return Check("gh-login", False, "gh: logged out \u2014 run: gh auth login")
    scopes = " ".join(re.findall(r"[Ss]copes?:(.*)", text))
    scoped = re.search(r"\brepo\b", scopes) is not None
    note = f" ({OFF_PATH_NOTE})" if _off_path("gh") else ""
    return Check("gh-login", True, "gh logged in" + (" (repo scope)" if scoped else "") + note)


def _share(*p):
    return os.path.join(paths.share_dir(), *p)


def _fill(text):
    return text.replace("__HOME__", paths.home())


def check_timer_linux():
    home = paths.home()
    unit_dir = os.path.join(home, ".config", "systemd", "user")
    code, text = out(["systemctl", "--user", "is-active", "fleet-tick.timer"])
    active = code == 0 and text.strip() == "active"

    def fix():
        os.makedirs(unit_dir, exist_ok=True)
        for u in UNITS:
            shutil.copyfile(_share("systemd", u), os.path.join(unit_dir, u))
        return (run_visible(["systemctl", "--user", "daemon-reload"])
                and run_visible(["systemctl", "--user", "enable", "--now", "fleet-tick.timer"]))
    timer = Check("timer", active, "fleet-tick.timer active" if active else "fleet-tick.timer: not active",
                  fix, False, "installs the fleet-tick timer as a systemd user unit (every 2 minutes)")
    user = getpass.getuser()
    _, ltext = out(["loginctl", "show-user", user, "-p", "Linger"])
    linger = "Linger=yes" in ltext
    lc = Check("linger", linger, "lingering on" if linger else "lingering off: the timer stops when you log out",
               lambda: run_visible(["sudo", "loginctl", "enable-linger", user]), True,
               "keeps your user services running without a login (needs sudo)")
    return [timer, lc]


def check_timer_mac():
    home = paths.home()
    plist = os.path.join(home, "Library", "LaunchAgents", PLIST)
    code, _ = out(["launchctl", "list", "dev.agent-fleet.tick"])
    loaded = code == 0 and os.path.exists(plist)

    def fix():
        os.makedirs(os.path.dirname(plist), exist_ok=True)
        with open(_share("launchd", PLIST)) as f:
            text = _fill(f.read())
        with open(plist, "w") as f:
            f.write(text)
        ok = run_visible(["launchctl", "load", "-w", plist])
        print("  note: the timer stops while the laptop sleeps")
        return ok
    return [Check("timer", loaded, "dev.agent-fleet.tick loaded" if loaded else "dev.agent-fleet.tick: not loaded",
                  fix, False, "installs a launchd agent that runs fleet-tick every 2 minutes")]


def check_config():
    ok = os.path.exists(paths.config_path())
    return Check("config", ok, "config " + paths.config_path() if ok else "config: using defaults (no file yet)",
                 config.write_default_config, False, "writes the default config file", soft=True)


def all_checks(plat):
    cs = [check_packages(plat), check_claude(), check_gh()]
    cs += check_timer_mac() if plat == "mac" else check_timer_linux()
    cs.append(check_config())
    return cs


def render(checks):
    lines, skip = [], set()
    by = {c.name: c for c in checks}
    if "timer" in by and "linger" in by and by["timer"].ok and by["linger"].ok:
        lines.append("✓ " + by["timer"].detail + ", " + by["linger"].detail)
        skip = {"timer", "linger"}
    for c in checks:
        if c.name in skip:
            continue
        lines.append(("✓ " if c.ok or c.soft else "! ") + c.detail)
    lines.append(REMOTE_CONTROL)
    return lines


def confirm(question, yes):
    if yes:
        print(f"{question} [y/N] y")
        return True
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        print()
        return False


USAGE = "usage: fleet setup [--check] [--yes]"


def run(args) -> int:
    if any(a not in ("--check", "--yes", "-y") for a in args):
        print(USAGE, file=sys.stderr)
        return 1
    check_only = "--check" in args
    yes = "--yes" in args or "-y" in args
    plat = platform()
    checks = all_checks(plat)
    if check_only:
        print("\n".join(render(checks)))
        return 0 if all(c.ok or c.soft for c in checks) else 1
    unresolved = 0
    for c in checks:
        if c.ok:
            print("✓ " + c.detail)
            continue
        print("! " + c.detail)
        if c.fix is None:
            unresolved += 1
            continue
        print("  " + c.why)
        if c.needs_consent and not confirm("  go ahead?", yes):
            print("  skipped")
            unresolved += 1
            continue
        try:
            if c.fix() is False:
                unresolved += 1
        except (OSError, config.ConfigError) as e:
            print(f"  failed: {e}")
            unresolved += 1
    print(REMOTE_CONTROL)
    return 1 if unresolved else 0
