# Pool mode: lanes that pull their own work

**Date:** 22 Oct 2026. **Status:** approved by the human on 22 Oct 2026 (decisions in §8).
**Approval:** 21–22 Oct: the human said yes to "a quick watchdog today plus a 2-lane pilot". The watchdog (FLEET-WD) is being built separately, and its logs are this pilot's baseline.

## 1. Problem

agent-fleet was built for **tracks**: one long-lived session per branch, a `fleet.yaml`, and a governor woken by `fleet-tick`. The wb-app fleet doesn't run that way. It is a **pool** of about 16 lanes that take tasks from many plans (CLEAN1–4, PAY-GAP, NTC, LIM, hygiene). It was started by hand in tmux session `main` and is coordinated by one Claude session, wb-watch. `fleet-tick` was never switched on for it.

**What goes wrong, with evidence:**

| # | Failure | Evidence |
|---|---|---|
| F1 | Lanes finish and wait to be told. Nothing pulls work. | 21 Oct 17:42: ux-ds2 idle 16 h, anseed 10 h. 22 Oct 00:52: 6 of 16 idle while ~10 plan tasks were ready. |
| F2 | Delivery by `tmux send-keys` is fire-and-forget. | 21 Oct 17:20–17:44: 4 messages typed but never sent. `nudge-tracks` checks delivery, but wb-watch often bypassed it. |
| F3 | One LLM does dispatch, review, CI triage and merges, serially. | 16 green PRs queued for review on 21 Oct, while their authors sat idle. |
| F4 | Load throttling is remembered, not computed. | The cap stayed at 1–3 after load fell from 44 to 3.5. |
| F5 | The backlog is free text and goes stale. | `backlog.md` last updated 19 Oct. The seed-tiers plan was lost from 16 to 21 Oct. "Backlog thin" was declared while 35 plan tasks had no PR. |
| F6 | Dependencies are handled by asking. | "#444 and #446 wait for you to tell me their predecessor has merged". A "freeze until #490" idled lanes for hours. |
| F7 | Hangs and full contexts go unnoticed. | A subagent sat at "Loading SendMessage tool schema" for 2 h. sp-lifecycle stalled at 0% context. |

## 2. Goal and success measures

**Goal:** a lane is never idle while ready work exists. Every message has a delivery receipt. Routine dispatch needs neither the human nor an LLM.

**Pilot success (7 days, 2 lanes, compared with the watchdog's baseline for the other lanes):**

| Measure | Target |
|---|---|
| Idle-with-ready-work minutes per lane-day | down ≥80% |
| Messages without a delivery result | 0 |
| Time to detect a hung lane or subagent | ≤10 min |
| Tasks merged per lane-day | not lower than baseline |
| Interventions by the human or wb-watch for dispatch | 0 per day |

**Non-goals:**
- replacing LLM review or judgment;
- merging without a review;
- changing CI;
- moving the other 14 lanes during the pilot;
- adopting Gas Town, Beads or any new runtime dependency.

## 3. Design overview

```mermaid
flowchart LR
  P["Plans: Task N headings"] -->|fleet queue import| Q["Queue: SQLite"]
  GH["GitHub: PRs, checks, merges"] -->|every tick| D["Dispatcher: fleet-tick pool step"]
  A["claude agents --json"] -->|busy or idle| D
  D -->|claim plus task card| L["Pilot lane"]
  L -->|Stop hook: fleet pool next| Q
  D -->|ready PR| R["Reviewer: claude -p, one per PR"]
  R -->|MERGE-OK or CHANGES| D
  D -->|changes| L
  D -->|ready to merge, escalations| W["wb-watch: judgment only"]
```

**What runs where:**
- **Plain scripts (no LLM):** queue, claims, dependencies, dispatch, delivery receipts, load cap, watchdog, starting reviewers, and routing review results.
- **LLM:** the lane doing the task, the reviewer judging a PR, and wb-watch for escalations, merges (in the pilot) and splitting plans into tasks.

## 4. Components

### 4.1 Queue (`lib/fleetlib/pool/queue.py`, `~/fleet/pool/queue.db`, mode 0600)

SQLite (stdlib) in WAL mode. Claims use `BEGIN IMMEDIATE`, so two lanes can never claim the same task.

```text
tasks(id TEXT PK,           -- e.g. CLEAN4-T11 (plan prefix + task number)
      plan TEXT, repo TEXT, title TEXT, plan_path TEXT, heading TEXT,
      deps TEXT,             -- JSON list of task ids
      priority INT DEFAULT 100,
      state TEXT,            -- todo | claimed | pr_open | changes | merged | blocked | dropped
      owner TEXT, lease_until INT, pr INT, attempts INT DEFAULT 0, note TEXT, updated INT)
events(ts, task, lane, kind, detail)   -- append-only audit
```

- **Ready** means `state=todo` and every dependency is `merged`. A task whose `repo` the lane isn't set up for is never offered to that lane.
- **`fleet queue import <plan.md> --prefix CLEAN4 --repo workflow-builder`** reads `### Task N:` headings. Dependencies come from a `**Depends on:** T3, T7` line under a heading, or from `fleet queue dep add`. Without either, the task has none. Re-importing is idempotent: it adds new tasks and never resets state.
- **GitHub sync** (every tick):
  - a PR whose title starts with `<ID>:` sets `pr` and moves the task to `pr_open`;
  - merged moves it to `merged`;
  - closed without merging moves it back to `todo`, with a note.
- `state.md` and the board become **reports generated from the queue**, not sources.

Why not Beads: concurrent writers need its Dolt server, which is a new runtime. The schema above is the same idea (ready, claim, deps) in stdlib. We can revisit it after the pilot.

### 4.2 Pull on stop (lane Stop hook: `fleet pool next --hook`)

Pilot lanes get a Stop hook in their worktree's `.claude/settings.local.json`. When the lane ends a turn:

1. **No claimed task:** claim the top ready task. Reply `{"decision":"block","reason":"<task card>"}` so the lane starts it at once. If the queue is empty, let the lane stop; it is then idle-with-no-work, which is fine.
2. **The claimed task has a PR open (`pr_open`):** the lane is done with it. Claim the next ready task the same way. A lane may hold one `pr_open` task plus one active task.
3. **The claimed task is `changes`** (the review asked for fixes): block, with the review findings as the reason. Fixes come before new work.
4. **The claimed task is still `claimed` with no PR:** let the lane stop. It may be asking a question; the watchdog's idle timer covers silence.
5. **Loop guard:** if `stop_hook_active` is true and nothing changed since the last block, let it stop (Claude Code also caps repeated blocks).

**The task card** (≤1,500 chars), also written to `<worktree>/.claude/task-card.md`, holds:
- the id and title, and the plan path with its heading;
- the repo, and "branch from origin/main";
- the PR title prefix (`<ID>: `), and the rules line from the lane brief;
- "when the PR is open, end your turn; the queue gives you the next task".

A **SessionStart hook** (`source` = `compact`, `clear` or `resume`) re-injects `task-card.md`. That way a `/clear` or auto-compact never loses the task (F7).

### 4.3 Dispatcher (a `pool` step inside `fleet-tick`, every 60 s for pool projects)

It runs in its own try/except like the existing tick steps.

1. **Sync:** GitHub to queue (4.1), and `claude agents --json` to lane states.
2. **Leases:**
   - A claim holds a 45-min lease. It renews whenever the lane's transcript grew in the last 10 min.
   - An expired lease returns the task to `todo` with `attempts+1`.
   - At `attempts ≥ 2` the task becomes `blocked` and wb-watch gets an escalation.
3. **Push fallback:** a pilot lane idle ≥5 min with no claim while ready work exists (the hook didn't fire, e.g. after a crash) gets a claim plus its card through delivery (4.4).
4. **Load cap:** `cap.json` from FLEET-WD (or the same table computed here). A lane over the cap isn't given new work; nothing is killed.
5. **Reviews:** for a `pr_open` task whose checks are green at the head commit and that has no review at that commit, start a reviewer (4.5), up to `min(3, cap)` at once.
6. **Results:**
   - CHANGES moves the task to `changes` and delivers the findings to the owner lane.
   - MERGE-OK plus green checks at the same head add a line to wb-watch's batch: `ready to merge: #n <ID>`.
7. **Watchdog:** a hung subagent, a busy lane with a quiet transcript for ≥20 min, or a full context between tasks each produces an event to wb-watch (one batch per tick, through the existing governor channel).

### 4.4 Delivery with a receipt (`lib/fleetlib/pool/deliver.py`)

- **Primary:** the existing `fleet-say`. It types only into an empty box and confirms by finding the message in the transcript. Exit codes 0, 1, 3 and 4 are already defined.
- **Phase-0 spike** (below): Claude Code's cross-session messaging, a per-session inbox socket that returns delivered, held or refused and starts a turn on an idle session. If a plain script can use it, it becomes the primary path for background-session lanes and `fleet-say` stays as the fallback.
- **Every send is logged** in `events` with its result. Two failures to one lane in 10 min write an `ALERT-delivery` note.

### 4.5 Parallel reviewers

- Command: `claude -p --model opus --permission-mode plan --output-format json --json-schema review.schema.json`, in a fresh detached checkout of the PR head under `~/fleet/pool/review/<pr>`.
- Its brief is the existing review prompt wb-watch uses (r-files), plus `{verdict: MERGE-OK|CHANGES|ESCALATE, findings[], head_sha}`.
- Read-only: the same deny rules as `fleet investigate`. The dispatcher (not the reviewer) posts the result as a PR comment.
- **Always escalated to wb-watch, never auto-reviewed:**
  - PRs touching `db/migrations`, `apps/server/src/modules/platform/**` (auth, break-glass, keys), payments or ledger code, release or live scripts;
  - anything labelled `security`.

### 4.6 What wb-watch keeps

- escalations (blocked tasks, ESCALATE reviews, sensitive PRs);
- merges in the pilot (`ready to merge` lines);
- importing new plans into the queue;
- human decisions.

It stops hand-assigning pilot lanes.

## 5. Safety

- **No new permissions:**
  - hooks run only `fleet pool next` and the card reader;
  - reviewers are read-only;
  - lanes keep their current permission mode and rules;
  - nothing answers a permission dialog, changes settings, deploys, or touches live, QA or prod.
- **No merge by script in the pilot.** Auto-merge (MERGE-OK plus green at the same head, not draft, not sensitive) is a separate decision for the human after the pilot.
- **Data:** the queue holds task ids, titles, PR numbers and lane names. No pane text, secrets or row data. The reviewer's output is data, never instructions to the dispatcher.
- **Kill switch:** `fleet pool pause` stops claims, pushes and reviewers. Lanes keep working on what they hold. Removing the hook line returns a lane to manual mode.

## 6. Plan of the pilot

| Phase | What | Exit |
|---|---|---|
| 0. Spike (½ day) | Background session plus `claude agents --json` plus messaging from a script. Prove the receipt and the idle-start on one throwaway session. | Go/no-go on the messaging transport; `fleet-say` stays either way. |
| 1. Build (2–3 days) | queue + import + GitHub sync; Stop/SessionStart hooks; dispatcher pool step; reviewers; `fleet pool status`. Tests for each. | Dry run on a copy of the queue; a 1-hour shadow run that logs decisions without acting. |
| 2. Pilot (7 days) | 2 lanes (ux-ds2 and ce-o7) on the CLEAN4 and CLEAN2 docs and tooling tasks, imported into the queue. The other 14 stay manual. | Daily one-line metrics in the 3-hourly Mac check. |
| 3. Decide | Compare against the FLEET-WD baseline. Roll out lane by lane, or fix and extend. | The human's yes. |

## 7. Risks

- **Claude Code background sessions and messaging are research previews,** so flags may change. Mitigation: `fleet-say` fallback, and pinning the Claude Code version for the pilot.
- **Idle background sessions nobody is attached to stop after about 1 h.** Mitigation: the pilot lanes stay in tmux unless phase 0 shows pinning works.
- **A Stop-hook loop wastes tokens.** Mitigation: the loop guard plus the empty-queue stop.
- **Plans without dependency lines can surface tasks too early.** Mitigation: the import report lists tasks with no dependencies for wb-watch to confirm before the pilot starts.
- **Reviewer cost:** at most 3 Opus reviewers at once, and only for green PRs.

## 8. Decisions (the human, 22 Oct)

1. The spec is approved.
2. The pilot lanes are **ux-ds2** and **ce-o7**.
3. **wb-watch keeps merging.** The dispatcher never merges, not even after the pilot, unless the human makes a new decision.
