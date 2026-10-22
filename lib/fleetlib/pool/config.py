"""Pool configuration: ~/fleet/pool/pool.yaml over built-in defaults (a missing or unreadable file means shadow mode)."""
import copy
import os

import yaml

from .. import paths

SENSITIVE_PATHS = [
    "db/migrations/**",
    "apps/server/src/modules/platform/**",
    "**/ledger/**",
    "**/payments/**",
    "scripts/seed/live-*",
    "scripts/release*",
    "deploy/**",
]

DEFAULTS = {
    # Only the exact string "live" acts. Anything else (shadow, a typo, a wrong type, no key) is shadow, which makes
    # `tick` inert and the Stop/SessionStart hooks do nothing. Going live is an explicit `mode: live` in pool.yaml.
    "mode": "shadow",
    "repos": {
        "workflow-builder": {"gh": "dipesh-om/workflow-builder", "path": "~/work/workflow-builder"},
        "agent-fleet": {"gh": "dipesh-om/agent-fleet", "path": "~/work/agent-fleet"},
    },
    "lanes": {
        "ux-ds2": {"repos": ["workflow-builder", "agent-fleet"]},
        "ce-o7": {"repos": ["workflow-builder"]},
    },
    "tmux_session": "main",
    "coordinator": "wb-watch",
    "cap_file": "~/coord/watchdog/cap.json",
    "alerts_dir": "~/coord/inbox",
    "baseline_file": "~/coord/watchdog/health.json",
    "timezone": "UTC",
    "sensitive_paths": SENSITIVE_PATHS,
    "max_reviewers": 3,
    "board_repo": "dipesh-om/agent-fleet-board",
    "board_clone": "~/fleet/pool/board",
}


def _expand(p):
    if isinstance(p, str) and (p == "~" or p.startswith("~/")):
        return paths.home() + p[1:]
    return p


def path() -> str:
    return os.path.join(paths.home(), "fleet", "pool", "pool.yaml")


def is_live(cfg) -> bool:
    """True only for the exact string "live". Every other value, of any type, means shadow."""
    mode = cfg.get("mode") if isinstance(cfg, dict) else None
    return isinstance(mode, str) and mode == "live"


def load() -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    try:
        with open(path()) as f:
            data = yaml.safe_load(f)
    except (OSError, yaml.YAMLError, ValueError):  # a missing, half-edited or undecodable file fails closed
        data = None
    if isinstance(data, dict):
        cfg.update({k: v for k, v in data.items() if v is not None})
    else:
        cfg["mode"], cfg["lanes"] = "shadow", {}  # no usable config: shadow, and no lane is acted on
    for k in ("cap_file", "alerts_dir", "baseline_file", "board_clone"):
        cfg[k] = _expand(cfg[k])
    repos = cfg.get("repos")
    cfg["repos"] = {n: {**r, "path": _expand(r.get("path"))} if isinstance(r, dict) else r
                    for n, r in (repos.items() if isinstance(repos, dict) else [])}
    return cfg
