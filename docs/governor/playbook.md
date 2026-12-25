# Governor playbook

What a fleet governor does, situation by situation. It's written from running a pool of about 16 Claude Code lanes on one box for three weeks. **The goal is that agent-fleet does all of this itself.** Each row says what is automated today and what still needs an LLM governor or the human.

The incident log behind each rule is [lessons.md](lessons.md). A rule without a lesson is a guess, so add the lesson first.

## 0. Where each piece lives

Status as of 30 Oct 2026. All of these are on `main`.

| piece | PR | what it adds |
|---|---|---|
| `fleet-watchdog` | af#7 | 3-minute non-AI check; lane cap in `cap.json`; presses Enter once on undelivered input |
| pool queue, hooks, dispatcher | af#10 | `fleet-pool`: SQLite queue from plans, Stop/SessionStart hooks, own timer |
| pool delivery, reviewers, metrics, board | af#11 | receipts, read-only reviewers, pilot metrics, the agent-fleet board (`fleet-pool board`, own private repo, never the fleet-board repo) |
| heavy-run queue | af#13 | `heavy-run`: one box-wide queue for heavy jobs |
| orphan reaper, lane reasons, box guard | af#16 | one reason per lane, resource codes, alert-only reaping |

The pool has its own board, separate from the whole-fleet board; they never write to each other's repo. See `docs/pool.md`.

## 1. The governor's job in one paragraph

Keep every lane busy on ready work, deliver every message with a receipt, catch stalls within minutes, keep the box healthy, review and merge green work, and ask the human only for what the rules reserve for them. Everything that a script can decide (state, timing, routing, thresholds) moves out of the LLM governor into `fleet-tick` / `fleet-pool tick` / `fleet-watchdog`. The LLM governor keeps judgment: reviews, escalations, splitting plans into tasks.

## 2. Lane reasons: one per idle lane, each with an action

Precedence is top to bottom; the first match wins.

| code | detected by | automatic action | owner / escalate after | automated today? |
|---|---|---|---|---|
| `undelivered` | non-dim text after `❯` while idle | press Enter once, re-check | governor / 10 min | `fleet-watchdog` presses Enter once (af#7) |
| `orphan_process` | node/nest/next in a lane worktree, parent systemd, no listening port, older than 6 h | stop it (TERM, then KILL) when the lane is idle | governor / at once if ≥4 GB | orphan reaper, alert-only unless `--reap` (af#16) |
| `mem_hog` | lane process tree ≥8 GB, or growing ≥1 GB/h | alert with the top process; an idle lane stops its dev stack | governor / 15 min | watchdog detects and alerts (af#16) |
| `permission_blocked` | a prompt on screen, or a classifier denial in the transcript | **never answered**; exact command to the human list | human / at once | watchdog detects, never answers (af#16) |
| `usage_limit` | the usage guard is paused, or a limit message | wait for the reset | none | fleet-tick usage guard |
| `hung_subagent` | a subagent line ≥20 min with a quiet transcript | tell the lane to stop it | governor / 20 min | watchdog detects; pool tells the lane (af#16, af#10) |
| `cpu_hog` | one process ≥90% CPU for ≥30 min while the lane is idle | ask the lane what runs; stop a stray loop | governor / 30 min | watchdog detects and alerts (af#16) |
| `context_full` | <10% until auto-compact, or ≥180k tokens, while idle | handover file → `/clear` → "read the handover and continue" (§4) | governor / 15 min | board; manual procedure |
| `ci_failed` | the lane's PR has a failing check at its head | flake: rerun once; real: send the lane the test names and the first error | lane, then governor / 30 min | board; manual triage |
| `waiting_human` | an open needs-human entry names the lane or its task | shown on the human list with options and a recommendation | human | board |
| `waiting_dependency` | the task's dependency hasn't merged | none; it unblocks on merge | none | pool queue (af#10) |
| `waiting_ci` | the PR's checks are queued or running | none; after 60 min check the runners | governor / 60 min | board |
| `waiting_review` | green at its head, no review at that head | start a reviewer (parallel batch) | governor / 30 min | pool reviewers (af#11) |
| `capped` | busy lanes ≥ the cap | none; resumes when load drops | none | `cap.json` from the watchdog (af#7) |
| `no_work` | no open PR and its last task is finished | claim the next ready task | governor / 15 min | pool Stop hook (af#10) |
| `unknown` | none of the above | ask "What are you waiting on? One line." and record it; grow this table | governor / 30 min | manual |

**Measure it:** idle minutes per reason per day go to `health.json` (af#16); the pool also samples `lane_idle` (af#11). Log one row per lane every 5 min. On the reference fleet, two thirds of idle time was coordination (finished lanes not reassigned, full contexts left for hours), not hardware.

## 3. Messages

- Never fire-and-forget: confirm every message in the target's transcript, or use a transport with a receipt. Retry once, then alert.
- Long messages go in a file; the typed line only points at it.
- A file dropped in an inbox is not a message: type a pointer to it and confirm the coordinator logged reading it.
- Questions addressed to a session belong to whoever owns its work now; when a session closes, its open questions move with the handover.
- Label every message with its sender. A relayed human decision quotes the human's words with a time; nothing else may claim to be the human.
- Dim text after `❯` is a suggestion, not a pending message.
- A watcher that polls a notes file matches every heading level the writer uses and survives its own machine sleeping: the poll loop runs on the watcher's side with a fresh connection per poll, and it prints a visible "armed at N" line. After a watcher was down, the watching session reads everything since its last baseline before answering anything else.

## 4. Context: the only allowed slash command

`/clear` only for `context_full`, only when the lane is idle:
1. ask for `.claude/handover.md` (task, branch, PR, next step, open questions);
2. wait until the file is newer than the request;
3. send `/clear`, confirm the input box is empty;
4. send "Read .claude/handover.md (and .claude/task-card.md) and continue".

Pool lanes re-read their task card from the SessionStart hook automatically.

## 5. Work flow

- Every plan task has a queue row from the plan file: nothing exists only in someone's head. Re-importing keeps states.
- Plans move. Read every plan directory (e.g. both `docs/superpowers/plans` and `docs/internal/superpowers/plans`). Prefer plan-prefixed task ids in PR titles and branch names (`CLEAN4-T27: …`, `clean4-t27-…`).
- A manual "in progress" mark never outlives its PRs: all linked PRs merged means done.
- Totals must add up to the plan file. Fold split rows (T13a, T13b) into one task.
- A merge freeze holds merges, not new branches.
- The coordinator's PR survey covers every repo the fleet works in (platform, workspace, governor), not just the platform repo. A green PR older than 4 h with no review is an alert.
- **Push once per task** (plus once per review round). Every push cancels and restarts the PR's CI.
- **A hand-off carries its tools and its proof.** Before a plan goes to a lane, the skills it names are installed where lanes run: user-level on the box, or restored from a lock file committed in the repo. Project folders that git ignores never reach a lane. Install at user level only what is safe for every lane on the box; a skill whose description says "load me before any change of kind X" will be picked up by unrelated lanes.
- **The last task of a plan is "before merge".** Its outputs go in the PR description: the diff-review findings (changed code with no test, what else the change can break), the code-review findings, and the verification commands with their real output, each with how it was settled. The coordinator holds the merge when one is missing. For a plan already running, add this as a merge condition by relay; do not edit its tasks.

## 6. CI and runners

- One CI run per change: PR branches run on `pull_request`; `push` only on main. Cancel superseded PR runs.
- Every repo the fleet works in needs the runner switch (`CI_RUNNER`) and a runner. A repo without one fails at job start, with no log.
- A failing job with no steps and no log is infrastructure (runner, billing, label), not code.
- Runners that share one Docker daemon must not prune globally after each job: prune only old objects while other jobs run, and do the full prune when the host is idle or disk is low.
- "Runners busy but nothing running" is usually wrong: a run with any job still waiting is listed as `queued`, not `in_progress`, so `run list --status in_progress` misses it. Check each runner's job with the run's jobs API (`runner_name`, `status`) before restarting any runner.
- Tests must not depend on the time of day (digest hours, timezones) or on which python is first on PATH.
- Watch runner saturation: when all runners are busy more than a third of the time and jobs queue for over 15 min, add runners if memory allows.
- A new runner whose name must be in a repo-side map (port bases, for example): merge the map first, then label the runner only after every open PR's latest run was created after that merge. Older runs use their old merge ref, even on re-run, and fail on the new runner.
- Fetching a private repo in CI over HTTPS needs Basic auth (`x-access-token:<token>`), not a Bearer header.
- CI runs on its own machine, not on the box the lanes use. CI machines are on-demand; spot only with automatic restart and an alert when no runner is online.
- Artifacts: save one only where a later run or a person uses it (main or release, not every PR), and keep it ≤2 days unless a later run downloads it (for example a deploy job re-run after approval). Alert when stored artifacts pass 70% of the quota. When every PR fails at the same upload or infrastructure step, raise it to the human at once; storage usage is re-measured only every 6–12 h, so deleting is slow to take effect.

## 7. Box health

- Heavy jobs (install, build, verify, snapshot, e2e-demo, stress) go through `heavy-run <kind> -- <cmd>` (af#13): one shared queue that runs one job at a time (16 GB box), admission on free memory and load, and a systemd memory cap per job. Never point `HEAVY_DIR` elsewhere.
- Sample CPU (from /proc/stat deltas, not just load), RAM, swap, disk, per-lane RSS and CPU, orphans, containers and busy runners every 5 min, and keep the history.
- Report CPU as the 1-hour average of those samples, per machine (box and CI). A snapshot taken during the reporting script's own run misleads.
- When available memory is under 15 GB or swap is above 80%: alert with the top 3 lanes by RAM and lower the lane cap one step.
- Raise the cap again automatically after two healthy samples. Never rely on someone remembering to raise it.
- Long-running dev servers can leak (one reached 77 GB after 9 days). Reap orphans, and file a leak investigation whenever a server grows steadily.

## 8. The human

- **One pending list**, built every 5 min from three sources:
  - the coordinator's checklist (fixed table: id, type, what, blocks, recommendation, since, status);
  - lane needs-human entries in a fixed format (`## <time> | <ID> | NEEDS-HUMAN | <title>` plus Question, Options, Recommendation, Blocks);
  - lanes blocked on the human.

  Blocking items go first, then the oldest.
- A needs-human entry that only records a default must not be marked NEEDS-HUMAN.
- The governor never answers permission prompts, never changes settings, never handles credentials, and never deploys. It routes these to the human with the exact command and a recommendation.
- Before asking the human, check whether it's really theirs: a "permission" item can be a merge conflict or a missing CI variable.
- Notes addressed to the coordinator must surface on its next check; a request can't sit unread for hours.
- **A safety-check refusal is not the human's "no".** When the coordinator's own auto-mode safety check refuses an action, record it as "refused by safety check", try one narrower form, then raise a needs-human entry with the exact command. Never idle on it. A greyed suggestion in an input box is not typed text.
- **Gated is not done.** When every ready task is gated (a readiness or approval check fails), read the gate's report and dispatch the work that clears it (missing tests, missing columns, missing approvals routed to the human). Idle lanes plus an unchanged check line for 2 h is an alert.
- **"Held for the human" needs a question.** A coordinator may hold work for the human only with a pending-list row (question, recommendation). Dispatching tasks from an approved plan and nudging idle lanes never wait on the human. A check line that repeats unchanged for 2 h is an alert, and each check re-reads PR and CI status instead of copying the previous line.
- **"Waiting on the human" has a clock.** Any coordinator line "waiting on you / waiting on human" older than 30 min goes to the top of the pending list with the question and a recommendation; the governor alerts if it passes 2 h.
- **Liveness is checked from outside.** The coordinator can't report its own death. A check outside the box runs every 30 min and alerts the human when the coordinator's state file is older than 45 min, any session shows "Login expired", or the box is unreachable. A relay with no ack after 30 min means the receiver is down: check liveness before resending.
- **Entries for another session escalate.** An urgent entry addressed to another session (a planner, a deploy session) with no ack in 30 min goes on the human's pending list with the question and a recommendation. Logging "silent since" is not escalation.
- **Measure idleness from dated evidence.** A lane's idle time comes from the last dated transcript entry or its pane output, never from a file's modified time (idle sessions get undated housekeeping lines appended). Before trusting an idle alarm, test it against a lane known to be idle.
- **A human override reaches the plan.** When the human overrides a plan line (do it now, do it earlier, skip a wait), the coordinator edits that line in the operator's plan, marks the old line overtaken, and asks the operator to confirm. A GO with no "started" mark after 6 h is an alert on the pending list.
- **Handed-over pushes freeze the branch.** Once a push is handed to the human, the lane does not move that branch (no merge of main, no new commit) until it has run. Push first, mark the PR ready at least 60 s later, so the ready-state CI run is the one kept.

## 9. Releases

- A release gate is a list of PRs plus green checks. When it's met, hand over once (with a marker file), and never twice.
- Before anything on live is stopped or dropped, run every check that can fail in a read-only preflight, including a dry restore into a scratch database with live's role layout.
- After the release: build or refresh derived data (report views). An unbuilt view answers "not built yet", not 500.
