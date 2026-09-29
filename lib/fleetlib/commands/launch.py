"""fleet launch [--project P] [track...]: worktrees, per-track setup, pinned sessions."""
import importlib
import json
import os
import subprocess
import sys

from .. import config, github, gitops, paths, project, supervisor

USAGE = "usage: fleet launch [--project <project>] [track...]"


def track_record(p, t, cfg):
    """The supervisor record for a track. Pure: launch and set-model build identical records."""
    return {
        "name": f"{p.name}/{t.name}", "cwd": project.worktree_path(p, t), "rc": t.name,
        "mode": t.mode, "model": t.model, "effort": t.effort,
        "env": {"CLAUDE_CODE_SUBAGENT_MODEL": t.subagent_model,
                "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": str(t.compact_at)},
        "prompt": "Read and follow your brief: " + t.brief,
        "kind": "track", "project": p.name, "track": t.name,
        # a track has no reason to type into another session: with these it cannot pass as the human
        "disallowed": list(supervisor.TRACK_DENY),
    }


def is_trusted(repo):
    try:
        with open(os.path.join(paths.home(), ".claude.json")) as f:
            projs = json.load(f).get("projects") or {}
    except (OSError, ValueError, AttributeError):
        return False
    for key in {repo, os.path.realpath(repo)}:
        if isinstance(projs.get(key), dict) and projs[key].get("hasTrustDialogAccepted") is True:
            return True
    return False


def _merged(p, name, cache):
    key = (p.name, name)
    if cache is None:
        return github.is_merged(p, name)
    if key not in cache:
        cache[key] = github.is_merged(p, name)
    return cache[key]


def _run_setup(t, cwd):
    env = dict(os.environ, FLEET_TRACK=t.name, FLEET_PORT_OFFSET=str(t.port_offset))
    try:
        r = subprocess.run(["bash", "-lc", t.setup], cwd=cwd, env=env, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=1800)
    except subprocess.TimeoutExpired:
        return None, "timed out"
    tail = "\n".join((r.stdout + r.stderr).strip().splitlines()[-10:])
    return r.returncode, tail


OK, WAITING, RUNNING, FAILED = "ok", "waiting", "running", "failed"


def _launch(p, t, cfg, merged_cache=None):
    """(status, line). status: ok (started), running, waiting or failed."""
    name = f"{p.name}/{t.name}"
    rec = supervisor.get(name)
    if rec and rec.get("adopted"):
        return RUNNING, f"{t.name}: adopted (fleet did not start it and will not touch it); see fleet adopt --remove"
    if rec is not None and rec.get("enabled", True):
        return RUNNING, f"{t.name}: already running"
    pending, unknown = [], False
    for a in t.after:
        m = _merged(p, a, merged_cache)
        if not m:
            pending.append(a)
            unknown = unknown or m is None
    if pending:
        note = "; merge state unknown \u2014 gh unavailable" if unknown else ""
        return WAITING, f"{t.name}: waiting (after: {', '.join(pending)}{note})"
    if not is_trusted(p.repo):
        return FAILED, f"{t.name}: repo not trusted \u2014 ask the human to run: fleet-trust {p.repo}"
    try:
        path, _created = gitops.ensure_worktree(p, t)
    except gitops.GitError as e:
        return FAILED, f"{t.name}: worktree error: {e}"
    if t.setup:
        code, tail = _run_setup(t, path)
        if code != 0:
            if tail:
                print(tail, file=sys.stderr)
            return FAILED, f"{t.name}: setup failed (" + (f"exit {code}" if code is not None else tail) + ")"
    supervisor.register(track_record(p, t, cfg))
    supervisor.set_enabled(name, True)
    return OK, f"{t.name}: started"


def launch_track(p, t, cfg=None, merged_cache=None) -> str:
    """Start one track if it should run now; returns the output line. Does not call supervisor.sync()."""
    if cfg is None:
        cfg = config.load_config()
    return _launch(p, t, cfg, merged_cache)[1]


def _ensure_governor(cfg):
    try:
        gov = importlib.import_module("fleetlib.governor")
    except ModuleNotFoundError as e:
        if e.name != "fleetlib.governor":
            raise
        return
    gov.ensure_governor(cfg)


def _parse(args):
    proj, names, i = None, [], 0
    while i < len(args):
        a = args[i]
        if a in ("-h", "--help"):
            print(USAGE)
            raise SystemExit(0)
        if a == "--project":
            if i + 1 >= len(args):
                raise ValueError("--project needs a name")
            proj, i = args[i + 1], i + 2
        elif a.startswith("--project="):
            proj, i = a.split("=", 1)[1], i + 1
        elif a.startswith("-"):
            raise ValueError(f"unknown option {a}")
        else:
            names.append(a)
            i += 1
    return proj, names


def run(args) -> int:
    try:
        proj, names = _parse(args)
    except ValueError as e:
        print(f"fleet launch: {e}\n{USAGE}", file=sys.stderr)
        return 1
    try:
        cfg = config.load_config()
        projects = [project.load_project(proj, cfg)] if proj else project.list_projects(cfg)
    except (config.ConfigError, project.ProjectError) as e:
        print(f"fleet launch: {e}", file=sys.stderr)
        return 1
    if not projects:
        print(f"fleet launch: no projects found in {paths.projects_dir(cfg)}", file=sys.stderr)
        return 1
    if names:
        wanted = {p.name: [] for p in projects}
        for n in names:
            hits = [p for p in projects if n in p.tracks]
            if not hits:
                print(f"fleet launch: no track named '{n}' in " + ", ".join(p.name for p in projects),
                      file=sys.stderr)
                return 1
            if len(hits) > 1:
                print(f"fleet launch: '{n}' is in several projects; use --project or one of: "
                      + ", ".join(f"{p.name}/{n}" for p in hits), file=sys.stderr)
                return 1
            wanted[hits[0].name].append(n)
        projects = [p for p in projects if wanted[p.name]]
    else:
        if len(projects) > 1:
            print("fleet launch: several projects: use --project <name> (" +
                  ", ".join(p.name for p in projects) + ")", file=sys.stderr)
            return 1
        wanted = {projects[0].name: None}
    prefix = len(projects) > 1
    failed, cache = False, {}
    for p in projects:
        sel = wanted[p.name]
        for tn in project.launch_order(p):
            if sel is not None and tn not in sel:
                continue
            status, line = _launch(p, p.tracks[tn], cfg, cache)
            print(f"{p.name}/{line}" if prefix else line)
            failed = failed or status == FAILED
    supervisor.sync()
    _ensure_governor(cfg)
    return 1 if failed else 0
