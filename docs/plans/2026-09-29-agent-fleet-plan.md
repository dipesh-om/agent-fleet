# agent-fleet Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Turn the imported `claude-tasks` supervisor into `agent-fleet`: machine setup, spec → tracks → running sessions, and a governor that is woken only by detected changes.

**Architecture:** One Python package `lib/fleetlib/` holds all logic; thin executables in `bin/` (`fleet`, `fleet-tick`, `fleet-say`, `fleet-verify`, `fleet-rebase`, `fleet-supervisor`, `fleet-trust`) import it. `fleet-tick` is a non-AI scheduler run by a systemd/launchd timer; it keeps sessions alive, guards usage, runs detectors and sends one batched message to the governor session. Detectors are pure functions over captured text so they test on fixtures.

**Tech Stack:** Python 3 (stdlib + PyYAML), bash, tmux, git. Tests: stdlib `unittest`, run from `.venv/`.

**Spec:** `docs/specs/2026-09-29-agent-fleet-design.md` — read it before any task.

## Global Constraints

- The repository will be public: no company names, domains, email addresses (other than `noreply@anthropic.com` and `@example.com`), IP addresses (except `127.0.0.1`, `0.0.0.0`, `35.235.240.0/20`), hostnames, usernames or key-like strings anywhere, including commit messages. Examples use `myapp`, `api`, `types`, `ui`. `python3 tests/leak_check.py` must stay green.
- Runtime dependencies: Python 3 stdlib + PyYAML, bash, tmux, git, gh, claude. Nothing else.
- Tests never call the real `claude` or `gh`, never touch the real `$HOME`, and use tmux only via `tmux -L fleet-test-<pid>` which they kill afterwards. The default tmux session name for fleet is `fleet` (never `main`).
- Paths (all under `$HOME`): config `~/.config/fleet/config.yaml`; state `~/.local/state/fleet/` (`sessions.json`, `tick.json`, `gh/<project>.json`, `say.json`, `tick.log`); projects `~/fleet/<project>/fleet.yaml` + `briefs/`; governor `~/fleet/governor/state.md` and `~/fleet/governor/log/`.
- Config defaults (verbatim): `timezone: UTC`, `digest: ["10:00", "18:00"]`, `usage: { warn: 80, pause: 95 }`, `models: { controller: sonnet, subagents: sonnet, reviewer: opus, governor: sonnet, planner: opus }`, `effort: { governor: medium }`, `compactAt: 50`, `projects: ~/fleet`.
- Timings (verbatim): tick every 2 min and `OnBootSec=60s`; usage checked every 10 min; stalled idle ≥ 20 min; hung ≥ 30 min; dead subagent ≥ 30 min; asking idle ≥ 2 min; caps ≤ 30 events/hour, ≤ 2 nudges per session per hour.
- Worktree: `<repo>/.claude/worktrees/<track>`. First message: `Read and follow your brief: <abs brief path>`. Session env: `CLAUDE_CODE_SUBAGENT_MODEL`, `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE`; session flags `--model <alias>` and, when configured, `--effort <level>`.
- Models (spec, Models): only aliases (`sonnet`, `opus`, `fable`, …), never pinned ids — a value starting with `claude-` is rejected with `use an alias such as sonnet`. Resolution, most specific first: the track's own key (`model` → controller, `subagents` → subagents, `reviewer` → reviewer) → project `defaults.models` → config `models`. Effort levels: `low, medium, high, xhigh, max`; **no default is ever `max`** — the only default effort is `governor: medium`. Effort may be set in config `effort`, project `defaults.effort` (roles `controller|governor|planner`) and track `effort` (its controller). Track model keys: `model` (controller), `subagents`, `reviewer`.
- Quality signal (spec, Detection → Quality): window 7 days, threshold 3, once per track per 7 days; counts plan-ledger lines `review: fixes` (dated by the commit sha on the line) + `fleet-verify` failures for the track's PR. The governor only suggests; `fleet set-model <track> <controller|reviewer|subagents> <alias>` runs only after the human says yes. Track setup env: `FLEET_TRACK`, `FLEET_PORT_OFFSET` (0, 100, 200… by track order in `fleet.yaml`).
- Never merge, never force-push `base`/`main`, never read credential files (`~/.claude/.credentials.json`, `~/.config/gh/hosts.yml`, …); auth is checked only via `claude auth status` / `gh auth status`.
- One conventional commit per task, message ending with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Run tests: `.venv/bin/python -m unittest discover -s tests -t . -v`. Leak check: `.venv/bin/python tests/leak_check.py`.

## Decisions this plan adds (inside the spec's room)

- Shared code lives in `lib/fleetlib/`; `install.sh` also copies it to `~/.local/lib/agent-fleet/fleetlib`. Each `bin/` script prepends `<script dir>/../lib` and `<script dir>/../lib/agent-fleet` to `sys.path`.
- Session pinning uses `claude --session-id <uuid> "<first message>"` on first start and `claude --resume <uuid>` afterwards (when `~/.claude/projects/<mangled cwd>/<uuid>.jsonl` exists).
- tmux window name = registry name: `<project>/<track>` for tracks, `governor` for the governor. Remote Control name = track name (spec), `governor` for the governor.
- `fleet.yaml` gains two optional keys: per-track `plan:` (path in the worktree whose `- [x]`/`- [ ]` boxes give "tasks n/m"; default: newest `docs/**/plans/*.md` in the worktree) and top-level `notes:` (list of shared notes files `fleet-rebase` may union-merge; default `[]`).
- A track counts as merged when `gh pr list --state merged --head <branch>` returns a PR.
- `fleet pause` and the usage guard stop **track** sessions only; the governor keeps running so it can report. `fleet govern --pause` only stops events to it; `fleet stop governor` stops the session.
- The leak check reads an optional untracked deny-list `.leak-deny` (one case-insensitive term per line; gitignored) for private names; CI runs the generic rules.
- Demo README screens come from real `fleet` command output captured by the end-to-end test; screens of live Claude sessions are captured in rollout step 3 (spec, Rollout).

## Review Focus

1. **Paths with spaces or quotes** (repo, brief, worktree) — commands built for tmux must quote with `sq()`; test in Task 2 registers a cwd containing a space and a `'`.
2. **Governor pane has unsent text or is busy** — events must stay pending, never be typed over; test in Task 12.
3. **gh/claude fail or print garbage** (exit 1, non-JSON, timeout) — the tick must log and carry on with no invented events; tests in Tasks 10 and 12.
4. **Transcript missing or truncated last line** (session just created, write in progress) — detectors return no condition rather than crash; test in Task 9.
5. **Re-running `fleet launch` after a partial failure** (worktree exists, branch exists, session registered but stopped) — reuse everything, never create a second worktree or a new session id; test in Task 6.

---

## Stage 1 — Setup

### Task 1: Test harness, leak check, CI

**Files:**
- Create: `lib/fleetlib/__init__.py`, `lib/fleetlib/paths.py`, `tests/__init__.py`, `tests/helpers.py`, `tests/stubs/claude`, `tests/stubs/gh`, `tests/leak_check.py`, `tests/test_leak_check.py`, `tests/test_harness.py`, `.github/workflows/ci.yml`
- Modify: `.gitignore` (add `.venv/`, `.leak-deny`)

**Interfaces:**
- Produces: `fleetlib.paths`: `home() -> str` (`$HOME`), `config_path()`, `state_dir()` (created on demand), `sessions_path()`, `tick_path()`, `projects_dir(cfg: dict|None=None) -> str`, `governor_dir()` (= `projects_dir()/governor`), `share_dir() -> str` (see Task 3), `claude_project_dir(cwd) -> str` (`~/.claude/projects/` + `re.sub(r"[/_.]", "-", cwd.rstrip("/"))`, from `claude-tasks`).
- Produces: `tests.helpers.FleetEnv` — context manager/mixin: temp `HOME`, `PATH = <stubs>:/usr/bin:/bin`, `FLEET_TMUX_SOCKET=fleet-test-<pid>`, `FLEET_TMUX_SESSION=fleet`, `PYTHONPATH=lib`; `.run(cmd: list[str], input=None) -> CompletedProcess` runs a `bin/` tool in that env; `.stub_log(name) -> list[list[str]]` argv lines recorded by stubs; `.set_stub(name, stdout="", code=0, when=<argv substring>|None)` canned replies; `.tmux(*args)`; teardown kills the test tmux server. `FleetEnv.patch()` applies the same env to `os.environ` for in-process tests.
- Produces: stubs `tests/stubs/claude` and `tests/stubs/gh` (bash): append argv (JSON) to `$HOME/.stub/<name>.log`; print canned output from `$HOME/.stub/<name>.replies`; `claude` with no `-p` behaves as an interactive session: prints `❯ ` and appends each stdin line to `$HOME/.stub/claude.input`, loops until EOF.
- Produces: `tests/leak_check.py`: `scan_text(text: str, deny: list[str]) -> list[str]` (findings as `"rule: match"`), `main(argv) -> int` scanning `git ls-files` contents plus `git log --format=%B origin/main..HEAD` (fallback: all commits) — exit 1 with `path:line: rule: match` per finding.

- [x] **Step 1: Write the failing tests**

`tests/test_leak_check.py`:
```python
def test_flags_email(self): self.assertTrue(scan_text("mail bob@" + "acme-corp" + ".io", []))
def test_allows_noreply(self): self.assertEqual(scan_text("Co-Authored-By: Claude <noreply@anthropic.com>", []), [])
def test_allows_example_email(self): self.assertEqual(scan_text("you@example.com", []), [])
def test_flags_ipv4(self): self.assertTrue(scan_text("ssh 10.1." + "2.3", []))
def test_allows_localhost_and_iap_range(self): self.assertEqual(scan_text("127.0.0.1 0.0.0.0 35.235.240.0/20", []), [])
def test_flags_unknown_domain(self): self.assertTrue(scan_text("see https://intranet." + "acme-corp" + ".io/x", []))
def test_allows_known_domains(self):  # github.com, claude.ai, code.claude.com, anthropic.com, claude.com, example.com, cdn/pypi not needed
    self.assertEqual(scan_text("https://github.com/<owner>/agent-fleet claude.ai/admin-settings", []), [])
def test_flags_key_like(self):
    for s in ["AKIA" + "ABCDEFGHIJKLMNOP", "ghp_" + "a"*36, "sk-ant-" + "x"*30, "-----BEGIN " + "OPENSSH PRIVATE KEY-----"]:
        self.assertTrue(scan_text(s, []), s)
def test_deny_list_case_insensitive(self): self.assertTrue(scan_text("Built at MegaCorp", ["megacorp"]))
def test_repo_is_clean(self):  # runs main() on this repo
    self.assertEqual(leak_check.main([]), 0)
```
Domains rule: a hostname-looking token `[a-z0-9-]+(\.[a-z0-9-]+)*\.(com|io|net|org|in|co|dev|ai|app|cloud|internal)` not in the allow-list, and not a filename (`README.md`, `fleet.yaml`, `x.py` are not matched because their TLD is not listed). Key rule also flags any 40+ char `[A-Za-z0-9+/=_-]` run with ≥ 3 character classes, except git SHAs (hex only).

`tests/test_harness.py`: stub `claude` is first on PATH; `shutil.which("claude", path=env["PATH"])` endswith `tests/stubs/claude`; real `~` is not `HOME`; stub records argv; tmux socket is `fleet-test-*` and is gone after teardown.

- [x] **Step 2: Run to verify they fail** — `.venv/bin/python -m unittest tests.test_leak_check tests.test_harness -v` → ImportError.
- [x] **Step 3: Implement** `paths.py`, `helpers.py`, stubs, `leak_check.py`; create `.venv` (`python3 -m venv .venv && .venv/bin/pip install pyyaml`). CI (`.github/workflows/ci.yml`): on every push and PR, ubuntu-latest, `apt-get install -y tmux` (already present on runners is fine), `pip install pyyaml`, run the unittest command and `python tests/leak_check.py`.
- [x] **Step 4: Run to verify they pass** (also run leak check on the imported files and fix any finding in them).
- [x] **Step 5: Commit** — `test: add harness, stubs, leak check and CI`

### Task 2: Supervisor (port of claude-tasks)

**Files:**
- Create: `lib/fleetlib/tmux.py`, `lib/fleetlib/supervisor.py`, `bin/fleet-supervisor`, `bin/fleet-trust`, `tests/test_supervisor.py`
- Delete: `bin/claude-tasks`, `bin/ct`, `bin/ct-sync`, `bin/dev`, `bin/para`, `bin/paras`, `bin/reopen`, `bin/sessions`, `bin/trust`, `systemd/claude-tasks.service`, `systemd/claude-tasks.timer`

**Interfaces:**
- Consumes: `fleetlib.paths`.
- Produces `fleetlib.tmux`: `tmux(*args) -> CompletedProcess` (prefix `-L $FLEET_TMUX_SOCKET` when set), `session() -> str` (`$FLEET_TMUX_SESSION` or `fleet`), `ensure_server()`, `windows() -> dict[str, bool]` (name → claude alive under pane, `has_claude` from claude-tasks), `capture(name, lines=200) -> str`, `send_literal(name, text)` (`send-keys -l`), `send_keys(name, *keys)`, `kill_window(name)`, `input_box(pane: str) -> str` (last line starting with `❯`, prompt stripped — claude-tasks `pending_input` logic), `is_busy(pane: str) -> bool` (`"esc to interrupt"` in the last 15 lines).
- Produces `fleetlib.supervisor` (registry = `paths.sessions_path()`, JSON `{"sessions": [...]}`, atomic writes):
  - record: `{"name", "cwd", "enabled": bool, "rc": str|None, "session_id": uuid4 str, "model": str|None, "mode": str|None, "env": {str: str}, "prompt": str|None, "kind": "track"|"governor", "project": str|None, "track": str|None}`
  - `register(rec: dict) -> dict` (keeps existing `session_id` if the name exists; generates one otherwise), `unregister(name)`, `get(name) -> dict|None`, `all_sessions() -> list[dict]`, `set_enabled(name, on: bool)`
  - `launch_cmd(rec) -> str`: `cd <cwd> && env K=V… claude [--model m] [--permission-mode mode] [--remote-control <rc>] (--resume <sid> | --session-id <sid> [<prompt>])`, every value through `sq()`.
  - `sync() -> list[str]`: claude-tasks `reconcile` over enabled records → `"<name>: created"` / `"<name>: restarted"`; skips missing cwd with `"<name>: SKIP (missing dir)"`.
  - `stop(name)`: `C-c`, 1 s, kill window.
  - `state(name) -> "running"|"exited"|"down"|"disabled"`.
- `bin/fleet-supervisor ls|sync|stop <name>|start <name>` (debug entry point); `bin/fleet-trust <dir>` (renamed `trust`).

- [x] **Step 1: Failing tests** (`FleetEnv`, real tmux on the test socket, stub claude):
  - `test_register_keeps_session_id` — register twice, same `session_id`.
  - `test_launch_cmd_new_then_resume` — no transcript → contains `--session-id <sid>` and `'Read and follow your brief: /x/b.md'`; after creating `claude_project_dir(cwd)/<sid>.jsonl` → contains `--resume <sid>` and no prompt.
  - `test_launch_cmd_quotes_odd_paths` — cwd `/tmp/it's here` round-trips through `bash -c` (`shlex.split` of the command recovers the path).
  - `test_launch_cmd_env_and_flags` — env `CLAUDE_CODE_SUBAGENT_MODEL=sonnet` present, `--remote-control api`, `--permission-mode auto`, `--model sonnet` only when set.
  - `test_sync_creates_and_restarts` — sync → `["myapp/api: created"]`; stub claude log shows the argv; kill the claude process in the pane → next sync → `restarted`; third sync → `[]`.
  - `test_disabled_not_started`, `test_stop_kills_window`.
- [x] **Step 2: Verify fail.** 
- [x] **Step 3: Implement** by moving code from `bin/claude-tasks` (keep its explanatory comments; drop `new`, `revive`, `reconnect`, `--worktree` launching — fleet creates worktrees itself).
- [x] **Step 4: Verify pass**, plus leak check.
- [x] **Step 5: Commit** — `refactor: turn claude-tasks into the fleet supervisor`

### Task 3: `fleet` CLI, config, `fleet setup [--check]`, timer units, install.sh

**Files:**
- Modify (model amendment): `lib/fleetlib/supervisor.py` (record gains `"effort": str|None`; `launch_cmd` adds `--effort <level>` after `--model` when set, quoted with `sq()`), `tests/test_supervisor.py` (`test_launch_cmd_effort_only_when_set`)
- Create: `lib/fleetlib/config.py`, `lib/fleetlib/cli.py`, `lib/fleetlib/commands/__init__.py`, `lib/fleetlib/commands/setup.py`, `bin/fleet`, `bin/fleet-tick` (minimal), `systemd/fleet-tick.service`, `systemd/fleet-tick.timer`, `launchd/dev.agent-fleet.tick.plist`, `tests/test_config.py`, `tests/test_setup.py`, `tests/test_install.py`
- Modify: `install.sh` (rewrite)

**Interfaces:**
- Produces `fleetlib.config`: `DEFAULTS` (Global Constraints values), `load_config() -> dict` (deep-merge file over defaults; `projects` expanded; raises `ConfigError` for a `claude-…` model id or an unknown effort level), `model_for(cfg, role, project_models: dict|None=None, track_value: str|None=None) -> str` (roles `controller|subagents|reviewer|governor|planner`; `track_value` is the track-level override for that role — the caller passes the track's `model` for `controller`, its `reviewer` for `reviewer`, nothing otherwise), `effort_for(cfg, role, project_effort: dict|None=None, track_value: str|None=None) -> str|None` (same order; `None` when nowhere set), `write_default_config() -> bool` (writes only if missing, returns whether written).
- Produces `fleetlib.cli.main(argv) -> int`: fixed table `COMMANDS = {"setup", "plan", "launch", "status", "govern", "stop", "start", "pause", "resume", "push", "set-model"}`; dispatches to `fleetlib.commands.<name with - → _>.run(args: list[str]) -> int` via `importlib`; a missing module prints `fleet <name>: not available yet` and returns 2. Later tasks only add modules; they never edit `cli.py`.
- Produces `bin/fleet-tick [--dry-run]` (this task: supervisor `sync()` only, log lines to `state_dir()/tick.log`; Task 12 replaces the body).
- `setup.run`: steps in spec order. Each step is a `Check(name, ok: bool, detail: str, fix: callable|None, needs_consent: bool)`. `--check` prints the checklist (`✓`/`!` lines as in the spec) and exits 0 if all ok else 1, changing nothing. Without `--check`: for each failing step, explain, ask `[y/N]` when `needs_consent` (sudo, download), run the fix. `--yes` answers yes (for tests). Platform from `sys.platform`, overridable with `FLEET_PLATFORM=linux|mac`.
  - packages: `apt-get install -y git tmux gh python3 python3-yaml` via `sudo` (Linux), `brew install git tmux gh python` + `pip3 install --user pyyaml` (Mac).
  - Claude Code missing: show and (on yes) run `curl -fsSL https://claude.ai/install.sh | bash`.
  - `claude auth status` / `gh auth status` exit codes only; logged out → print `run: claude  then /login` / `run: gh auth login`. No fix.
  - Timer (Linux): write units to `~/.config/systemd/user/`, `systemctl --user daemon-reload`, `systemctl --user enable --now fleet-tick.timer`, `sudo loginctl enable-linger $USER` (consent). Check: `systemctl --user is-active fleet-tick.timer` and `loginctl show-user $USER -p Linger`. Mac: plist into `~/Library/LaunchAgents/`, `launchctl load -w`; print that it stops while the laptop sleeps.
  - Config: `write_default_config()`.
  - Always print `! Remote Control: enable it for your org at claude.ai/admin-settings/claude-code`.
- Timer: `OnBootSec=60s`, `OnCalendar=*:0/2`, `AccuracySec=15s`, service `Type=oneshot`, `ExecStart=%h/.local/bin/fleet-tick` (keep the claude-tasks comments). Plist: `StartInterval` 120, `RunAtLoad` true.
- `install.sh`: copy `bin/*` → `$PREFIX/bin` (default `~/.local`), `lib/fleetlib` → `$PREFIX/lib/agent-fleet/fleetlib`, `systemd/`, `launchd/`, `templates/` → `$PREFIX/share/agent-fleet/` (where `fleet setup` and `fleet plan` find them; `paths.share_dir()` = that folder, or the repo root when run from a checkout), `skills/*` → `$SKILLS_DIR` (default `~/.claude/skills`). Starts nothing. Prints `next: fleet setup`.

- [x] **Step 1: Failing tests**
  - `test_config_defaults` / `test_config_merge` (file sets `usage: {warn: 70}` → pause still 95); `test_models_defaults` (`controller/subagents/governor` → `sonnet`, `reviewer/planner` → `opus`, `effort_for(cfg,"governor") == "medium"`, `effort_for(cfg,"controller") is None`); `test_model_resolution_order` (track `opus` beats project `defaults.models.controller: haiku` beats config; the same order for `reviewer`); `test_pinned_id_rejected` (`claude-sonnet-5-5` → `ConfigError` naming the key; `sonnet` and `opus[1m]` accepted); `test_bad_effort_rejected`; `test_no_default_effort_is_max` (`DEFAULTS["effort"] == {"governor": "medium"}` and `max` appears in no default); `test_effort_resolution_order`; `test_cli_lists_set_model` (`fleet --help` lists `set-model`; without its module → exit 2).
  - `test_check_all_ok` — stubs: `claude --version` → `2.1.0 (Claude Code)`, `claude auth status` 0, `gh auth status` 0, stub `systemctl`/`loginctl` report active/`Linger=yes`; output contains `✓ claude 2.1.0, logged in`, `✓ gh logged in`, `✓ fleet-tick.timer active, lingering on`, the Remote Control line; exit 0; no files written.
  - `test_check_logged_out` — `claude auth status` exit 1 → `! claude: logged out — run: claude  then /login`; exit 1.
  - `test_setup_asks_before_sudo` — input `n\n` → no `sudo` in stub logs; input with `--yes` → `sudo loginctl enable-linger` logged, units present in temp `~/.config/systemd/user/`, config written; second run changes nothing (idempotent).
  - `test_setup_mac_writes_plist` (`FLEET_PLATFORM=mac`, stub `launchctl`).
  - `test_cli_unknown_and_unavailable` — `fleet frobnicate` → usage, exit 1.
  - `test_install_into_prefix` — `PREFIX=<tmp> SKILLS_DIR=<tmp>/skills ./install.sh` → `<tmp>/bin/fleet` runs `fleet --help` from outside the repo; nothing under the temp HOME's `.config`.
  Add `sudo`, `systemctl`, `loginctl`, `launchctl`, `apt-get`, `brew` recording stubs to `tests/stubs/`.
- [x] **Step 2: Verify fail.** **Step 3: Implement.** **Step 4: Verify pass** + leak check.
- [x] **Step 5: Commit** — `feat: fleet setup, config, tick timer and installer`

**Stage 1 gate:** full suite + leak check green, push, stage report.

---

## Stage 2 — Plan and launch

### Task 4: `fleet.yaml` model and templates

**Files:**
- Create: `lib/fleetlib/project.py`, `templates/fleet.yaml`, `templates/brief.md`, `bin/fleet-brief`, `tests/test_project.py`, `tests/fixtures/projects/myapp/fleet.yaml`

**Interfaces:**
- Produces `fleetlib.project`:
  - `@dataclass Track: name, branch, brief (abs), after: list[str], setup: str|None, stop_after: str|None, mode: str, model: str (controller alias), subagent_model: str, reviewer_model: str, effort: str|None (controller), compact_at: int, plan: str|None, port_offset: int`
  - `@dataclass Project: name, dir, repo (abs, `~` expanded), base, checks: list[str], merge_order: list[str], forbidden: list[str], notes: list[str], tracks: dict[str, Track]` (yaml order)
  - `class ProjectError(Exception)`
  - `load_project(name_or_path: str, cfg=None) -> Project` (a name resolves to `projects_dir()/<name>/fleet.yaml`; project name = folder name; brief paths relative to the project folder)
  - `list_projects(cfg=None) -> list[Project]` (skips `governor/`, logs broken ones to stderr)
  - `launch_order(p) -> list[str]` — topological by `after`, ties in yaml order.
  - `worktree_path(p, track) -> str`
- Validation (each a `ProjectError` naming the key): missing `repo`/`base`/`tracks`; track without `branch` or `brief`; `after` naming an unknown track; cycle (`"after cycle: api → ui → api"`); `mergeOrder` naming an unknown track; names not matching `[a-z0-9][a-z0-9_-]{0,39}`; two tracks on one branch. Defaults merge `defaults:` then config (`mode: auto`, `compactAt`); models come from `config.model_for(cfg, role, defaults.models, <track.model for controller | track.reviewer for reviewer>)` for roles `controller|subagents|reviewer` (track keys `model`, `subagents`, `reviewer`) and `effort` from `effort_for(cfg, "controller", defaults.effort, track.effort)`; a pinned id in `defaults.models`, a track `model` or a track `reviewer` is a `ProjectError` naming the key.
  - `render_brief(p: Project, t: Track, template: str|None=None) -> str` — fills the mechanical placeholders `{{track}}`, `{{project}}`, `{{base}}`, `{{stop_after}}`, `{{forbidden}}`, `{{checks}}`, `{{reviewer_model}}`; leaves the prose placeholders (`{{builds}}`, `{{owns}}`, `{{read_first}}`) for the planner skill. Template default: `paths.share_dir()/templates/brief.md`.
  - `bin/fleet-brief <project> <track>` prints `render_brief(...)` (used by the fleet-planner skill; no `fleet` subcommand needed).
- `templates/brief.md`: sections exactly per spec "Brief template" with the placeholders above. Its "How to work" section says: dispatch implementer subagents with no model override, dispatch reviewer subagents with `model: <!-- fleet:reviewer -->{{reviewer_model}}<!-- /fleet:reviewer -->` (the HTML-comment markers let `fleet set-model … reviewer` rewrite the alias in an already-written brief). `templates/fleet.yaml`: the spec example, commented.

- [x] **Step 1: Failing tests** — spec example parses (`tracks["ui"].after == ["api"]`, port offsets `0, 100, 200`, `stop_after == "Task 6"`, defaults applied; a track `effort: high` and `defaults.effort.controller: low` resolve to `high`/`low` respectively, unset → `None`, `effort: turbo` → `ProjectError`; a track `subagents: opus` sets `subagent_model`; `ui` has `model == "opus"`, `api.model == "sonnet"`, `api.subagent_model == "sonnet"`, `api.reviewer_model == "opus"`; a track with `reviewer: sonnet` gets it, a project `defaults.models.reviewer: sonnet` reaches all tracks without their own; a project `defaults.models.controller: haiku` reaches `types` but not `ui`; `model: claude-opus-5-5` on a track → `ProjectError`); `launch_order` → `["api", "types", "ui"]`; each validation error above; `templates/fleet.yaml` parses once `repo` points at a temp dir; **`render_brief` output names the reviewer model** (contains `model: opus` by default, `model: sonnet` for the overridden track), says implementers take no model override, and leaves no `{{track}}`/`{{reviewer_model}}` unfilled while `{{builds}}` remains; `fleet-brief myapp api` prints the same text; `templates/brief.md` contains every spec bullet heading (`Files you own`, `Scope and stop point`, `How to work`, `Rules`, `When you finish`, `When unsure`).
- [x] **Step 2–4:** fail → implement → pass + leak check.
- [x] **Step 5: Commit** — `feat: fleet.yaml model and templates`

### Task 5: Worktrees and `fleet launch`

**Files:**
- Create: `lib/fleetlib/gitops.py`, `lib/fleetlib/github.py`, `lib/fleetlib/commands/launch.py`, `tests/test_launch.py`, `tests/gitrepo.py` (helper: bare origin + clone with `base` branch, and `make_pr_ref(n, branch)` writing `refs/pull/<n>/head` into the bare repo)

**Interfaces:**
- Consumes: `project.*`, `supervisor.register/sync/get`, `config.load_config`.
- Produces `fleetlib.gitops`: `git(repo, *args, check=False) -> CompletedProcess`; `ensure_worktree(p: Project, t: Track) -> (path, created: bool)` — `git fetch origin`; if the path exists and is a worktree, reuse; else if branch exists locally or on origin, `worktree add <path> <branch>`; else `worktree add -b <branch> <path> origin/<base>`.
- Produces `fleetlib.github`: `gh_json(repo, *args) -> list|dict|None` (runs `gh … --json …` in `repo`, `None` on non-zero exit, bad JSON or 30 s timeout); `is_merged(p, track) -> bool` (`gh pr list --state merged --head <branch> --json number`).
- Produces `launch.track_record(p: Project, t: Track, cfg: dict) -> dict` — the supervisor record for a track (name, cwd, rc, mode, model, effort, env, prompt, kind, project, track), so `launch` and `set-model` build identical records.
- Produces `commands.launch.run(args)`: `fleet launch [--project P] [track…]` (project optional when exactly one exists; with several projects, no `--project` and no track names → exit 1 `several projects: use --project <name>`; a track name that is unique across projects is accepted without `--project`). Order per track: skip-if-running → `after` check → repo trust check → worktree → `setup` (trust before anything from the repo runs). `setup` runs on every launch of a track that is not running, so it must be idempotent (say so in `templates/fleet.yaml`). `github.is_merged` returns `None` when gh fails; a `None` counts as not merged and the line says `ui: waiting (after: api; merge state unknown — gh unavailable)`. Per track in `launch_order`: skip if registered and enabled (`"api: already running"`); `waiting` if any `after` not merged (`"ui: waiting (after: api)"`); else ensure worktree, run `setup` with `bash -lc` in the worktree with `FLEET_TRACK`, `FLEET_PORT_OFFSET` (failure → report and skip the track, exit code 1 at the end), check `fleet-trust`-style trust of the repo in `~/.claude.json` (missing → hint `fleet-trust <repo>` and skip), `supervisor.register({name: "<project>/<track>", cwd: worktree, rc: track, mode, model: t.model, effort: t.effort, env: {CLAUDE_CODE_SUBAGENT_MODEL: t.subagent_model, CLAUDE_AUTOCOMPACT_PCT_OVERRIDE: t.compact_at}, prompt: "Read and follow your brief: <brief>", kind: "track", project, track})`, `set_enabled(True)`; then one `supervisor.sync()`; then `ensure_governor()` if `fleetlib.governor` is importable (Task 12 adds it). Output one line per track.
- `launch_track(p, t) -> str` (returns the output line) is public; the governor path (`fleet launch` from the governor) and Task 12 reuse it.

- [x] **Step 1: Failing tests** (temp git origin via `tests/gitrepo.py`, stub gh replies):
  - `test_launch_creates_worktrees_and_sessions` — spec example with `ui after api`, gh says nothing merged → worktrees for api and types on new branches off `origin/base`; registry has 2 sessions with env/rc/prompt; `ui: waiting (after: api)`; tmux has windows `myapp/api`, `myapp/types`.
  - `test_models_reach_the_command_line` — the stub claude's argv for `api` has `--model sonnet` and env `CLAUDE_CODE_SUBAGENT_MODEL=sonnet`; for a track with `model: opus` it has `--model opus`; no argv anywhere contains `claude-`.
  - `test_setup_gets_env` — `setup: echo $FLEET_TRACK $FLEET_PORT_OFFSET > .env-probe` → `types 100`.
  - `test_relaunch_is_idempotent` — second `fleet launch` → `already running` ×2, same session ids, `git worktree list` count unchanged.
  - `test_relaunch_after_stop_reuses_everything` (Review Focus 5) — stop api, delete its window, `fleet launch api` → same session_id, same worktree, enabled again.
  - `test_launch_waiting_track_after_merge` — gh stub: api merged → `fleet launch ui` creates it.
  - `test_existing_remote_branch_is_reused`, `test_setup_failure_skips_track`.
- [x] **Step 2–4:** fail → implement → pass + leak check.
- [x] **Step 5: Commit** — `feat: fleet launch with worktrees, per-track setup and pinned sessions`

### Task 6: `fleet status`, `fleet stop/start`

**Files:**
- Create: `lib/fleetlib/transcript.py`, `lib/fleetlib/status.py`, `lib/fleetlib/commands/status.py`, `lib/fleetlib/commands/stop.py`, `lib/fleetlib/commands/start.py`, `lib/fleetlib/yamledit.py`, `lib/fleetlib/commands/set_model.py`, `tests/test_transcript.py`, `tests/test_status.py`, `tests/test_set_model.py`, `tests/fixtures/transcripts/*.jsonl`

**Interfaces:**
- Produces `fleetlib.transcript` (records as observed in Claude Code 2.1: one JSON object per line; `type` `assistant` with `message.content` list of `{type: text|tool_use}` and `message.stop_reason`; subagents under `<project dir>/<sid>/subagents/agent-*.jsonl`):
  - `path_for(cwd, sid) -> str`
  - `@dataclass Info: exists: bool, mtime: float|None, last_text: str|None (last assistant text block), last_is_final: bool (last record is assistant with stop_reason end_turn), subagents: list[Sub]` / `Sub: path, mtime, finished: bool`
  - `read(cwd, sid) -> Info` — tolerates a missing file, blank lines and a truncated last line (Review Focus 4). Reads only the last 256 KB.
- Produces `fleetlib.status`: `track_rows(p, now=None) -> list[dict]` with keys `track, state, tasks ("4/9"|"-"), pr ("#12"|"-"), last ("2m ago"|"after: api")`; `state` from supervisor (`stopped`, `exited`, `down`), `waiting`, else `running` — Task 12 upgrades `running` to detector states via `status.STATE_HOOK` (a module-level callable `(p, track, rec, info, pane) -> str|None`, default `None`). `tasks` counts `- [x]` vs all `- [x]`/`- [x]` in the track's plan file. `pr` from one `gh pr list --state all --json number,headRefName,state,isDraft` per project. `format_table(rows) -> str` matches the spec example columns (`track  state  tasks  PR  last`).
- `fleet status [--project P] [track]` — all projects when none given; with a track, adds its trimmed last message (≤ 200 chars) and PR.
- Produces `fleetlib.yamledit.set_track_key(text: str, track: str, key: str, value: str) -> str` — line-based edit that keeps comments: supports a one-line flow track (`ui: { branch: x, brief: y }` → adds or replaces `key: value` inside the braces) and a block track (adds or replaces an indented `key: value` line under the track); the result is re-parsed with `yaml.safe_load` and must show `tracks[track][key] == value` and every other key unchanged, otherwise `ValueError` (nothing is written).
- `fleet set-model <track> <controller|reviewer|subagents> <alias> [--project P]` (`commands/set_model.py`): role → key `model|reviewer|subagents`; alias must match `^[a-z][a-z0-9]*(\[[0-9a-z]+\])?$` and not start with `claude-` (else exit 1, `use an alias such as sonnet`, file untouched); unknown track/role → exit 1; writes `fleet.yaml` atomically via `set_track_key`; reloads the project, rebuilds the record with `launch.track_record`, and — for roles `controller` and `subagents`, if the track is registered — updates the record, `supervisor.stop` and `sync()` so it resumes the same conversation (`--resume <sid>`) with the new `--model`; prints `ui: controller sonnet → opus (restarted)`. Role `reviewer` changes no session setting: it rewrites the text between the `fleet:reviewer` markers in the track's brief (missing markers → warn `brief not updated: no reviewer marker`, file edit still done), does NOT restart, and prints `ui: reviewer opus → sonnet (brief updated; tell the track: fleet-say myapp/ui "reviewer model is now sonnet, re-read your brief")`.
- `fleet stop <track>` / `fleet start <track>` (track may be `project/track`; plain `track` if unique; `governor` allowed) → `supervisor.set_enabled` + `stop` / `sync`.

- [x] **Step 1: Failing tests** — transcript fixtures: `done.jsonl` (final text "Opened draft PR #13."), `asking.jsonl` (ends with a question), `tool_pending.jsonl`, `truncated.jsonl` (last line cut mid-JSON) → `read` returns the last complete text, no exception; `missing` → `exists False`. `set-model`: flow-style and block-style fixtures both edited with comments preserved, other keys unchanged; `claude-opus-5-5`, `Opus`, `o pus` rejected with the file byte-identical; unknown track/role rejected; a registered track ends with the new `--model` and the same session id in its restarted command line; an unregistered track only edits the file. Status: rows for the spec example with a plan file `4/9` boxes, gh stub PR `#12` for `v3-api`, ui row `waiting` / `after: api`; `format_table` output equals the spec's first three columns layout; `fleet stop api` disables and kills the window, `fleet start api` brings it back with `--resume`.
- [x] **Step 2–4:** fail → implement → pass + leak check.
- [x] **Step 5: Commit** — `feat: fleet status, stop and start`

### Task 7: `fleet plan` and the fleet-planner skill

**Files:**
- Create: `lib/fleetlib/commands/plan.py`, `skills/fleet-planner/SKILL.md`, `tests/test_plan.py`

**Interfaces:**
- `fleet plan <spec.md> [--project P]`: spec must exist; repo = `git rev-parse --show-toplevel` from the spec's folder (error if not a repo); project = `--project` or repo folder name; creates `projects_dir()/<project>/briefs/`; refuses (exit 1, "already planned — edit it or pass --force") if `fleet.yaml` exists without `--force`; then `os.execvp("claude", ["claude", "--model", model_for(cfg, "planner"), *(["--effort", e] if e := effort_for(cfg, "planner") else []), "<prompt>"])` in the repo with the prompt `Use the fleet-planner skill. Spec: <abs spec>. Repo: <repo>. Write <projects>/<project>/fleet.yaml and briefs/ from <share>/templates. Ask me before writing.` (share dir = installed `share/agent-fleet` or the repo root).
- `SKILL.md` frontmatter `name: fleet-planner`, description triggering on planning a spec into fleet tracks. Body: the four steps from the spec; it writes each brief by running `fleet-brief <project> <track>` and filling the remaining `{{…}}` prose placeholders (so the reviewer model and other mechanical values are never typed by hand); how to find parallel tracks (disjoint files, interfaces first, `after` only for real dependencies); `checks` copied from the plan's checkpoint list; filling every brief section; the `forbidden` list; ask before writing; stop — never launch.

- [x] **Step 1: Failing tests** — stub claude argv starts `--model opus` by default and `--model sonnet` when config sets `models.planner: sonnet`; stub claude receives one argv with the skill name, the absolute spec path and the project folder; cwd is the repo; `briefs/` exists; second run without `--force` exits 1 and does not call claude; spec outside a git repo → exit 1. Skill file has valid frontmatter (`yaml.safe_load` of the block has `name` and `description`) and mentions `after`, `mergeOrder`, `checks`, `forbidden`, and "Nothing launches until `fleet launch`".
- [x] **Step 2–4:** fail → implement → pass + leak check.
- [x] **Step 5: Commit** — `feat: fleet plan and the fleet-planner skill`

**Stage 2 gate:** full suite + leak check, push, stage report.

---

## Stage 3 — Govern

Tasks 8, 9, 10, 12, 14 touch disjoint files and may run in parallel (separate worktrees, merged back in task order). Task 13 needs 9 (`quality.record_verify`). Task 11 needs 8–10; Task 15 comes last.

### Task 8: Detectors

**Files:**
- Create: `lib/fleetlib/detect.py`, `tests/test_detect.py`, `tests/fixtures/panes/{stalled,asking,busy,limit,idle_done}.txt`, `tests/fixtures/usage.txt`

**Interfaces:**
- Consumes: `transcript.Info`, `tmux.is_busy`, `tmux.input_box`.
- Produces `fleetlib.detect`:
  - `@dataclass Condition: key: str ("<name>:<kind>"), kind: str, text: str` — `kind` ∈ `stalled, hung, dead-subagent, asking, finished, limit`.
  - `session_conditions(name: str, pane: str, info: Info, now: float) -> list[Condition]`, rules verbatim from the spec table: idle = not `is_busy(pane)`; idle time = `now - info.mtime`; **stalled** idle ≥ 1200 s and `last_text` matches `WAITING_RE` (`waiting (on|for) .*(agent|subagent|task)`, `(agent|subagent) .*(still )?running`, case-insensitive) and no subagent with `finished False` and mtime within 1800 s; **hung** busy and `now - newest(mtime of transcript, subagents)` ≥ 1800 s; **dead-subagent** a subagent `finished False` silent ≥ 1800 s; **asking** idle ≥ 120 s, `last_is_final`, `last_text.rstrip()` ends with `?`; **finished** idle, `last_is_final`, `last_text` matches `DONE_RE` (`\b(done|finished|complete[d]?|stopped (after|at))\b|draft PR|PR #\d+`). `text` is the event line body, e.g. `stalled 45m ("waiting on Task 5 agent"; agent log silent since 21:55)`, `asking: "<last question ≤ 160 chars>"`. `limit` when `LIMIT_RE = r"You've hit your .{0,40}limit"` in the pane.
  - `parse_usage(text: str) -> int|None` — max of `(\d+)% used` across the `Current session` / `Current week` lines; `None` when none.
- Pane fixtures are made-up (no real paths); `usage.txt` mirrors the observed format: `Current session: 54% used · resets …` and `Current week (all models): 25% used · resets …`.

- [x] **Step 1: Failing tests** — each fixture → exactly its condition (stalled pane + transcript idle 45 min waiting text + no live subagent → `stalled`; same with a live subagent → nothing); busy pane + transcript silent 31 min → `hung`, 29 min → nothing; asking 3 min → `asking`, 1 min → nothing; `idle_done` → `finished`; limit pane → `limit`; missing transcript → `[]` (Review Focus 4); `parse_usage(usage.txt) == 54`, garbage → `None`.
- [x] **Step 2–4:** fail → implement → pass + leak check.
- [x] **Step 5: Commit** — `feat: session, limit and usage detectors`

### Task 9: Tick state, events, caps, GitHub diff, clock

**Files:**
- Create: `lib/fleetlib/events.py`, `lib/fleetlib/ghwatch.py`, `lib/fleetlib/clock.py`, `lib/fleetlib/quality.py`, `tests/test_events.py`, `tests/test_ghwatch.py`, `tests/test_clock.py`, `tests/test_quality.py`, `tests/fixtures/ledger.md`

**Interfaces:**
- Produces `fleetlib.events` (state `tick.json`: `{"active": {key: first_seen}, "pending": [lines], "sent": [timestamps], "last_usage_check": ts, "digest_fired": ["YYYY-MM-DD HH:MM"], "quality_sent": {...}}` (the pause flag is the marker file `events.paused`, not part of tick.json):
  - `load_state() -> dict`, `save_state(st)` (atomic)
  - `fresh(st, conditions: list[Condition], scope: set[str]) -> list[str]` — returns lines for keys not in `active`; drops `active` keys under `scope` (the names checked this tick) that are no longer present (so a cleared condition can fire again). Keys of sessions not checked this tick are kept.
  - `enqueue(st, lines)`; `take_batch(st, now) -> list[str]` — pops pending lines respecting ≤ 30 per rolling hour (`sent` timestamps); lines over the cap stay pending.
  - `format_batch(lines, now, tz) -> str` → `[event HH:MM] N changes` + `- ` lines (spec example; `1 change` singular).
- Produces `fleetlib.ghwatch`: `snapshot(p) -> dict|None` (`gh pr list --state all --limit 100 --json number,headRefName,isDraft,mergeable,headRefOid,state` → `{str(number): {...}}`, `None` on failure); `diff(project, old: dict|None, new: dict) -> list[str]` lines `myapp/types: PR #13 opened (draft)`, `draft→ready`, `new commits`, `now conflicting` / `mergeable again`, `merged`; `old is None` → no lines (first sight records only). Track name from `headRefName` → track map, else the branch. Snapshots stored in `state_dir()/gh/<project>.json`.
- Produces `fleetlib.quality` (state key `quality_sent: {"<project>/<track>": ts}` in `tick.json`; verify log `state_dir()/verify.jsonl`, one JSON object per line `{ts, project, pr, track, ok}`):
  - `record_verify(project: str, pr: int, track: str|None, ok: bool, ts: float|None=None)` (append; `track=None` is resolved from the `gh/<project>.json` snapshot by PR number, else left `null`)
  - `ledger_fixes(p: Project, t: Track, now: float, days: int=7) -> int` — lines in the track's plan file matching `^\s*(?:- )?Task \d+ - ([0-9a-f]{7,40}(?:,\s*[0-9a-f]{7,40})*) - review: fixes` (ledger lines may name several shas), dated by the LAST sha on the line that resolves (`git -C <worktree> log -1 --format=%ct <sha>`), counted when within the window (no sha resolves → not counted)
  - `verify_failures(project: str, track: str, now: float, days: int=7) -> int`
  - `suggestions(cfg, p: Project, st: dict, now: float) -> list[str]` — for each track with `ledger_fixes + verify_failures ≥ 3` and no entry in `st["quality_sent"]` newer than 7 days: sets that entry and returns `myapp/ui: quality: 3 reviews needed fixes and 1 PR check failed this week; suggest tracks.ui.model: opus (controller) or tracks.ui.reviewer: opus`. The suggested alias is `opus` unless the track's controller (resp. reviewer) is already `opus`, in which case that half is omitted; both already `opus` → `…; already on opus for both, look at the brief instead`. Counts read `1 review needed fixes` / `2 PR checks failed` with correct plurals.
- Produces `fleetlib.clock`: `due_digests(cfg, now: datetime(aware UTC), fired: list[str]) -> list[str]` — times in `cfg.timezone` (zoneinfo) whose time passed today less than 60 min ago and not in `fired`.

- [x] **Step 1: Failing tests** — `fresh` fires once, silent next tick, fires again after clearing; 35 lines → 30 taken, 5 remain; after 1 hour the rest go; `format_batch` matches the spec's example text exactly for the three example lines at 23:42; gh diff cases for each transition; `diff(None, …) == []`; `snapshot` with gh exit 1 or non-JSON → `None` (Review Focus 3); quality: fixture ledger `tests/fixtures/ledger.md` (lines dated by real commits in a temp repo, some older than 7 days, one `review: passed`, one unknown sha) → `ledger_fixes` counts only in-window `fixes`; `verify_failures` counts only failures of that track in the window; 2 + 0 → no suggestion, 2 + 1 → one suggestion with the exact text above; a second call → none (once per 7 days), 8 days later → again; a suggestion never edits `fleet.yaml`; digest at 10:05 local in `Europe/Berlin` fires `10:00` once, not at 11:30, not twice.
- [x] **Step 2–4:** fail → implement → pass + leak check.
- [x] **Step 5: Commit** — `feat: tick state, event batching, GitHub diff and digest clock`

### Task 10: Push, pause/resume, usage guard

**Files:**
- Create: `lib/fleetlib/secrets.py`, `lib/fleetlib/pushing.py`, `lib/fleetlib/commands/push.py`, `lib/fleetlib/commands/pause.py`, `lib/fleetlib/commands/resume.py`, `tests/test_pushing.py`

**Interfaces:**
- Consumes: `gitops.git`, `project.*`, `supervisor.*`.
- Produces `fleetlib.secrets`: `SECRET_FILE_RE` (`.env*`, `*.pem`, `*.key`, `id_rsa*`, `*credentials*`, `*.p12`, `*secret*`), `is_secret_path(path) -> bool`, `scan_added_lines(diff_text) -> list[str]` (key patterns from the leak check: AWS, GitHub, Anthropic, private-key header, `password\s*=\s*\S{6,}`) — `tests/leak_check.py` imports the key patterns from here.
- Produces `fleetlib.pushing`:
  - `push_track(p, t) -> list[str]` report lines: `git push origin <branch>` (no force; a rejected non-fast-forward is reported, not forced); if the worktree is dirty: temp `GIT_INDEX_FILE`, `read-tree HEAD`, `add -A` then `rm --cached` every `is_secret_path` file (each logged `left out: <path>`), `write-tree`, `commit-tree -p HEAD -m "wip snapshot <ts>"`, `git push -f origin <sha>:refs/heads/<branch>-wip-snap`. The real index and working tree are untouched.
  - `push_all() -> list[str]` over every project's registered tracks.
  - `pause_all(reason) -> list[str]` — every enabled track session: stop, mark `paused_by: reason` in its record, push; `resume_all() -> list[str]` — re-enable records with `paused_by`, `sync()`.
  - `usage_guard(cfg, st, now) -> list[str]` — at most every 600 s (`st["last_usage_check"]`): `claude -p /usage` (timeout 60 s) → `parse_usage`; ≥ warn → line `usage: 83% (warn at 80)` once per crossing (condition key `usage:warn`); ≥ pause → `pause_all("usage")` and line `usage: 96% — paused N tracks, pushed …; resume: fleet resume`. Also called with `force=True` when a `limit` condition was seen.
- `fleet push`, `fleet pause`, `fleet resume` print the report lines.

- [x] **Step 1: Failing tests** (temp origin repo): clean branch ahead → pushed, origin has the commit; diverged origin → `rejected (not fast-forward)`, origin unchanged; dirty worktree with `notes.md` and `.env` → `<branch>-wip-snap` on origin contains `notes.md`, not `.env`, and `git status` in the worktree is identical before/after; `pause_all` stops sessions and sets `paused_by`, `resume_all` restarts only those; usage guard: stub `/usage` 83% → warn line once across two calls; 96% → paused; called again within 600 s → no `claude -p` call.
- [x] **Step 2–4:** fail → implement → pass + leak check.
- [x] **Step 5: Commit** — `feat: fleet push, pause/resume and the usage guard`

### Task 11: `fleet-tick` orchestration, delivery, `fleet govern`

**Files:**
- Create: `lib/fleetlib/tick.py`, `lib/fleetlib/governor.py`, `lib/fleetlib/commands/govern.py`, `tests/test_tick.py`
- Modify: `bin/fleet-tick` (call `tick.main`), `lib/fleetlib/status.py` (set `STATE_HOOK`)

**Interfaces:**
- Consumes: everything from Tasks 2, 5, 6, 8, 9, 10.
- Produces `fleetlib.governor`: `NAME = "governor"`; `ensure_governor(cfg) -> str` — registers (if missing) `{name: "governor", cwd: governor_dir(), rc: "governor", model: model_for(cfg, "governor"), effort: effort_for(cfg, "governor"), mode: "auto", env: {CLAUDE_CODE_SUBAGENT_MODEL: model_for(cfg, "subagents"), CLAUDE_AUTOCOMPACT_PCT_OVERRIDE: cfg.compactAt}, prompt: "Use the fleet-governor skill. Read <governor_dir>/state.md first.", kind: "governor"}`, creates `state.md` (header only) and `log/`, enables, `sync()`; `deliver(text) -> bool` — capture the governor pane; if `is_busy` or `input_box` non-empty → `False` (Review Focus 2); else `send_literal` + `Enter` → `True`.
- Produces `fleetlib.tick.main(argv) -> int`: steps in spec order, each in its own `try/except` that logs the traceback to `tick.log` and continues:
  1. `supervisor.sync()` → one event line per action (`myapp/api: restarted`, `governor: created`).
  2. `pushing.usage_guard(...)` — always runs, also when events are paused.
  3. per project (each wrapped): per registered track session — `capture`, `transcript.read`, `detect.session_conditions` → `events.fresh` (scope = checked names); `ghwatch.snapshot/diff` (skipped on `None`); `quality.suggestions` → event lines; `clock.due_digests` → `digest HH:MM` line.
  4. unless the `events.paused` marker exists (checked right before delivering): `take_batch` → `format_batch` → `governor.deliver`; on `False` the lines return to the front of `pending`.
  - `--dry-run`: steps 1–2 skipped entirely (print what they would check), detectors run, the batch is printed to stdout instead of delivered, and state is not saved.
- `status.STATE_HOOK` → `coding` (busy), `asking`, `stalled`, `hung`, `finished`, `limit`, else `idle`.
- `tests/test_setup.py`'s "not available yet" test currently uses `fleet govern` as the missing command: when `govern` lands, change that test to inject a fake command name (monkeypatch `cli.COMMANDS`/an import stub) so it no longer depends on any real command being unimplemented.
- `fleet govern` → `ensure_governor`; `--pause` creates the marker file `state_dir()/events.paused`; `--resume` removes it. `commands/launch.py` already calls `ensure_governor` when importable.

- [x] **Step 1: Failing tests** — end to end on the test tmux socket with stub claude and gh and fixture transcripts:
  - `test_dry_run_prints_batch` — one stalled and one asking track → stdout is the formatted batch with 2 changes; nothing typed into the governor window; `tick.json` unchanged.
  - `test_event_delivered_once` — two real ticks → governor stub input receives the batch once.
  - `test_busy_governor_keeps_pending` (Review Focus 2) — governor pane shows `esc to interrupt` (stub prints it) → nothing typed, `pending` holds the lines; next tick after it goes idle delivers them; same with unsent `❯ half typed` text.
  - `test_detector_failure_does_not_stop_sync` (Review Focus 3) — gh stub exits 1 and one transcript is garbage → session still restarted, `tick.log` has the error, no GitHub lines.
  - `test_govern_pause_resume` — `--pause` → events stay pending, restarts still happen; `--resume` → delivered.
  - `test_launch_starts_governor` — `fleet launch` registers `governor` once, with `--model sonnet --effort medium` on its command line.
- [x] **Step 2–4:** fail → implement → pass + leak check.
- [x] **Step 5: Commit** — `feat: fleet-tick detection loop, governor delivery and fleet govern`

### Task 12: `fleet-say`

**Files:**
- Create: `bin/fleet-say`, `lib/fleetlib/say.py`, `tests/test_say.py`

**Interfaces:**
- `fleet-say <track|project/track|governor> "<msg>"` → `say.say(name, msg, now) -> (ok: bool, note: str)`: resolve the session; nudge cap ≤ 2 per session per rolling hour in `state_dir()/say.json` (third → exit 3, `cap reached: 2 nudges to myapp/api in the last hour — tell the human instead`); `--no-cap` for answers to questions (`fleet-governor` uses it for relaying answers, not nudges). Draft: `input_box(capture)` non-empty → send `C-u` (clear line, repeat until the box is empty, max 5), and prefix the message with `(Your unsent draft was: "<draft>")\n`. Send with `send_literal` then `Enter`. Refuse when the window is down.

- [x] **Step 1: Failing tests** in a scratch tmux window running the stub claude: no draft → stub input log gets exactly the message; with the draft `half typed` sitting in the box (typed via `send-keys -l` without Enter) → log gets one line starting `(Your unsent draft was: "half typed")`; third nudge within the hour → exit 3, nothing sent; `--no-cap` bypasses.
- **Delivery confirmation (human requirement, fix round 4):** after typing, `say` polls the target session's transcript (`fleetlib.transcript`, session id from the registry) for the message text (first line/prefix is enough) for up to `DELIVERY_WAIT` ≈ 30 s (module constant, tests shrink it). Not found → retry ONCE: if the pane shows a known dialog (recognised text list, e.g. setup/trust/settings/data-scanning dialogs) send `Escape` first, never Enter/arrow/number keys; if no known dialog just retype; poll again. Still not found → `(False, "not delivered: ...")`, exit code 4, message tells the caller to report failure instead of assuming success. Delivered does not count against the nudge cap twice on retry. Nothing ever accepts or changes a dialog. Tests with stub transcripts: delivered first time, delivered after retry (dialog present → Escape sent, none otherwise), failed after retry (exit 4).
- [x] **Step 2–4:** fail → implement → pass + leak check.
- [x] **Step 5: Commit** — `feat: fleet-say with draft preservation and nudge cap`

### Task 13: `fleet-verify`

**Files:**
- Create: `bin/fleet-verify`, `lib/fleetlib/verify.py`, `tests/test_verify.py`

**Interfaces:**
- `fleet-verify <pr> [--project P] [--track T]` → `verify.verify(p, pr: int) -> list[Step]`; after the steps it calls `quality.record_verify(project, pr, track, ok)` (a failed fetch also records a failure); `Step(name, ok: bool, detail: str)`; exit 0 only if all pass. Steps: `fetch` (`git fetch origin pull/<pr>/head base`), `worktree` (`git worktree add --detach <tmp> origin/<base>`, tmp under `state_dir()/verify/`), `merge` (`git merge --no-edit FETCH_HEAD`; conflict → fail with conflicted files, later steps skipped), one step per `checks` command (`bash -lc`, 20 min timeout, last 20 output lines in detail), `files` (changed file list, always ok), `secrets` (`secrets.scan_added_lines` over `git diff origin/<base>...HEAD` + `is_secret_path` over changed files), `cleanup` (`git worktree remove --force` + prune; runs in `finally`). Output: `✓ merge` / `✗ npm test — …` lines, then the file list.

- [x] **Step 1: Failing tests** (temp origin with `refs/pull/<n>/head` via `gitrepo.make_pr_ref`, checks `[python3 -m unittest -q]` over a toy module): clean PR → all ✓, exit 0, no worktree left; PR breaking the toy test → the check step ✗, exit 1, worktree removed; PR that adds `.env` or an `AKIA…` line → `secrets` ✗; conflicting PR → `merge` ✗ with file name.
- [x] **Step 2–4:** fail → implement → pass + leak check.
- [x] **Step 5: Commit** — `feat: fleet-verify trial-merges a PR and runs checks`

### Task 14: `fleet-rebase`

**Files:**
- Create: `bin/fleet-rebase`, `lib/fleetlib/rebase.py`, `tests/test_rebase.py`

**Interfaces:**
- `fleet-rebase <branch> [--project P]` → `rebase.rebase(p, branch) -> (ok, lines)`: refuse if a registered, enabled session's track uses that branch (`"api is running — tell it to rebase instead"`); work in the track's worktree if it exists, else a temp worktree; `git fetch origin`, `git rebase origin/<base>`; on each stop: conflicted files ⊆ `p.notes` → for each, `git merge-file --union` over stages 1/2/3 (via `git show :1:path` etc.), `add`, `rebase --continue` (with `GIT_EDITOR=true`); any other file → `rebase --abort`, fail with `"conflict in <file> (owned by <track>)"` where owner = the track whose branch commits since `base` touch that file (`git log origin/<base>..origin/<branch> --name-only`), else `unknown`; then run `checks` (fail → no push); then `git push --force-with-lease origin <branch>`. Refuses `branch` equal to `base` or `main`.

- [x] **Step 1: Failing tests** — clean rebase → pushed, origin branch contains base; conflict only in `docs/NOTES.md` (listed in `notes`) → both sides' lines present, pushed; conflict in `src/a.py` → aborted, message names the owning track, origin unchanged; running session → refused; `base` → refused; failing check → not pushed.
- [x] **Step 2–4:** fail → implement → pass + leak check.
- [x] **Step 5: Commit** — `feat: fleet-rebase for branches without a running session`

### Task 15: The fleet-governor skill

**Files:**
- Create: `skills/fleet-governor/SKILL.md`, `skills/fleet-governor/state-template.md`, `tests/test_skills.py`

**Interfaces:**
- Consumes: helper names and outputs from Tasks 6, 10–14.
- `SKILL.md` (frontmatter `name: fleet-governor`): who it is and its authority; start-up (read `state.md`, `fleet status`); the full Event → action table from the spec with the exact helper invocations (`fleet-say`, `fleet-say --no-cap`, `fleet-verify <n>`, `fleet-rebase`, `fleet launch --project P <track>`, the `gh pr merge <n> --squash` command to *give the human*, never run; the `quality` event: one message with the small example, once, then `fleet set-model <track> <controller|reviewer|subagents> <alias>` only after the human says yes in chat, never on its own; after a `reviewer` change it runs the `fleet-say … "reviewer model is now X, re-read your brief"` line that set-model prints); the second/third-time nudge rule; routine vs real decision definition; digest format (5–10 lines); memory rules (≤ ~150 lines, rewrite after anything important, older history to `log/`, reread after compaction); the "Never allowed" list verbatim; the style rule with the spec's example.
- `state-template.md`: sections per project — merged, next to merge, tracks (progress, current step), waiting on the human, nudges used.

- [x] **Step 1: Failing test** `tests/test_skills.py` — both skills parse (frontmatter `name`, `description`); governor skill contains every spec event name (`stalled`, `hung`, `dead subagent`, `asking`, `PR ready`, `merged`, `usage`, `digest`), each helper name, every "Never allowed" bullet's key phrase (including `without the human's yes`), the event name `quality`, the command `fleet set-model`, and `state.md`; `ensure_governor`'s prompt names the skill.
- [x] **Step 2–4:** fail → write → pass + leak check.
- [x] **Step 5: Commit** — `feat: fleet-governor skill`

**Stage 3 gate:** full suite + leak check, push, stage report.

---

## Stage 4 — Demo and docs

### Task 16: Demo project and end-to-end test

**Files:**
- Create: `examples/demo/README.md`, `examples/demo/spec.md`, `examples/demo/lib/slugify.py`, `examples/demo/tests/test_slugify.py`, `examples/demo/fleet.yaml`, `examples/demo/briefs/{core,cli}.md`, `tests/test_demo_e2e.py`

**Interfaces:**
- Demo: a tiny `slugify` library; spec with two tasks — `core` (the function) and `cli` (a command-line wrapper, `after: [core]`); `checks: [python3 -m unittest -q]`; the `fleet.yaml` and briefs are what `fleet plan` would produce.
- `tests/test_demo_e2e.py` copies the demo into a temp git origin, installs its project folder into the temp `~/fleet/demo`, then: `fleet launch` (core starts, cli waiting) → `fleet status` → a fake finished transcript for core + gh stub PR ready → `fleet-tick --dry-run` shows `PR #1 opened`/`finished` lines → `fleet-verify 1` passes → gh stub reports merged → `fleet launch` starts cli. It writes each command's real output to `examples/demo/screens/*.txt` when `FLEET_WRITE_SCREENS=1`.
- `examples/demo/README.md` walks `plan → launch → govern → merge → the waiting track starts` using those screen files.

- [x] **Step 1: Failing test** → **Step 2** fail → **Step 3** build the demo → **Step 4** pass, then run once with `FLEET_WRITE_SCREENS=1`, commit the screens → leak check.
- [x] **Step 5: Commit** — `docs: two-track demo with an end-to-end test`

### Task 17: README and docs

**Files:**
- Modify: `README.md` (rewrite)
- Create: `docs/concepts.md`, `docs/setup-remote.md`, `docs/setup-local.md`, `tests/test_docs.py`

**Interfaces:**
- README: what it is, 5-minute quickstart (install → `fleet setup` → `fleet plan` → `fleet launch` → `fleet status`), the command table from the spec, small examples, link to the demo and docs. Keep the useful "why worktrees" and Remote Control notes from the old README.
- `setup-remote.md`: any SSH server (key-only SSH, one user, install); GCP VM without public IP via IAP (firewall from `35.235.240.0/20` on tcp:22, OS Login; gcloud needs Python ≥ 3.10; pin `127.0.0.1` not `localhost`; tunnel port 22 once and `ssh -L` over it); phone access (Remote Control, the org toggle, Trusted Devices). Placeholders only (`<project-id>`, `<vm-name>`, `<zone>`).
- `setup-local.md`: Mac/Linux laptop, launchd note on sleep. `concepts.md`: tracks, worktrees, briefs, governor, models, each with a small example. The models section gives the rationale: Sonnet costs about half of Opus per token and is the everyday coding model, so tracks, implementer subagents and the governor default to it; planning a whole project is a one-off where Opus pays for itself; the reviewer role (judging whether a change is merge-ready without revision) is where Opus is clearly stronger, so it is the one role worth the Opus price (`models.reviewer`, per project `defaults.models.reviewer`, per track `tracks.<name>.reviewer`); always aliases (`sonnet`, `opus`, `fable`) so sessions follow the newest model after a Claude Code update; a project can move a hard track's controller to `opus` (`tracks.<name>.model`) or change all controllers (`defaults.models`). One line on effort with the reason: higher is not always better — on a merge-ready coding benchmark Sonnet 5.5 scored lower at `max` than one level below because it over-reviewed beyond the task, so raise effort per role only when there is evidence (no default is `max`; the only default is `governor: medium`). A short "when quality slips" paragraph: the governor counts a track's review fixes and PR check failures over 7 days, suggests a model upgrade once per week at 3 or more (example message), and `fleet set-model ui reviewer opus` applies it after your yes. Links the learning page `docs/learn/track-roles-and-models.html` (already on `main`, merged into `impl`; keep `concepts.md` and README consistent with it and with the built config — its `models:`/`effort:` block and `fleet set-model ui reviewer opus` example must stay true). Shows the config `models:`/`effort:` block and one small example: `tracks: { ui: { …, model: opus, reviewer: opus } }` next to `defaults: { models: { reviewer: sonnet } }` for a cheap project.
- `tests/test_docs.py`: `docs/concepts.md` mentions `models`, `sonnet`, `opus`, `reviewer`, `defaults.models`, `effort`, `set-model`; README's command table lists `fleet set-model`; `docs/concepts.md` and `README.md` both link `docs/learn/track-roles-and-models.html` and that file exists; the learning page's config block equals `config.DEFAULT_FILE`'s `models:` line (same roles and aliases); no doc contains `claude-` followed by a model name/version (aliases only); every command in the spec's command table appears in README; every relative link in `README.md` and `docs/*.md` resolves to a file.

- [x] **Steps 1–4:** failing docs test → write → pass + leak check.
- [x] **Step 5: Commit** — `docs: README, concepts and setup guides`

**Final:** whole-branch review (subagent), full suite + leak check green, push, final report.

## Ledger

<!-- Task N - <sha> - review: passed|fixes - notes -->
- Task 1 - f49981c, c633d42 - review: fixes - LICENSE holder restored (deny list was over-broad); 5 minors deferred
- Task 2 - 68cc0d8, 4197e79 - review: fixes - exact tmux targets, full non-alnum transcript-dir mangling, real quoting round-trip
- Task 3 - 2106f49, 3ae88ca - review: fixes - reviewer role, effort resolution, set-model slot, strict setup args, safer test PATH; minors deferred (see workspace ledger)
- Task 4 - bb74db4, f36172b - review: passed - opus; RED evidence + 24 mutations added after the fact; 8 minors deferred (unknown track keys should be fixed before merge)
- Task 5 - 4166c67, 4324131 - review: fixes - several-projects scoping error, unknown merge state, (status,line) result, prune hint; trust check before setup (ruling)
- Task 6 - 62d33d6, 9ef3592 - review: fixes - last_is_final on user input, harness temp-HOME cleanup, quoted yaml keys, reviewer set-model rewrites brief markers (ruling)
- Task 7 - a4011e5, cdd56f7 - review: fixes - project-name validation, briefs saved in the project folder, claude-missing check; NAME_RE trailing-newline minor deferred
- Task 8 - a609267, 90ba85c - review: fixes - finished no longer co-fires with asking, WAITING_RE tightened (ruling), TZ-safe tests; merged from worktree by cherry-pick
- Task 9 - 49ddac1, 6fbd673 - review: fixes - two-sha ledger regex (plan defect), digest keys API, quality_sent checked first, verify log pruning; merged by cherry-pick
- Task 14 - bf18634, 7dd269b - review: fixes - bytes-safe notes merge, abort on any error, restore local branch on failure, not-a-track/not-on-origin refusals; reset-guard minor deferred
- Task 10 - 90292ab, c73836b - review: fixes - slash branches (critical), secret exclusion only for uncommitted paths (ruling), checked snapshot steps, explicit refspec; tree-entry-type minor deferred
- Task 11 - f837337 102ad0e - review: fixes - fleet-tick loop, governor delivery, fleet govern; pause flag race fixed (marker file re-checked before delivery); suite 415 OK
- Task 13 - 14524a0 33b636b 23ad0a8 d5d0485 - review: fixes - fleet-verify: secret scan hardened (user git config, timeouts), no vacuous green, fetch leaves main repo refs alone, redaction of PEM/PGP/prefixed secrets; round 3 (mechanical regex) verified by controller, not re-reviewed
- Task 12 - 1ff4e66 940dce5 52022ea fdadbd8 8f4bdf4 bf19ab3 9950fcb - review: fixes - fleet-say: safe draft handling, refuse unless box provably empty, transcript delivery confirmation (exit 4), structural dialog detection, attempts count against cap; 6 fix rounds
- Task 15 - 36bd9a8 - review: passed - fleet-governor skill + state template; follow-up: exit 4/dialog rule and allow-list removal
- Task 16 - 712d0f0 dc67f41 - review: fixes - demo + e2e (real commands, screens compared and embedded in README); README setup step fixed (plan targets spec's own repo); fix round verified by controller, not re-reviewed
- Task 17 - 8e638bb 1d9e495 - review: fixes - README, concepts (models/effort/set-model/reviewer rationale), setup guides; set-model reviewer behaviour and plan path corrected; fix round verified by controller
