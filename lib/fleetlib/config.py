"""~/.config/fleet/config.yaml: defaults, validation, model and effort lookup."""
import copy
import os

from . import paths

ROLES = ("controller", "subagents", "reviewer", "governor", "planner")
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
}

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
compactAt: 50            # CLAUDE_AUTOCOMPACT_PCT_OVERRIDE for every session
projects: ~/fleet        # one folder per project, each with fleet.yaml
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
    return check_model(cfg["models"][role], f"models.{role}")


def effort_for(cfg, role, project_effort=None, track_value=None):
    """Same order as model_for; None when set nowhere (Claude Code's own default)."""
    if track_value:
        return check_effort(track_value, f"track {role} effort")
    if (project_effort or {}).get(role):
        return check_effort(project_effort[role], f"defaults.effort.{role}")
    e = (cfg.get("effort") or {}).get(role)
    return check_effort(e, f"effort.{role}") if e else None


def write_default_config() -> bool:
    p = paths.config_path()
    if os.path.exists(p):
        return False
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(DEFAULT_FILE)
    return True
