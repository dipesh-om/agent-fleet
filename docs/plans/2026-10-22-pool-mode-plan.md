# Pool Mode Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Lanes in an existing tmux pool pull their next task themselves from a queue built from the plans. A non-LLM dispatcher handles leases, push fallback, delivery receipts, the load cap, starting reviewers, and stall events, so wb-watch keeps only judgment and merges. The pool gets its own live board, separate from fleet-board (Task 12).

**Architecture:**
- A new package `lib/fleetlib/pool/` with its own CLI `bin/fleet-pool` and its own 60-second systemd user timer.
- The queue is SQLite (stdlib). Lanes stay in their current tmux windows and are registered as adopted, live, never-restarted records, so the existing `fleet-say` delivers to them with a transcript receipt.
- A Stop hook and a SessionStart hook in each pilot lane's worktree call `fleet-pool`.

**Tech Stack:** Python 3 stdlib plus PyYAML (agent-fleet's existing stack), bash, tmux, gh, Claude Code CLI. Tests: `python3 -m unittest` with `tests/helpers.py` `FleetTestCase` and the `claude`/`gh` stubs in `tests/stubs/`.

**Spec:** `docs/specs/2026-10-22-pool-mode-design.md` (approved 22 Oct; decisions in §8).

**One deliberate difference from the spec (§4.3):** the dispatcher runs as `fleet-pool tick` on its own timer, not as a step inside `fleet-tick`. `fleet-tick` isn't enabled on wb-app, and enabling it would start the track-mode governor for the stale v3 `fleet.yaml`. `fleet-pool tick` copies fleet-tick's per-step try/except and logging pattern (`tick._step`, `tick.log`).

## Overview: how the whole fleet flows

**1. The whole system.** Who acts, what flows where, and where the human sits.

```mermaid
flowchart LR
  H["Human"] -->|decisions| M["Mac session"]
  M -->|inbox notes| G["Governor: wb-watch"]
  M -->|3-hourly check| H
  P["Plans: Task N headings"] -->|fleet-pool queue import| Q["Queue: SQLite"]
  Q -->|Stop hook claims next task| PL["Pool lanes: ux-ds2, ce-o7"]
  G -->|assigns with nudge-tracks| ML["Manual lanes: the other 14"]
  PL --> PR["Pull requests"]
  ML --> PR
  PR --> CI["CI on box runners"]
  CI --> RV["Reviewers: pool, read-only"]
  CI --> G
  RV -->|ready to merge, changes, escalate| G
  G -->|merges| MAIN["main"]
  MAIN -->|PR sync: merged unblocks deps| Q
  WD["Watchdog: reasons every 3 min"] -->|lanes.json and alerts| G
  WD --> FB["fleet-board: whole fleet"]
  Q --> AB["agent-fleet board: pool only"]
  FB --> H
  AB --> H
  G -->|needs-you items only| H
  MAIN -->|release gate| PD["Prod Deployment"]
  PD -->|part 1 at the terminal| H
```

**2. A lane's life, from task to merge.** Each box is also a reason code from Task 13.

```mermaid
stateDiagram-v2
  [*] --> no_work
  no_work --> working : claim by hook or push
  working --> waiting_ci : PR opened
  waiting_ci --> ci_failed : a check fails
  ci_failed --> working : lane fixes
  waiting_ci --> waiting_review : checks green
  waiting_review --> working : review asks for changes
  waiting_review --> ready_to_merge : MERGE-OK at head
  ready_to_merge --> no_work : governor merges, next task
  working --> permission_blocked : prompt or denial
  permission_blocked --> working : human decides
  working --> waiting_human : question logged
  waiting_human --> working : human answers
  working --> context_full : context nearly used
  context_full --> working : handover then clear
```

**3. What happens when a lane is idle.** Automatic first, then the owner, then the human only for their two reasons.

```mermaid
flowchart TD
  I["Lane idle or stuck"] --> C["Watchdog classifies: one reason code"]
  C --> A["Automatic action from the table"]
  A --> R{"Resolved before the escalation time"}
  R -->|yes| OK["Back to working, minutes logged by reason"]
  R -->|no| O{"Owner"}
  O -->|governor| GP["wb-watch runs its playbook step for that code"]
  O -->|human| NY["Needs-you list with the exact question and a recommendation"]
  O -->|none| W["Waits: dependency, CI queue, cap or usage reset"]
  GP --> OK
  NY --> OK
  W --> OK
```

## Global Constraints

- **Dependencies:** Python stdlib plus PyYAML only, as `README.md` says ("Python 3 (stdlib + PyYAML)"). No Beads, Dolt or new runtime.
- **State:** state lives in `~/fleet/pool/`, created with `paths.private_dir`. Files are written with `paths.open_private`, so they're 0600 under umask 077.
- **Queue states:** `todo | claimed | pr_open | changes | merged | blocked | dropped`.
- **Leases:** a claim's lease is 45 min (2,700 s). It renews when the lane's transcript grew in the last 10 min. An expired lease returns the task to `todo` with `attempts+1`. At `attempts >= 2` the task becomes `blocked` and an escalation is raised.
- **Holding limits:** a lane holds at most one `claimed` or `changes` task, plus at most one `pr_open` task.
- **Push fallback:** a lane idle for ≥5 min with no claim while ready work exists gets a claim plus its card.
- **Tick:** every 60 s. Reviewers: at most `min(3, cap)` at once, only for `pr_open` tasks that are green at the head commit with no review at that commit.
- **Never auto-reviewed** (escalated to wb-watch instead): PRs touching `db/migrations/**`, `apps/server/src/modules/platform/**`, ledger or payments code (`**/ledger/**`, `**/payments/**`), and release or live scripts (`scripts/seed/live-*`, `scripts/release*`, `deploy/**`); PRs labelled `security`.
- **Merging:** the dispatcher never merges and never approves on GitHub. It posts a review as a PR comment and sends wb-watch `ready to merge: #<n> <ID>`.
- **Delivery:** only through `say.say_ex(name, msg, now, cap=False)`. Every send is logged with its result code. Every message starts with `[from pool]`.
- **No pane text** in the queue, events or metrics, except a ≤80-char subagent description.
- **Task card:** ≤1,500 chars, also written to `<worktree>/.claude/task-card.md`.
- **Kill switch:** `fleet-pool pause` stops claims, pushes and reviewers. `fleet-pool resume` undoes it.
- **Pilot:** lanes `ux-ds2` and `ce-o7` only. wb-watch keeps merging, now and after the pilot (human decision, 22 Oct).
- **Load cap:** read from `~/coord/watchdog/cap.json` `{cap, load, since}`, written by FLEET-WD (agent-fleet PR #7). If the file is missing or older than 10 min, compute it with the same table: load1 <16 gives 16; 16–28 gives 8; 28–40 gives 3; >40 gives 1.

## Review Focus

1. **The Stop hook and the push fallback can fire for the same lane in the same minute.** The lane must get the same card, not two claims. Test in Task 2 (`test_claim_is_idempotent_per_lane`).
2. **A PR title can lack the `<ID>:` prefix, or the PR can be in another repo.** The task must still move to `pr_open` when the head branch name contains the lowercased ID (`clean4-t27-…`). It must never be requeued while the lane works. Test in Task 4 (`test_branch_name_links_pr`).
3. **A plan can be edited and renumbered after import.** Re-import must keep the states of tasks that still exist, and mark `todo` tasks that vanished as `dropped`, never claimed ones. Test in Task 3 (`test_reimport_drops_only_vanished_todo`).
4. **A lane's window can close, or its session can be missing from `claude agents --json`.** It must get no pushes. Its claim expires through the lease and is requeued once. Test in Task 9 (`test_down_lane_is_not_pushed_and_claim_expires`).
5. **Reviewer output can be invalid JSON, a timeout, or a review of a different head SHA.** That must become `ESCALATE` to wb-watch, never MERGE-OK. Test in Task 8 (`test_bad_reviewer_output_escalates`).

---

### Task 1: Spike — Claude Code messaging as a transport (no merged code)

**Files:**
- Create: `docs/notes/2026-10-pool-spike.md`

**Interfaces:**
- Produces: a go/no-go line for `deliver.py` (Task 7). `fleet-say` stays the primary transport either way.

- [ ] **Step 1:** On wb-app, start a throwaway background session: `claude --bg --name pool-spike` in `/tmp/pool-spike` (an empty git repo).
- [ ] **Step 2:** Read `claude agents --json` and record which fields exist (name, sessionId, cwd, status values seen: busy/idle).
- [ ] **Step 3:** From a plain shell (not a child of the session), try sending a message through Claude Code's cross-session messaging. Record whether it returns delivered/held/refused and whether an idle session starts a turn.
- [ ] **Step 4:** Write `docs/notes/2026-10-pool-spike.md`: the commands, the observed outputs (no secrets), and a verdict line `TRANSPORT: say-only` or `TRANSPORT: socket+say-fallback`. Stop the session (`claude agents` stop, or kill its pid).
- [ ] **Step 5:** Commit: `git add docs/notes/2026-10-pool-spike.md && git commit -m "docs(pool): messaging transport spike"`

### Task 2: Queue store

**Files:**
- Create: `lib/fleetlib/pool/__init__.py`, `lib/fleetlib/pool/queue.py`
- Test: `tests/test_pool_queue.py`

**Interfaces:**
- Produces, in `fleetlib.pool.queue`:
  - `open_db(path: str) -> sqlite3.Connection`: WAL mode; creates `tasks` and `events` with the spec §4.1 columns. Path default: `pool_dir()/queue.db`.
  - `pool_dir() -> str`: `~/fleet/pool`, private.
  - `upsert_task(db, id, plan, repo, title, plan_path, heading, deps: list[str], priority=100) -> bool`: True if new. Never changes `state`, `owner` or `pr` of an existing row.
  - `ready(db, repos: list[str]) -> list[sqlite3.Row]`: `state='todo'`, every dep `merged`, `repo in repos`. Ordered by `priority, id`.
  - `claim(db, lane: str, repos: list[str], now: int, lease_s=2700) -> Row | None`: inside `BEGIN IMMEDIATE`. If the lane already holds a `claimed` or `changes` task, return that row unchanged. Otherwise take the first `ready` row and set `state='claimed', owner=lane, lease_until=now+lease_s`.
  - `renew(db, task_id, now, lease_s=2700) -> None`.
  - `expire(db, now) -> list[str]`: `claimed` rows past their lease go to `todo` (owner cleared, `attempts+1`). Rows at `attempts>=2` go to `blocked`. Returns the ids changed.
  - `set_state(db, task_id, state, **fields) -> None`; `held_by(db, lane) -> list[Row]`; `get(db, task_id) -> Row | None`.
  - `log_event(db, ts, task, lane, kind, detail) -> None`.

- [ ] **Step 1: Write failing tests**

```python
class PoolQueueTest(FleetTestCase):
    def test_ready_needs_merged_deps_and_repo(self):
        # T1 merged, T2 deps [T1] todo -> ready; T3 deps [T2] -> not ready; T4 repo=cw -> not offered to repos=["wb"]
        self.assertEqual([r["id"] for r in queue.ready(db, ["wb"])], ["CLEAN4-T2"])
    def test_claim_is_idempotent_per_lane(self):
        a = queue.claim(db, "ux-ds2", ["wb"], 1000); b = queue.claim(db, "ux-ds2", ["wb"], 1010)
        self.assertEqual(a["id"], b["id"]); self.assertEqual(b["lease_until"], 1000 + 2700)
    def test_two_processes_never_claim_the_same_task(self):
        # 2 ready tasks, 8 processes claiming for 8 lanes via multiprocessing -> 2 distinct claims, 6 None
    def test_expire_requeues_then_blocks(self):
        # claim at 0; expire(2701) -> todo, attempts 1; claim again, expire -> blocked (attempts 2)
    def test_upsert_keeps_state(self):
        # set_state(id, "pr_open", pr=12); upsert same id with a new title -> state still pr_open, pr 12, title updated
```

- [ ] **Step 2:** Run `python3 -m unittest tests.test_pool_queue -v`. Expected: FAIL (`No module named 'fleetlib.pool'`).
- [ ] **Step 3:** Implement `fleetlib/pool/queue.py` with the signatures above. `deps` is stored as a JSON text column.
- [ ] **Step 4:** Run `python3 -m unittest tests.test_pool_queue -v`. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "feat(pool): SQLite task queue with atomic claims and leases"`

### Task 3: Plan import

**Files:**
- Create: `lib/fleetlib/pool/importer.py`, `bin/fleet-pool` (subcommand `queue import` only, for now)
- Test: `tests/test_pool_importer.py`, fixtures `tests/fixtures/pool/plan-a.md`, `plan-a-renumbered.md`

**Interfaces:**
- Consumes: `queue.upsert_task`, `queue.set_state`, `tasks.FENCE` (fenced code is ignored).
- Produces:
  - `import_plan(db, path: str, prefix: str, repo: str) -> dict`: `{added, updated, dropped, no_deps: [ids]}`.
  - Task ids: `<prefix>-T<n>` from `^#{2,3} Task (\w+): (.+)$`.
  - Deps: from a `**Depends on:** T3, T7` line in the task's section, as `<prefix>-T3`; a full id (`CLEAN2-T8`) is kept as is.
  - The repo comes from `[repo: <name>]` in the heading when present, else the `repo` argument.
- CLI: `fleet-pool queue import <plan.md> --prefix CLEAN4 --repo workflow-builder` prints the dict as one line plus `no explicit deps: <ids>`.

- [ ] **Step 1: Write failing tests**
  - `test_headings_and_deps` (`Task 12a` → `CLEAN4-T12a`; deps parsed; a `### Task 9` inside a fence is ignored);
  - `test_heading_repo_tag` (`[repo: carrum-workspace]` → repo `carrum-workspace`);
  - `test_reimport_drops_only_vanished_todo` (T5 todo and T6 claimed both vanish → T5 `dropped`, T6 still `claimed`);
  - `test_reimport_is_idempotent` (`added == 0` the second time).
- [ ] **Step 2:** Run `python3 -m unittest tests.test_pool_importer -v`. Expected: FAIL.
- [ ] **Step 3:** Implement `import_plan` and the `bin/fleet-pool` entry point. Copy `bin/fleet-tick`'s header (umask 077, `sys.path` setup), and dispatch argv to `fleetlib.pool.cli.main`.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "feat(pool): import plan tasks and dependencies into the queue"`

### Task 4: GitHub sync

**Files:**
- Create: `lib/fleetlib/pool/ghsync.py`
- Test: `tests/test_pool_ghsync.py` (uses the `gh` stub's canned replies; add a `pr list` reply fixture)

**Interfaces:**
- Consumes: `github.gh_json`, `queue.*`.
- Produces: `sync(db, repos: dict[str, str], now: int) -> list[str]`.
  - `repos` maps a queue repo name to `owner/name`. It calls `gh pr list -R <full> --state all --limit 300 --json number,title,state,isDraft,headRefName,headRefOid,mergedAt,labels`.
  - A PR links to a task when its title starts with `<ID>:` or its `headRefName` contains `id.lower()` as a `-`-separated slice.
  - Results: OPEN gives `pr_open` (stores `pr`, `head_sha`); MERGED gives `merged`; CLOSED but not merged gives `todo` with note `pr closed`.
  - A task in `changes` stays `changes` until its PR's head SHA moves.
  - It returns one event line per state change: `"<ID> -> merged (#n)"`.

- [ ] **Step 1: Write failing tests:** `test_title_prefix_links_pr`, `test_branch_name_links_pr`, `test_closed_unmerged_returns_to_todo`, `test_changes_waits_for_new_head`, `test_gh_failure_changes_nothing` (gh exits 1 → no state change, returns `[]`).
- [ ] **Step 2:** Run `python3 -m unittest tests.test_pool_ghsync -v`. Expected: FAIL.
- [ ] **Step 3:** Implement `sync`. Add a `head_sha` column to `tasks` in `open_db`, with an idempotent `ALTER` guarded by `PRAGMA table_info`.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "feat(pool): sync task states from PRs in every pool repo"`

### Task 5: Pool config and lanes

**Files:**
- Create: `lib/fleetlib/pool/config.py`, `lib/fleetlib/pool/lanes.py`, `share/pool/pool.example.yaml` (installed by `install.sh`)
- Modify: `install.sh` (copy `share/pool/`)
- Test: `tests/test_pool_lanes.py`

**Interfaces:**
- Produces:
  - `config.load() -> dict` from `~/fleet/pool/pool.yaml`. Keys and defaults:
    - `repos: {workflow-builder: {gh: dipesh-om/workflow-builder, path: ~/work/workflow-builder}, …}`;
    - `lanes: {ux-ds2: {repos: [workflow-builder, agent-fleet]}, ce-o7: {repos: [workflow-builder]}}`;
    - `tmux_session: main`, `coordinator: wb-watch`;
    - `cap_file: ~/coord/watchdog/cap.json`, `alerts_dir: ~/coord/inbox`;
    - `sensitive_paths:` the Global Constraints list; `max_reviewers: 3`.
  - `lanes.states(cfg, now) -> dict[str, LaneState]`. `LaneState(name, status: "busy"|"idle"|"down", session_id, cwd, transcript_grew_10m: bool, idle_s: int)`. Inputs:
    - `claude agents --json`: the name with a trailing `-[0-9a-f]{2}` stripped;
    - `transcript.session_files(cwd, sid)` sizes, compared with the last tick's sizes, stored in `pool_dir()/lanes.json`;
    - tmux `window_activity` for `idle_s`.

    A lane that's missing from the JSON, or whose window is gone, is `down`.
  - `lanes.register(cfg, lane) -> dict`: one adopted, live, never-restarted supervisor record (`name: "pool/<lane>"`, `kind: "pool"`, `adopted: True`, `observe: False`, `restart: False`, `tmux_target: "<tmux_session>:<lane>"`, `window_id`, `cwd`, `session_id` from agents JSON). Same for the coordinator as `pool/coordinator`. Refuse when the window doesn't exist or has more than one pane (same checks as `commands/adopt.py`).
- CLI: `fleet-pool lane add <lane>`, `fleet-pool lane add --coordinator`.

- [ ] **Step 1: Write failing tests:**
  - `test_states_maps_agent_names` (stub agents JSON `ce-o7-09 busy` → `ce-o7` busy);
  - `test_missing_lane_is_down`;
  - `test_transcript_growth_detected` (write bytes to the fixture transcript between two calls);
  - `test_register_refuses_missing_window`;
  - `test_register_record_is_live_and_never_restarted`.
- [ ] **Step 2:** Run `python3 -m unittest tests.test_pool_lanes -v`. Expected: FAIL.
- [ ] **Step 3:** Implement. Extend the `claude` stub so `claude agents --json` prints `$HOME/.stub/agents.json` when present.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "feat(pool): pool config, lane states from claude agents, live adoption"`

### Task 6: Task card and hooks

**Files:**
- Create: `lib/fleetlib/pool/hooks.py`, `share/pool/card.md` (the card template)
- Test: `tests/test_pool_hooks.py`

**Interfaces:**
- Consumes: `queue.claim`, `queue.held_by`, `queue.get`, `config.load`.
- Produces:
  - `card(task_row, cfg) -> str`, ≤1,500 chars. It holds:
    - the id and title, and the plan path with its heading;
    - the repo, and "Branch from origin/main";
    - the PR title prefix `<ID>: `;
    - "When the PR is open, end your turn; the queue gives you the next task."
    - for a `changes` task, the findings from `note` (truncated so the card stays ≤1,500).
  - `write_card(lane_cwd, text) -> None`: writes `<cwd>/.claude/task-card.md`.
  - `stop_hook(payload: dict, now: int) -> dict | None`. `payload` is the Stop hook stdin JSON (`session_id`, `cwd`, `stop_hook_active`). The lane is the configured lane whose worktree path is a prefix of `cwd`; otherwise return None. Cases (spec §4.2), in order:
    1. the pool is paused → None;
    2. the lane holds a `changes` task → block with its card;
    3. the lane holds a `claimed` task with no PR → None;
    4. otherwise claim → block with the new card; an empty queue → None.
    5. Loop guard: if `stop_hook_active` and the card equals the last card blocked for this lane (in `pool_dir()/hooks.json`), return None.

    Block result: `{"decision": "block", "reason": card}`.
  - `session_start_hook(payload) -> dict | None`: for `source` in `compact`, `clear` or `resume` with an existing card file, return `{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": <card file text>}}`.
- CLI: `fleet-pool hook stop` and `fleet-pool hook session-start`. Each reads stdin JSON, prints the dict as JSON when not None, and always exits 0. On any exception it logs to `pool_dir()/hooks.log` and prints nothing, so a hook bug never traps a lane.

- [ ] **Step 1: Write failing tests:**
  - `test_stop_claims_and_blocks`;
  - `test_stop_with_changes_returns_findings_first`;
  - `test_stop_with_claimed_task_lets_lane_stop`;
  - `test_empty_queue_lets_lane_stop`;
  - `test_loop_guard`;
  - `test_paused_lets_lane_stop`;
  - `test_card_under_1500_chars` (a 5,000-char findings block still gives ≤1,500);
  - `test_session_start_reinjects_card`;
  - `test_hook_error_is_silent` (run `bin/fleet-pool hook stop` with garbage stdin).
- [ ] **Step 2:** Run `python3 -m unittest tests.test_pool_hooks -v`. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "feat(pool): Stop and SessionStart hooks that claim and re-inject the task card"`

### Task 7: Delivery with receipts

**Files:**
- Create: `lib/fleetlib/pool/deliver.py`
- Test: `tests/test_pool_deliver.py`

**Interfaces:**
- Consumes: `say.say_ex`, `queue.log_event`, `config.load`, Task 1's verdict.
- Produces: `send(db, lane: str, text: str, now: int, kind: str) -> tuple[bool, str]`.
  - It sends `"[from pool] " + text` to `pool/<lane>` with `cap=False`.
  - Rate limit: one `kind="card"` per lane per 5 min. `kind="fixes"` and `kind="coordinator"` aren't limited.
  - It logs `deliver` events with the code (`sent`, `busy`, `down`, `undelivered`, …).
  - Two non-`sent` codes for one lane within 10 min write `<alerts_dir>/ALERT-delivery.md`, one line per lane, overwriting.
  - If Task 1's verdict is `socket+say-fallback`, it tries the socket first and falls back to `say` on any error. Otherwise it's `say` only.

- [ ] **Step 1: Write failing tests** (with `say.say_ex` mocked):
  - `test_prefix_and_cap_false`;
  - `test_card_rate_limit`;
  - `test_two_failures_write_alert`;
  - `test_every_send_logged_with_code`.
- [ ] **Step 2:** Run `python3 -m unittest tests.test_pool_deliver -v`. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "feat(pool): delivery through fleet-say with logged receipts and alerts"`

### Task 8: Parallel reviewers

**Files:**
- Create: `lib/fleetlib/pool/review.py`, `share/pool/review.schema.json`, `share/pool/review-brief.md`
- Test: `tests/test_pool_review.py`

**Interfaces:**
- Consumes: `investigator.DENY_PLAN`, `config.load`, `github.gh_json`.
- Produces:
  - `is_sensitive(files: list[str], labels: list[str], cfg) -> bool`: fnmatch on `sensitive_paths`, or the label `security`.
  - `start(cfg, repo_key, pr: int, head_sha: str) -> str`: makes a detached worktree `pool_dir()/review/<repo>-<pr>` at `head_sha`, then starts `claude -p --model opus --permission-mode plan --output-format json --json-schema <schema> --setting-sources user --strict-mcp-config --disallowedTools <DENY_PLAN…> "<brief>"` as a background process. Output goes to `review/<repo>-<pr>.json`. Returns the run id `<repo>-<pr>-<sha8>`.
  - `collect(cfg, run_id, now) -> dict | None`: returns `{verdict, findings, head_sha}`, or None while running. Escalates when:
    - the output isn't valid JSON or fails the schema;
    - the process has run more than 30 min;
    - `head_sha` differs from the requested one.

    Escalation returns `{"verdict": "ESCALATE", "findings": ["<reason>"], …}`. Collecting removes the worktree.
  - Schema: `{verdict: enum[MERGE-OK, CHANGES, ESCALATE], findings: string[], head_sha: string}`.
  - `review-brief.md` holds the review prompt: read the diff against `origin/main`, check correctness, tests and security, and answer only in the schema. It's the text wb-watch uses for r-files, generalised. No Carrum names.

- [ ] **Step 1: Write failing tests:**
  - `test_sensitive_paths` (`db/migrations/0001_init.sql` → True; `docs/x.md` → False; label `security` → True);
  - `test_bad_reviewer_output_escalates` (three fixtures: non-JSON, wrong sha, timeout by mtime);
  - `test_reviewer_is_read_only` (argv includes `--permission-mode plan` and every `DENY_PLAN` entry);
  - `test_collect_removes_worktree`.
- [ ] **Step 2:** Run `python3 -m unittest tests.test_pool_review -v`. Expected: FAIL.
- [ ] **Step 3:** Implement. The `claude` stub's `-p` path writes a canned JSON reply when `STUB_REVIEW` is set.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "feat(pool): read-only parallel PR reviewers with schema output"`

### Task 9: Dispatcher tick, pause and status

**Files:**
- Create: `lib/fleetlib/pool/tick.py`, `lib/fleetlib/pool/cli.py` (all subcommands)
- Test: `tests/test_pool_tick.py`

**Interfaces:**
- Consumes: everything above.
- Produces: `run(now: int, mode: "live"|"shadow"|"dry") -> list[str]`. Each step is wrapped like `tick._step` and logs to `pool_dir()/tick.log`, under the same flock pattern as `tick.main`. In order:
  1. `ghsync.sync`.
  2. `lanes.states`.
  3. Renew the lease of each claimed task whose lane's `transcript_grew_10m`; then `queue.expire`.
  4. Cap: read `cap_file` if it's fresh (≤10 min), else the Global Constraints table. `active` = lanes busy. If `active >= cap`, skip steps 5–6.
  5. Push fallback: for each configured lane that's `idle`, `idle_s >= 300`, holds no `claimed`/`changes` task, and has ready work: `claim`, then `write_card`, then `deliver.send(kind="card")`. A `down` lane is skipped.
  6. Reviews: start reviewers for eligible `pr_open` tasks, up to `min(max_reviewers, cap)` running. Never start one when `is_sensitive` (add the event `review needed (sensitive): #n <ID>`). `collect` finished runs, then:
     - post the result with `gh pr comment <n> --body <verdict + findings>`;
     - CHANGES → `set_state(id, "changes", note=json.dumps(findings))` and `deliver.send(kind="fixes")` to the owner;
     - MERGE-OK at the current head with green checks (`gh pr checks <n> --json state`, all `SUCCESS`/`SKIPPED`) → event `ready to merge: #n <ID>`;
     - ESCALATE → event `review escalated: #n <ID>: <first finding>`.
  7. Watchdog events:
     - a lane `busy` with no transcript growth for ≥20 min → `lane <x>: busy but quiet <m> min`;
     - newly `blocked` tasks → `blocked: <ID> after 2 expired leases`;
     - delivery alerts.

     Hung subagents and nearly full contexts stay FLEET-WD's job (its alerts already reach wb-watch); the tick doesn't repeat them.
  8. Events: new lines since the last tick are batched into ONE `deliver.send(coordinator, kind="coordinator")`, joined by ` / `. If delivery fails, they're written to `<alerts_dir>/<HHMM>-pool.md`.

  Modes: `shadow` runs everything but replaces claims, sends, `gh pr comment` and reviewer starts with log lines `would …`. `dry` prints the plan and writes nothing.
- CLI:
  - `fleet-pool tick [--shadow|--dry-run]`;
  - `fleet-pool pause|resume` (marker `pool_dir()/paused`);
  - `fleet-pool status [--md PATH]`: lanes, held tasks, ready count, running reviews, last 10 events;
  - `fleet-pool queue list|dep add <id> <dep>|set <id> <state>`.

- [ ] **Step 1: Write failing tests** (end to end with stubs):
  - `test_idle_lane_gets_claim_and_card`;
  - `test_busy_lane_not_pushed`;
  - `test_cap_blocks_push`;
  - `test_down_lane_is_not_pushed_and_claim_expires`;
  - `test_changes_routed_to_owner`;
  - `test_ready_to_merge_event_never_merges` (assert no `gh pr merge` in the stub's argv log);
  - `test_sensitive_pr_not_reviewed`;
  - `test_shadow_mode_acts_on_nothing`;
  - `test_pause_stops_claims_pushes_reviews`;
  - `test_one_coordinator_message_per_tick`.
- [ ] **Step 2:** Run `python3 -m unittest tests.test_pool_tick -v`. Expected: FAIL.
- [ ] **Step 3:** Implement `tick.run` and `cli.main`.
- [ ] **Step 4:** Run the full suite: `python3 -m unittest discover -s tests -v`. Expected: PASS, including every pre-existing test.
- [ ] **Step 5:** Commit: `git commit -m "feat(pool): dispatcher tick with leases, push fallback, reviews, watchdog events, pause"`

### Task 10: Pilot metrics

**Files:**
- Create: `lib/fleetlib/pool/metrics.py`
- Test: `tests/test_pool_metrics.py`

**Interfaces:**
- Consumes: the `events` table, `lanes.json`, and the FLEET-WD baseline `~/coord/watchdog/health.json` (`idle_with_work` minutes per lane per day).
- Produces: `daily(db, day: str) -> dict`, written by the tick once per day to `pool_dir()/metrics/<day>.json`. Measures (spec §2):
  - `idle_with_ready_min` per pilot lane;
  - `deliveries_without_result` (must be 0);
  - `detect_minutes` (stall start → event);
  - `tasks_merged` per lane;
  - `dispatch_interventions`: the number of `queue set` and `lane add` commands run by people that day.
- CLI: `fleet-pool metrics [--days 7]` prints a table: the pilot lanes' numbers against the baseline average of the other lanes.

- [ ] **Step 1: Write failing tests:** `test_idle_with_ready_counts_only_when_work_was_ready`, `test_deliveries_without_result_counts_codes`, `test_metrics_table_against_baseline`.
- [ ] **Step 2:** Run `python3 -m unittest tests.test_pool_metrics -v`. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "feat(pool): daily pilot metrics against the watchdog baseline"`

### Task 11: Install, docs, shadow hour and pilot start

**Files:**
- Create: `systemd/fleet-pool.service`, `systemd/fleet-pool.timer` (`OnCalendar=*:*:00`, `Persistent=true`), `docs/pool.md`
- Modify: `install.sh` (copy `bin/fleet-pool`, `share/pool/`; print the timer install command, but don't enable it), `README.md` (one row in the command table linking `docs/pool.md`)
- Test: `tests/test_install.py`: add `test_install_copies_pool_files`.

**Interfaces:**
- Consumes: all tasks.
- Produces: a running pilot on wb-app.

- [ ] **Step 1:** Write the install test, run it (FAIL), update `install.sh`, then run it (PASS).
- [ ] **Step 2:** Write `docs/pool.md` (what pool mode is, the config keys, the hooks JSON, the commands, the kill switch, and that the pool never merges). Then commit and open the PR `FLEET-POOL: pool mode (queue, hooks, dispatcher, reviewers)`. wb-watch reviews and merges it. Nothing below runs until it's merged.
- [ ] **Step 3** (on wb-app, after merge):
  1. `./install.sh`.
  2. Write `~/fleet/pool/pool.yaml` from the example, with lanes `ux-ds2` and `ce-o7`.
  3. `fleet-pool lane add ux-ds2`, `fleet-pool lane add ce-o7`, `fleet-pool lane add --coordinator`.
  4. Import the not-started tasks for the pilot: `fleet-pool queue import` for the CLEAN2 and CLEAN4 plans (`docs/internal/superpowers/plans/2026-10-21-cleanup-{2,4}-*.md`, prefixes `CLEAN2` and `CLEAN4`, repo `workflow-builder`). Then `fleet-pool queue set <id> merged` for every task the fleet-board `board.csv` shows as merged, and `queue set <id> blocked` for tasks other lanes hold.
  5. Send wb-watch the `no explicit deps` list to confirm or add with `queue dep add`.
- [ ] **Step 4:** Shadow hour: `fleet-pool tick --shadow` every minute for 60 min (install the timer with `ExecStart=… tick --shadow`). Read `tick.log`. Expected: `would claim` / `would send` lines only for idle pilot lanes, no `would` lines for other lanes, and no errors. Any surprise → fix, re-run the hour.
- [ ] **Step 5:** Go live:
  1. Switch the timer to `tick` and enable it.
  2. Add the hooks to the two lanes' worktree `.claude/settings.local.json`:

     ```json
     "hooks": {
       "Stop": [{"hooks": [{"type": "command", "command": "fleet-pool hook stop"}]}],
       "SessionStart": [{"hooks": [{"type": "command", "command": "fleet-pool hook session-start"}]}]
     }
     ```

     Keep the existing `permissions` block untouched. If the classifier blocks the edit, log the exact JSON in needs-human.md for the human.
  3. Tell wb-watch, via an inbox note, to stop hand-assigning ux-ds2 and ce-o7, and to merge on `ready to merge` events as usual.
- [ ] **Step 6:** Daily for 7 days: `fleet-pool metrics --days 7` goes into the Mac fleet check report. Day 7: compare against spec §2 and hand the numbers to the human for the roll-out decision.

### Task 12: The agent-fleet board (separate from fleet-board)

**Why** (the human, 22 Oct: "who will make sure to give overall Live board of the agent fleet's works … have we consider this too with fleet-agent", then "keep board and agent-fleet board both seperatly"):

| | fleet-board (unchanged) | agent-fleet board (this task) |
|---|---|---|
| **Repo** | `dipesh-om/fleet-board` | `dipesh-om/agent-fleet-board` (private, new) |
| **Shows** | The whole fleet: all plans and totals, all lanes, box, PRs, needs-the-human | The pool only: its lanes, queue, claims and leases, deliveries, reviews, events, pilot metrics, dispatcher health |
| **Built by** | `~/coord/bin/board-sync` + `board-publish` (box timer `fleet-board.timer`) | `fleet-pool board`, owned and tested in agent-fleet |
| **Source of truth** | Plans plus PR titles and branches | The pool queue (`queue.db`) plus `claude agents --json` |

The two boards never write to each other's repo. **This task doesn't modify fleet-board.** The Mac session adds one link line to it, "Pool lanes ux-ds2 and ce-o7: see the agent-fleet board", at go-live.

**Files:**
- Create: `lib/fleetlib/pool/board.py`, `tests/test_pool_board.py`
- Modify: `lib/fleetlib/pool/cli.py` (subcommand `board`), `lib/fleetlib/pool/tick.py` (publish every 5th tick), `share/pool/pool.example.yaml` (`board_repo`, `board_clone`), `docs/pool.md` (a "The agent-fleet board" section)

**Interfaces:**
- Consumes: `queue`, `lanes.states`, `metrics.daily`, `review` run files, the `events` table, `config.load`.
- Produces:
  - `board.render(db, cfg, now) -> str`, the README. Sections:
    - **Dispatcher:** last tick time, errors in the last hour, paused or running, cap and its source (`cap.json` or computed), shadow or live.
    - **Lanes:** each pool lane's status (busy, idle or down), held task and state, lease minutes left, idle minutes, the last delivery code and time.
    - **Queue:** counts for ready, claimed, PR open, changes, blocked and dropped, then lists for ready (top 10 by priority), claimed, changes and blocked (id, title ≤60 chars, owner, PR).
    - **Reviews:** running (PR, started, minutes), and the last 10 results (PR, verdict, head sha8).
    - **Events:** the last 20 (time, kind, id, lane, PR; no pane text).
    - **Pilot:** the `metrics` table for the last 7 days against the baseline, with the spec §2 targets and a pass/miss mark per measure.
    - **Chart:** an hourly line of ready vs claimed over 48 h (`xychart-beta`), from `pool_dir()/series.csv`, which the tick appends to.
  - `board.publish(cfg, now) -> str`: writes `README.md`, `queue.csv` (id, plan, repo, state, owner, pr, attempts, updated) and `series.csv` into `board_clone`, then force-pushes ONE commit to `board_repo`. It returns `pushed`, `unchanged` or `push failed: …`. It never touches `dipesh-om/fleet-board`.
- CLI: `fleet-pool board [--dry-run]`. A dry run prints the README.

- [ ] **Step 1: Write failing tests:**
  - `test_board_sections_present`;
  - `test_lease_minutes_left`;
  - `test_pilot_targets_marked` (idle down 85% → pass; deliveries without a result 1 → miss);
  - `test_no_pane_text_in_output` (fixture pane text with a fake secret never appears in README or CSVs);
  - `test_publish_targets_only_board_repo` (the git stub's argv has only `agent-fleet-board` remotes);
  - `test_tick_publishes_every_fifth_tick`;
  - `test_mermaid_block_parses`: skipped when `node` and mermaid are missing; otherwise the `xychart-beta` block parses.
- [ ] **Step 2:** Run `python3 -m unittest tests.test_pool_board -v`. Expected: FAIL.
- [ ] **Step 3:** Implement `render` and `publish`. In `tick.run`, after step 8: append a series row, and every 5th tick call `board.publish` (live and shadow modes; in shadow mode the README header says **SHADOW**).
- [ ] **Step 4:** Run the full suite: `python3 -m unittest discover -s tests -v`. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "feat(pool): the agent-fleet board, published to its own repo"`
- [ ] **Step 6** (on wb-app, with Task 11 step 3):
  1. The repo `dipesh-om/agent-fleet-board` (private) must exist. The Mac session creates it; lanes don't create repos.
  2. Set `board_repo` and `board_clone` in `pool.yaml`.
  3. Run `fleet-pool board --dry-run` and check the sections.
  4. During the shadow hour, confirm the board shows SHADOW and updates every 5 min.
- [ ] **Step 7:** The Mac fleet check reports "agent-fleet board stale" when its README `Updated` time is over 20 min old, the same way as fleet-board. wb-watch owns agent-fleet board bugs, as with any agent-fleet code.

### Task 13: Lane reasons — why each idle lane is idle, and what happens next (FLEET-WD-2)

**Why** (the human, 22 Oct: "if lanes is stuck and or idle can we also maintain the reason .. and what fleet-agent will do to maintain it ?", approved with "yes, add Task 13 and send it"): "idle" today hides very different causes. Every idle or stuck lane gets **one reason**, an **automatic action**, an **owner** and an **escalation time**. The watchdog (FLEET-WD, all lanes) and the pool (pool lanes) share one detector.

**The reason table** (16 codes; the last three added are `orphan_process`, `mem_hog` and `cpu_hog`; the code is the contract; order = precedence, the first match wins):

| # | code | detected by | automatic action | owner / escalate after |
|---|---|---|---|---|
| 1 | `undelivered` | non-dim text after `❯` while idle (`say._dim_text` false) | press Enter once and re-check (watchdog) | wb-watch / 10 min |
| 2 | `orphan_process` | a leftover dev or test process of the lane (re-parented to init or the user manager, 6 h or older, no merged-PR listener) found by the orphan reaper | the reaper: alert only by default; with `--reap` TERM, wait 10 s, then KILL after a full re-check; the alert carries pid, age, RSS and process name only | wb-watch / no timer; **at once** when the process RSS is 4 GB or more |
| 3 | `mem_hog` | the lane's process tree holds 8 GB RSS or more, or grew 1 GB/h or more over 3 samples | alert with the top process name, RSS and age; an idle lane whose top process is a dev or test server is asked, in alert text only (never typed), to stop its stack | wb-watch / 15 min |
| 4 | `permission_blocked` | a prompt on screen (`say._is_menu`, "Do you want to") or a classifier denial in the last 20 transcript records | **never answer**; write the exact command to needs-human.md | **human** / at once |
| 5 | `usage_limit` | the usage guard's paused marker, or a limit message in the pane | wait for the reset | none |
| 6 | `hung_subagent` | a subagent line ≥20 min with no transcript growth | pool: tell the lane to stop it; manual: alert wb-watch | wb-watch / 20 min |
| 7 | `cpu_hog` | one process at 90% CPU or more for 30 min or more while the lane is idle (no tool call in the transcript) | alert asking the lane what it runs | wb-watch / 30 min |
| 8 | `context_full` | `<10% until auto-compact`, or `/clear to save ≥180k` while idle | pool: ask for a handover, then wb-watch runs `/clear` (SessionStart re-injects the card); manual: alert | wb-watch / 15 min |
| 9 | `ci_failed` | the lane's open PR (from its branch) has a failing required check at its head | pool: send the lane the failing check names; manual: alert | lane, then wb-watch / 30 min |
| 10 | `waiting_human` | an unresolved needs-human.md entry naming the lane, or the lane's task, in the last 48 h | shown in "Needs you" with the recommendation | **human** |
| 11 | `waiting_dependency` | the lane's task has an unmerged dependency (queue deps, or board `depends_on`) | none: it unblocks on merge | none |
| 12 | `waiting_ci` | the lane's PR checks are queued or running | none; flag if no runner is online | wb-watch / 60 min |
| 13 | `waiting_review` | the lane's PR is green at its head with no review at that head | pool: start a reviewer; manual: add to wb-watch's review list | wb-watch / 30 min |
| 14 | `capped` | busy lanes ≥ the cap in `cap.json` | none: resumes when the cap rises | none |
| 15 | `no_work` | no PR, no claim, and no `todo` row owned by the lane | pool: claim the next ready task; manual: alert wb-watch with the top 3 ready tasks | wb-watch / 15 min |
| 16 | `unknown` | none of the above | ask the lane one line, "What are you waiting on? Reply in one line." (pool via `deliver`; manual via wb-watch), and record the answer as the note | wb-watch / 30 min |

**Governor playbook** (what wb-watch does when a reason escalates to it; added to its manual):

| code | wb-watch does |
|---|---|
| `undelivered` | resend with `nudge-tracks` (it confirms delivery); if that fails twice, check the pane for a dialog and log `permission_blocked` |
| `hung_subagent` | tell the lane: "stop the hung subagent (name) and carry on with your task" |
| `context_full` | ask the lane for a handover note (task, branch, PR, next step); then `/clear` it (pool lanes get the card back from the SessionStart hook; manual lanes get the handover pasted) |
| `ci_failed` | read the failing job's log; a known flake → rerun the failed job once; a real failure → send the lane the test names and the first error line |
| `waiting_ci` (>60 min) | check the runners (`wb-ci-health`, `claude agents`); a stuck run → cancel and rerun; no runner online → alert the Mac session |
| `waiting_review` | review it in the next parallel batch (one Opus review agent per PR, batches of 4–5), not serially |
| `no_work` | assign the top ready task (the alert lists the top 3) to the lane with nudge-tracks; record it on the board |
| `unknown` | ask the lane "What are you waiting on? Reply in one line." and record the answer as the lane's note; if the answer names a new cause, tell the Mac session so the table can grow |
| `orphan_process`, `mem_hog`, `cpu_hog` | read the alert (pid, age, RSS, process name), ask the lane what it runs, and have it stop what it no longer needs; never signal a process from here, the reaper's own rules decide that |
| `permission_blocked`, `waiting_human` | never decide; make sure needs-human.md has the exact command or question with options and a recommendation; the Mac session takes it to the human |
| `waiting_dependency`, `capped`, `usage_limit` | nothing: these resolve themselves; only check that the blocker is real (the dependency PR is open, the cap is current) |

**Rules:**
- The watchdog still never types text into a manual lane (FLEET-WD rule). For manual lanes, its actions are Enter (#1) and alerts; wb-watch does the rest.
- Nothing ever answers a permission prompt or changes settings.

**Files:**
- Create: `lib/fleetlib/reasons.py`; `tests/test_reasons.py`; fixtures `tests/fixtures/reasons/` (pane captures, one per code, and a transcript with a classifier denial).
- Modify: `bin/fleet-watchdog` (FLEET-WD), `lib/fleetlib/pool/tick.py` (step 7 uses reasons), `lib/fleetlib/pool/board.py` (lane rows show reason, since, action, owner), `docs/pool.md` (the table above).

**Interfaces:**
- Produces:
  - `reasons.Facts`, a dataclass: `lane, status ("busy"|"idle"|"down"), idle_s, pane_tail_raw (str, never stored), transcript_recent (list), pr (dict|None: number, head_sha, checks "pass"|"fail"|"pending"|"none", reviewed_at_head bool), task (dict|None: id, deps_open bool), needs_human (bool), cap_reached (bool), usage_paused (bool), subagent_quiet_min (int|None)`.
  - `reasons.classify(f: Facts) -> Reason`. `Reason(code: str, detail: str ≤80 chars, action: str, owner: str, escalate_after_min: int|None)`. It walks the table in order and returns the first match. Busy lanes get `Reason("working", …)`.
  - `reasons.ESCALATE`, `ACTIONS` and `OWNERS`: dicts keyed by code, with the table's values.
  - `reasons.track(state: dict, lane, reason, now) -> dict`: keeps `since` per lane, resetting when the code changes, and adds idle minutes to `state["minutes"][day][code]`.
- **Outputs:**
  - FLEET-WD writes `~/coord/watchdog/lanes.json`: `[{lane, status, code, detail, since, action, owner, escalate_at}]` (no pane text).
  - `health.json` gains `idle_minutes_by_reason` per day.
  - An alert is raised once per lane and code when `now ≥ since + escalate_after_min`.
  - The pool writes the same fields for pool lanes into `pool_dir()/lanes.json`.

- [ ] **Step 1: Write failing tests:**
  - one test per code from its fixture (`test_classify_undelivered` … `test_classify_unknown`);
  - `test_precedence` (undelivered and ci_failed together → undelivered; permission_blocked beats everything except undelivered);
  - `test_since_resets_on_code_change`;
  - `test_minutes_by_reason_accumulate`;
  - `test_escalation_fires_once`;
  - `test_no_pane_text_in_lanes_json`;
  - `test_never_answers_prompt` (a `permission_blocked` fixture → no send-keys in the tmux stub's log).
- [ ] **Step 2:** Run `python3 -m unittest tests.test_reasons -v`. Expected: FAIL.
- [ ] **Step 3:** Implement `reasons.py`. Wire it into `fleet-watchdog` (each run builds `Facts` per lane; the PR comes from the lane's branch via `gh pr list --head <branch>`, cached for 2 min) and into `pool/tick.py` step 7.
- [ ] **Step 4:** Run the full suite: `python3 -m unittest discover -s tests -v`. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "feat(reasons): every idle lane gets a reason, an action, an owner and an escalation time"`
- [ ] **Step 6** (Mac session, after merge): fleet-board's lanes table reads `~/coord/watchdog/lanes.json` and adds the columns reason, since, automatic action and owner. A new chart shows idle minutes by reason per day, and "Needs you" includes every lane with code `permission_blocked` or `waiting_human`.
