"""fleet.yaml: load, validate and resolve a project and its tracks; render briefs."""
import difflib
import os
import re
import sys
from dataclasses import dataclass, field

from . import config, paths

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
TRACK_KEYS = ("branch", "brief", "after", "setup", "stopAfter", "mode", "model", "subagents",
              "reviewer", "effort", "compactAt", "plan")
TOP_KEYS = ("repo", "base", "checks", "mergeOrder", "forbidden", "notes", "defaults", "tracks")
DEFAULTS_KEYS = ("mode", "models", "effort", "compactAt", "plan", "authority")


SAFE_MODES = ("auto", "acceptEdits", "plan", "manual")
UNSAFE_MODES = ("bypassPermissions", "dontAsk")  # skip prompts: need allow_unsafe_modes in config.yaml


def check_mode(value, where, cfg) -> str:
    if not isinstance(value, str) or value not in SAFE_MODES + UNSAFE_MODES:
        raise ProjectError(f"{where}: {value!r} is not a mode (allowed: {', '.join(SAFE_MODES)})")
    if value in UNSAFE_MODES and cfg.get("allow_unsafe_modes") is not True:
        raise ProjectError(f"{where}: '{value}' skips permission prompts, so it is refused; "
                           "set allow_unsafe_modes: true in ~/.config/fleet/config.yaml to allow it on this machine")
    return value


REF_RE = re.compile(r"^(?!-)[A-Za-z0-9._/-]+$")


def check_ref(value, where) -> str:
    """A branch name safe to hand to git and a shell: no leading '-', no spaces, ':' or '..'."""
    v = str(value)
    if not REF_RE.fullmatch(v) or ".." in v:
        raise ProjectError(f"{where}: '{v}' is not a plain branch name "
                           "(letters, digits, . _ - / only; no leading '-', no '..')")
    return v


class ProjectError(Exception):
    pass


def check_project_name(name) -> str:
    """A project name is a folder name under the projects dir: same rule as tracks, minus 'governor'."""
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise ProjectError(f"project name '{name}' must match [a-z0-9][a-z0-9_-]{{0,39}} "
                           "(lowercase letters, digits, - and _)")
    if name == "governor":
        raise ProjectError("project name 'governor' is reserved")
    return name


@dataclass
class Track:
    name: str
    branch: str
    brief: str
    after: list
    setup: str = None
    stop_after: str = None
    mode: str = "auto"
    model: str = "sonnet"
    subagent_model: str = "sonnet"
    reviewer_model: str = "opus"
    effort: str = None
    compact_at: int = 50
    plan: str = None
    port_offset: int = 0


@dataclass
class Project:
    name: str
    dir: str
    repo: str
    base: str
    checks: list
    merge_order: list
    forbidden: list
    notes: list
    tracks: dict = field(default_factory=dict)
    authority: dict = None  # defaults.authority as written (None when absent)
    default_models: dict = None  # defaults.models as written
    default_effort: dict = None  # defaults.effort as written


def _check_keys(mapping, allowed, where):
    for key in mapping:
        if key not in allowed:
            near = difflib.get_close_matches(str(key), allowed, n=1, cutoff=0.6)
            if not near:
                near = [a for a in allowed if a.lower() == str(key).lower()]
            hint = f" (did you mean '{near[0]}'?)" if near else f" (allowed: {', '.join(allowed)})"
            raise ProjectError(f"{where + '.' if where else ''}{key}: unknown key{hint}")


def _wrap(key, fn, *args):
    try:
        return fn(*args)
    except config.ConfigError as e:
        raise ProjectError(f"{key}: {str(e).split(': ', 1)[-1]}")


def _list(data, key, where=None):
    v = data.get(key)
    if v is None:
        return []
    if isinstance(v, str):
        return [v]
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise ProjectError(f"{where or key}: expected a list of strings")
    return list(v)


def _resolve_file(name_or_path, cfg):
    p = os.path.expanduser(name_or_path)
    if os.path.isdir(p):
        return os.path.join(os.path.abspath(p), "fleet.yaml")
    if os.path.isfile(p):
        return os.path.abspath(p)
    if os.sep not in name_or_path and not name_or_path.endswith((".yaml", ".yml")):
        return os.path.join(paths.projects_dir(cfg), name_or_path, "fleet.yaml")
    return os.path.abspath(p)


def load_project(name_or_path: str, cfg=None) -> Project:
    if cfg is None:
        cfg = config.load_config()
    fpath = _resolve_file(name_or_path, cfg)
    try:
        with open(fpath) as f:
            text = f.read()
    except OSError:
        raise ProjectError(f"no such project: {name_or_path} (looked for {fpath})")
    import yaml
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ProjectError(f"{fpath}: {e}")
    if not isinstance(data, dict):
        raise ProjectError(f"{fpath}: expected a mapping")
    _check_keys(data, TOP_KEYS, "")
    pdir = os.path.dirname(fpath)
    name = check_project_name(os.path.basename(pdir))

    for key in ("repo", "base", "tracks"):
        if not data.get(key):
            raise ProjectError(f"{key}: missing")
    repo = str(data["repo"])
    if repo == "~" or repo.startswith("~/"):
        repo = paths.home() + repo[1:]
    repo = os.path.abspath(repo)
    base = check_ref(data["base"], "base")

    defaults = data.get("defaults") or {}
    if not isinstance(defaults, dict):
        raise ProjectError("defaults: expected a mapping")
    _check_keys(defaults, DEFAULTS_KEYS, "defaults")
    dmodels = defaults.get("models") or {}
    deffort = defaults.get("effort") or {}
    if not isinstance(dmodels, dict):
        raise ProjectError("defaults.models: expected a mapping")
    if not isinstance(deffort, dict):
        raise ProjectError("defaults.effort: expected a mapping")
    for role, v in dmodels.items():
        if role not in config.ROLES:
            raise ProjectError(f"defaults.models.{role}: unknown role")
        _wrap(f"defaults.models.{role}", config.check_model, v, f"defaults.models.{role}")
    for role, v in deffort.items():
        _wrap(f"defaults.effort.{role}", config.check_effort, v, f"defaults.effort.{role}")

    authority = None
    if defaults.get("authority") is not None:
        try:
            authority = config.check_authority(defaults["authority"], "defaults.authority")
        except config.ConfigError as e:
            raise ProjectError(str(e))

    raw_tracks = data["tracks"]
    if not isinstance(raw_tracks, dict):
        raise ProjectError("tracks: expected a mapping of track name to settings")
    tracks = {}
    for i, (tname, raw) in enumerate(raw_tracks.items()):
        tname = str(tname)
        if tname == "investigate":
            raise ProjectError(f"tracks.{tname}: the name 'investigate' is reserved for the investigator session")
        if not NAME_RE.fullmatch(tname):
            raise ProjectError(f"tracks.{tname}: name must match [a-z0-9][a-z0-9_-]{{0,39}}")
        if not isinstance(raw, dict):
            raise ProjectError(f"tracks.{tname}: expected a mapping")
        _check_keys(raw, TRACK_KEYS, f"tracks.{tname}")
        for key in ("branch", "brief"):
            if not raw.get(key):
                raise ProjectError(f"tracks.{tname}.{key}: missing")
        k = lambda key: f"tracks.{tname}.{key}"  # noqa: E731
        controller = _wrap(k("model"), config.model_for, cfg, "controller", dmodels, raw.get("model"))
        subagents = _wrap(k("subagents"), config.model_for, cfg, "subagents", dmodels, raw.get("subagents"))
        reviewer = _wrap(k("reviewer"), config.model_for, cfg, "reviewer", dmodels, raw.get("reviewer"))
        effort = _wrap(k("effort"), config.effort_for, cfg, "controller", deffort, raw.get("effort"))
        compact = raw.get("compactAt", defaults.get("compactAt", cfg.get("compactAt", 50)))
        if isinstance(compact, bool) or not isinstance(compact, int):
            raise ProjectError(f"{k('compactAt')}: expected a number")
        brief = os.path.expanduser(str(raw["brief"]))
        if not os.path.isabs(brief):
            brief = os.path.join(pdir, brief)
        stop = raw.get("stopAfter")
        for where, val in ((k("plan"), raw.get("plan")), ("defaults.plan", defaults.get("plan"))):
            if val is not None and not isinstance(val, str):
                raise ProjectError(f"{where}: expected a path (a file or a folder)")
        plan = raw.get("plan") or defaults.get("plan") or None
        if "mode" in raw:
            mode = check_mode(raw["mode"], k("mode"), cfg)
        else:
            mode = check_mode(defaults.get("mode", "auto"), "defaults.mode", cfg)
        tracks[tname] = Track(
            name=tname, branch=check_ref(raw["branch"], k("branch")), brief=os.path.abspath(brief),
            after=_list(raw, "after", k("after")),
            setup=str(raw["setup"]) if raw.get("setup") else None,
            stop_after=str(stop) if stop else None,
            mode=mode,
            model=controller, subagent_model=subagents, reviewer_model=reviewer,
            effort=effort, compact_at=compact,
            plan=plan,
            port_offset=100 * i)

    seen = {}
    for t in tracks.values():
        if t.branch in seen:
            raise ProjectError(f"tracks.{t.name}.branch: '{t.branch}' is already used by track {seen[t.branch]}")
        seen[t.branch] = t.name
        if t.branch in (base, "main"):
            raise ProjectError(f"tracks.{t.name}.branch: '{t.branch}' is the base/main branch; "
                               "a track needs its own branch")
        for a in t.after:
            if a not in tracks:
                raise ProjectError(f"tracks.{t.name}.after: unknown track '{a}'")
    merge_order = _list(data, "mergeOrder")
    for m in merge_order:
        if m not in tracks:
            raise ProjectError(f"mergeOrder: unknown track '{m}'")

    p = Project(name=name, dir=pdir, repo=repo, base=base, checks=_list(data, "checks"),
                merge_order=merge_order, forbidden=_list(data, "forbidden"),
                notes=_list(data, "notes"), tracks=tracks,
                authority=authority, default_models=dict(dmodels), default_effort=dict(deffort))
    launch_order(p)  # raises on a cycle
    return p


def launch_order(p: Project) -> list:
    """Topological by `after`, ties in yaml order."""
    order, state = [], {}

    def visit(n, chain):
        if state.get(n) == 2:
            return
        if state.get(n) == 1:
            cyc = chain[chain.index(n):] + [n]
            raise ProjectError("after cycle: " + " → ".join(cyc))
        state[n] = 1
        for a in p.tracks[n].after:
            visit(a, chain + [n])
        state[n] = 2
        order.append(n)

    for n in p.tracks:
        visit(n, [])
    return order


def worktree_path(p: Project, track) -> str:
    name = track.name if isinstance(track, Track) else track
    return os.path.join(p.repo, ".claude", "worktrees", name)


def list_projects(cfg=None) -> list:
    if cfg is None:
        cfg = config.load_config()
    root = paths.projects_dir(cfg)
    out = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return out
    for n in names:
        if n == "governor" or not os.path.isfile(os.path.join(root, n, "fleet.yaml")):
            continue
        try:
            out.append(load_project(n, cfg))
        except ProjectError as e:
            print(f"fleet: skipping project {n}: {e}", file=sys.stderr)
    return out


def _bullets(items):
    return "\n".join(f"- {x}" for x in items) if items else "- (none)"


def render_brief(p: Project, t: Track, template=None) -> str:
    if template is None:
        with open(os.path.join(paths.share_dir(), "templates", "brief.md")) as f:
            template = f.read()
    values = {
        "track": t.name, "project": p.name, "base": p.base,
        "stop_after": t.stop_after or "(none — build the whole plan)",
        "forbidden": _bullets(p.forbidden), "checks": _bullets(p.checks),
        "reviewer_model": t.reviewer_model,
    }
    for k, v in values.items():
        template = template.replace("{{" + k + "}}", v)
    return template
