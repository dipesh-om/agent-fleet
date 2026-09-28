"""fleet set-model <track> <controller|reviewer|subagents> <alias> [--project P]"""
import os
import re
import sys

from .. import config, project, supervisor, tracksel, yamledit
from . import launch

USAGE = "usage: fleet set-model <track> <controller|reviewer|subagents> <alias> [--project <project>]"
ROLE_KEY = {"controller": "model", "reviewer": "reviewer", "subagents": "subagents"}
ALIAS_RE = re.compile(r"^[a-z][a-z0-9]*(\[[0-9a-z]+\])?$")


def _current(t, role):
    return {"controller": t.model, "reviewer": t.reviewer_model, "subagents": t.subagent_model}[role]


def _write_atomic(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as f:
        f.write(text)
    os.replace(tmp, path)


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
    if not ALIAS_RE.match(alias):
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
    rec = supervisor.get(reg)
    restarted = False
    if rec is not None:
        supervisor.register(dict(launch.track_record(p, p.tracks[t.name], cfg),
                                 enabled=rec.get("enabled", True)))
        if rec.get("enabled", True):
            supervisor.stop(reg)
            supervisor.sync()
            restarted = True
    tail = "restarted" if restarted else "file only — track not running"
    print(f"{t.name}: {role} {old} → {alias} ({tail})")
    return 0
