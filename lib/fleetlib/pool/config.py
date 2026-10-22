"""Pool configuration: ~/fleet/pool/pool.yaml over built-in defaults (a missing file means defaults)."""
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


def load() -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    try:
        with open(path()) as f:
            data = yaml.safe_load(f)
    except (OSError, yaml.YAMLError):
        data = None
    if isinstance(data, dict):
        cfg.update({k: v for k, v in data.items() if v is not None})
    for k in ("cap_file", "alerts_dir", "baseline_file", "board_clone"):
        cfg[k] = _expand(cfg[k])
    repos = cfg.get("repos")
    cfg["repos"] = {n: {**r, "path": _expand(r.get("path"))} if isinstance(r, dict) else r
                    for n, r in (repos.items() if isinstance(repos, dict) else [])}
    return cfg
