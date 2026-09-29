"""~/.config/fleet/config.yaml: defaults, validation, model and effort lookup."""
import copy
import os

from . import paths

ROLES = ("controller", "subagents", "reviewer", "governor", "planner", "investigator")
# Roles whose model is not in DEFAULTS (or the written file): supplied here, overridable in config.yaml.
ROLE_FALLBACK = {"investigator": "opus"}
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")

DEFAULTS = {
    "timezone": "UTC",
    "digest": ["10:00", "18:00"],
    "usage": {"warn": 80, "pause": 95},
    "models": {"controller": "sonnet", "subagents": "sonnet", "reviewer": "opus", "governor": "sonnet",
               "planner": "opus"},
    "effort": {"governor": "medium"},
    "compactAt": 50,
    "projects": "~/fleet",
    "allow_unsafe_modes": False,
    "authority": {"ask_before": ["rebase", "launch", "restart", "set_model"], "may_merge": False},
}

# Actions the governor may be told to ask the human about first. Merging is not one of them:
# nothing in agent-fleet merges a PR, and may_merge only records whether the human allowed it.
AUTHORITY_ACTIONS = ("rebase", "launch", "restart", "set_model", "stop", "push", "investigate")
AUTHORITY_KEYS = ("ask_before", "may_merge")

DEFAULT_FILE = """\
# agent-fleet configuration. Every key is optional; these are the defaults.
timezone: UTC            # used for digest times
digest: ["10:00", "18:00"]
usage: { warn: 80, pause: 95 }
# Models are aliases (sonnet, opus, ...), never pinned ids like claude-...:
# an alias follows new releases, a pinned id silently goes stale.
models: { controller: sonnet, subagents: sonnet, reviewer: opus, governor: sonnet, planner: opus }
# Optional reasoning effort per role (low, medium, high, xhigh, max);
# a role left out uses Claude Code's own default.
effort: { governor: medium }
# Standing rules for the governor: what it asks you before doing (rebase, launch, restart,
# set_model, stop, push). may_merge stays false: only you merge PRs.
authority: { ask_before: [rebase, launch, restart, set_model], may_merge: false }
compactAt: 50            # CLAUDE_AUTOCOMPACT_PCT_OVERRIDE for every session
projects: ~/fleet        # one folder per project, each with fleet.yaml
# fleet.yaml `mode` may be auto, acceptEdits, plan or manual. bypassPermissions and dontAsk skip
# every permission prompt, so they are refused unless you turn this on for this machine:
allow_unsafe_modes: false
"""


class ConfigError(Exception):
    pass


def _merge(base, over):
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def check_model(value, key):
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{key}: expected a model alias such as sonnet, got {value!r}")
    if value.startswith("claude-"):
        raise ConfigError(f"{key}: '{value}' is a pinned model id; use an alias such as sonnet")
    return value


def check_effort(value, key):
    if value not in EFFORT_LEVELS:
        raise ConfigError(f"{key}: '{value}' is not an effort level ({', '.join(EFFORT_LEVELS)})")
    return value


def check_authority(value, key="authority"):
    """A validated copy of an authority mapping (ask_before: list of actions, may_merge: bool)."""
    import difflib
    if not isinstance(value, dict):
        raise ConfigError(f"{key}: expected a mapping")
    out = {}
    for k, v in value.items():
        if k not in AUTHORITY_KEYS:
            near = difflib.get_close_matches(str(k), AUTHORITY_KEYS, n=1, cutoff=0.6)
            hint = f" (did you mean '{near[0]}'?)" if near else f" (allowed: {', '.join(AUTHORITY_KEYS)})"
            raise ConfigError(f"{key}.{k}: unknown key{hint}")
        if k == "may_merge":
            if not isinstance(v, bool):
                raise ConfigError(f"{key}.may_merge: expected true or false, got {v!r}")
            out[k] = v
        else:
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                raise ConfigError(f"{key}.ask_before: expected a list of actions ({', '.join(AUTHORITY_ACTIONS)})")
            for x in v:
                if x not in AUTHORITY_ACTIONS:
                    near = difflib.get_close_matches(x, AUTHORITY_ACTIONS, n=1, cutoff=0.6)
                    hint = f" (did you mean '{near[0]}'?)" if near else f" (allowed: {', '.join(AUTHORITY_ACTIONS)})"
                    raise ConfigError(f"{key}.ask_before: unknown action '{x}'{hint}")
            out[k] = list(v)
    return out


def _expand(p):
    if p == "~" or p.startswith("~/"):
        p = paths.home() + p[1:]
    return os.path.abspath(p)


def load_config() -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    try:
        with open(paths.config_path()) as f:
            text = f.read()
    except OSError:
        text = ""
    if text.strip():
        import yaml
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as e:
            raise ConfigError(f"{paths.config_path()}: {e}")
        if not isinstance(data, dict):
            raise ConfigError(f"{paths.config_path()}: expected a mapping")
        _merge(cfg, data)
    for k in ("usage", "models", "effort"):
        if not isinstance(cfg[k], dict):
            raise ConfigError(f"{k}: expected a mapping")
    for role, m in cfg["models"].items():
        check_model(m, f"models.{role}")
    for role, e in cfg["effort"].items():
        check_effort(e, f"effort.{role}")
    if cfg.get("authority") is None:  # `authority:` with nothing after it means "no override"
        cfg["authority"] = {}
    check_authority(cfg["authority"], "authority")
    if not isinstance(cfg.get("allow_unsafe_modes"), bool):
        raise ConfigError(f"allow_unsafe_modes: expected true or false, got {cfg.get('allow_unsafe_modes')!r}")
    cfg["projects"] = _expand(str(cfg["projects"]))
    return cfg


def model_for(cfg, role, project_models=None, track_value=None) -> str:
    """Most specific wins: track value -> project defaults.models -> config models."""
    if role not in ROLES:
        raise ConfigError(f"unknown role '{role}'")
    if track_value:
        return check_model(track_value, f"track {role} model")
    if (project_models or {}).get(role):
        return check_model(project_models[role], f"defaults.models.{role}")
    value = cfg["models"].get(role) or ROLE_FALLBACK.get(role)
    return check_model(value if value is not None else cfg["models"][role], f"models.{role}")


def effort_for(cfg, role, project_effort=None, track_value=None):
    """Same order as model_for; None when set nowhere (Claude Code's own default)."""
    if track_value:
        return check_effort(track_value, f"track {role} effort")
    if (project_effort or {}).get(role):
        return check_effort(project_effort[role], f"defaults.effort.{role}")
    e = (cfg.get("effort") or {}).get(role)
    return check_effort(e, f"effort.{role}") if e else None


def authority_for(cfg, project_authority=None) -> dict:
    """Standing human rules: project defaults.authority over config authority (a fresh dict)."""
    out = {"ask_before": list(DEFAULTS["authority"]["ask_before"]), "may_merge": False}
    out.update(check_authority(cfg.get("authority") or {}, "authority"))
    out.update(check_authority(project_authority or {}, "defaults.authority"))
    out["ask_before"] = list(out["ask_before"])
    return out


def write_default_config() -> bool:
    p = paths.config_path()
    if os.path.exists(p):
        return False
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(DEFAULT_FILE)
    return True
