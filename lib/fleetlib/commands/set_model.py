"""fleet set-model <track> <controller|reviewer|subagents> <alias> [--project P]"""
import os
import re
import sys

from .. import config, project, supervisor, tracksel, yamledit
from . import launch

USAGE = "usage: fleet set-model <track> <controller|reviewer|subagents> <alias> [--project <project>]"
ROLE_KEY = {"controller": "model", "reviewer": "reviewer", "subagents": "subagents"}
YAML_NON_STRINGS = {"yes", "no", "on", "off", "true", "false", "null", "y", "n", "~"}
MARK_RE = re.compile(r"(<!-- fleet:reviewer -->).*?(<!-- /fleet:reviewer -->)", re.S)
ALIAS_RE = re.compile(r"^[a-z][a-z0-9]*(\[[0-9a-z]+\])?$")


def _current(t, role):
    return {"controller": t.model, "reviewer": t.reviewer_model, "subagents": t.subagent_model}[role]


def _write_atomic(path, text):
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", newline="") as f:
            f.write(text)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _update_brief(path, alias):
    """Rewrite the reviewer alias between the markers; False when there is nothing to update."""
    try:
        with open(path, newline="") as f:
            text = f.read()
        new, n = MARK_RE.subn(lambda m: m.group(1) + alias + m.group(2), text)
        if n == 0:
            return False
        _write_atomic(path, new)
    except OSError:
        return False
    return True


def run(args) -> int:
    if any(a in ("-h", "--help") for a in args):
        print(USAGE)
        return 0
    try:
        proj, pos = tracksel.parse_project_flag(args, USAGE)
    except ValueError as e:
        print(f"fleet set-model: {e}\n{USAGE}", file=sys.stderr)
        return 1
    if len(pos) != 3:
        print(f"fleet set-model: expected <track> <role> <alias>\n{USAGE}", file=sys.stderr)
        return 1
    name, role, alias = pos
    # Validate everything before any file is touched.
    if role not in ROLE_KEY:
        print(f"fleet set-model: unknown role '{role}' (use controller, reviewer or subagents)", file=sys.stderr)
        return 1
    try:
        config.check_model(alias, "alias")
    except config.ConfigError:
        print(f"fleet set-model: '{alias}' is a pinned model id; use an alias such as sonnet", file=sys.stderr)
        return 1
    if alias.lower() in YAML_NON_STRINGS:
        print(f"fleet set-model: '{alias}' would be read as a YAML value, not a name; "
              "use an alias such as sonnet", file=sys.stderr)
        return 1
    if not ALIAS_RE.fullmatch(alias):
        print(f"fleet set-model: '{alias}' is not a model alias; use an alias such as sonnet or opus",
              file=sys.stderr)
        return 1
    try:
        cfg = config.load_config()
        sel = tracksel.resolve(name, cfg, proj)
        p, t = sel
        fpath = os.path.join(p.dir, "fleet.yaml")
        with open(fpath, newline="") as f:
            text = f.read()
        old = _current(t, role)
        new_text = yamledit.set_track_key(text, t.name, ROLE_KEY[role], alias)
    except (config.ConfigError, tracksel.SelectError, ValueError, OSError) as e:
        print(f"fleet set-model: {e}", file=sys.stderr)
        return 1
    try:
        _write_atomic(fpath, new_text)
        p = project.load_project(p.dir, cfg)
    except (OSError, project.ProjectError) as e:
        print(f"fleet set-model: {e}", file=sys.stderr)
        return 1
    reg = f"{p.name}/{t.name}"
    if role == "reviewer":
        # The reviewer model lives in the brief text, not in the session: no restart.
        if _update_brief(p.tracks[t.name].brief, alias):
            print(f'{t.name}: reviewer {old} \u2192 {alias} (brief updated; tell the track: '
                  f'fleet-say {reg} "reviewer model is now {alias}, re-read your brief")')
        else:
            print("fleet set-model: brief not updated: no reviewer marker", file=sys.stderr)
            print(f"{t.name}: reviewer {old} \u2192 {alias} (file only \u2014 brief not updated)")
        return 0
    rec = supervisor.get(reg)
    restarted = False
    adopted = rec is not None and rec.get("adopted")
    if adopted:
        rec = None  # an adopted session is never restarted or rewritten
    if rec is not None:
        supervisor.register(dict(launch.track_record(p, p.tracks[t.name], cfg),
                                 enabled=rec.get("enabled", True)))
        if rec.get("enabled", True):
            supervisor.stop(reg)
            supervisor.sync()
            restarted = True
    tail = ("restarted" if restarted else "file only — track is adopted, not restarted" if adopted
            else "file only — track not running")
    print(f"{t.name}: {role} {old} → {alias} ({tail})")
    return 0
