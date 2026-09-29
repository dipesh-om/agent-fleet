# agent-fleet: design

Date: 2026-09-29 · Status: design agreed in conversation, awaiting spec review

## Purpose

Run many Claude Code sessions in parallel on one project, each building one
**track** of a plan, and keep them moving without watching them all day.

agent-fleet covers the whole path:

1. **Setup** — make a machine ready: a remote Linux server or your own laptop.
2. **Plan and launch** — turn a spec into tracks, give each track its own git
   worktree, brief and session, and start them.
3. **Govern** — a governor session notices stuck sessions, answers routine
   questions, relays real decisions to you, verifies PRs and tells you what is
   ready to merge. You talk to it from any device through Remote Control.

It grew out of running a 15-track plan by hand, where the recurring work was:
a session sitting idle for hours waiting on a subagent that had died; tracks
asking "shall I continue?"; relaying the same decision to five sessions;
trial-merging PRs before recommending them; rebasing a branch nobody was
running; and restarting everything after a usage limit.

**Success looks like:**
- from a spec to parallel sessions running in minutes, with briefs you reviewed;
- a stalled session is noticed and restarted within about 20 minutes;
- you are told "PR #n is ready to merge (checks green)" only after it was verified;
- routine questions never reach you; real decisions reach you once, plainly, with a
  small example;
- credit use stays small: nothing thinks while nothing changes;
- it comes back by itself when the machine reboots.

**Not goals:** merging (always the human), creating cloud machines (documented,
not scripted), notifications outside Claude (email, chat apps).

## Decisions

| Question | Decision |
|---|---|
| Machines | Any Linux server over SSH, plus your own Mac/Linux. GCP VM without a public IP (IAP) is a documented recipe. |
| Describing the work | One project file, `fleet.yaml`, plus a planning helper that drafts it and the briefs from a spec for you to approve. |
| Governor authority | Governs; the human merges. It restarts, nudges, answers routine questions, rebases simple branches, verifies PRs, launches waiting tracks. |
| Reaching the human | The governor's own Remote Control chat (phone notifications from the Claude app) plus a digest at fixed times (default 10:00 and 18:00). |
| Governor shape | A non-AI scheduler detects changes; one governor session thinks, only when woken. |
| Style towards the human | Short, plain, one concrete example for anything technical. |
| Name | `agent-fleet`, command `fleet`. |
| Models | Always aliases (`sonnet`, `opus`, `fable`), never pinned ids, so sessions follow the newest model after a Claude Code update. Defaults: track controllers, implementer subagents and the governor on `sonnet`; reviewer subagents and the planning session on `opus`. Overridable per project and per track. |
| Language | Python 3 (stdlib + PyYAML) and bash. MIT license. |

## Repository layout

```
agent-fleet/
├── README.md             what it is, 5-minute quickstart, small examples
├── LICENSE               MIT
├── install.sh            installs fleet onto the machine it runs on
├── bin/
│   ├── fleet             the one command
│   ├── fleet-tick        the scheduler (every 2 min and at boot)
│   └── fleet-*           supervisor, usage guard, governor helpers
├── systemd/              fleet-tick.service + .timer (Linux)
├── launchd/              the same for a Mac
├── skills/
│   ├── fleet-planner/    drafts fleet.yaml and briefs from a spec
│   └── fleet-governor/   the governor's operating manual
├── templates/            fleet.yaml and brief.md starters
├── docs/
│   ├── setup-remote.md   any SSH server; recipe: GCP VM with IAP, no public IP
│   ├── setup-local.md
│   ├── concepts.md       tracks, worktrees, briefs, governor, with small examples
│   └── specs/            this design
├── examples/demo/        a tiny 2-track project to try the whole flow
└── tests/
```

## Commands

| Command | Stage | Does |
|---|---|---|
| `fleet setup [--check]` | 1 | Prepare this machine; `--check` prints the checklist only. |
| `fleet plan <spec.md>` | 2 | Planning session drafts `fleet.yaml` and briefs for review. |
| `fleet launch [track…]` | 2 | Worktrees, per-track setup, sessions, first message. |
| `fleet status` | 2–3 | Per track: state, task progress, PR, last activity. |
| `fleet govern [--pause\|--resume]` | 3 | Start the governor (`launch` also starts it); `--pause` stops events to it, `--resume` restarts them. |
| `fleet stop / start <track>` | 2–3 | Stop or start one track's session. |
| `fleet pause / resume` | 3 | Stop all sessions and push, or bring them back. |
| `fleet push` | 3 | Push every track's work to GitHub now, sessions keep running. |
| `fleet adopt <project> <track> --session-id <uuid> --cwd <dir> --tmux-target <session:window>` | 3 | Register a session that already runs in another tmux window without starting, restarting or renaming anything; observe-only until `--live` (then events flow; `--restart` opts in to relaunch); `--remove` un-adopts. |
| `fleet investigate [--run-tests] <project> "<question>"` | 3 | One-off investigator (kind `investigator`, model `models.investigator`, default opus). Default: read-only (enforced by plan mode); not a sandbox: `--permission-mode plan` plus `--disallowedTools` for the write tools, git push, gh, fleet and tmux; not a sandbox. Both modes launch with `--setting-sources user --strict-mcp-config` (no project settings, hooks or MCP servers; user-level settings still apply). It reports in its final message between `<<<FLEET-REPORT` / `FLEET-REPORT>>>` markers and the tick writes `~/fleet/governor/reports/<date>-<slug>.md`. `--run-tests`: auto mode in a fresh throwaway clone with no remote; may run tests in a throwaway clone; asked not to edit the real repo (not enforced). The tick reports it to the governor (5-line summary) and cleans it up. At most one at a time; `--status`, `--stop`. |
| `fleet set-model <track> <controller\|reviewer\|subagents> <alias>` | 3 | Edit that track's model in `fleet.yaml` and restart the track (same conversation). Aliases only. |

```console
$ fleet setup                     # once per machine
$ fleet plan docs/spec.md         # Claude drafts fleet.yaml + 3 briefs; you edit
$ fleet launch                    # api and types start; ui waits for api to merge
$ fleet status
  track  state     tasks  PR   last
  api    coding    4/9    #12  2m ago
  types  finished  6/6    #13  1h ago   ← governor: "#13 ready to merge"
  ui     waiting   -      -    after: api
```

## Stage 1: setup

**Install** on the machine that will run the agents:

```console
$ git clone https://github.com/<owner>/agent-fleet && cd agent-fleet && ./install.sh
```

`install.sh` copies `bin/*` to `~/.local/bin` and `skills/*` to `~/.claude/skills`.
Nothing runs until `fleet setup`.

**`fleet setup`** is idempotent, explains each step, and asks before anything that
needs `sudo` or downloads software:

| Step | Linux (Ubuntu/Debian) | Mac |
|---|---|---|
| git, tmux, gh, python3, PyYAML | `apt` (asks) | `brew` / `pip` (asks) |
| Claude Code | if missing, shows the official install command and runs it on a yes | same |
| Claude login | checks `claude auth status`; if logged out, tells the user to run `claude` then `/login`. fleet never reads or handles credentials. | same |
| GitHub login | checks `gh auth status`; if not, tells the user to run `gh auth login` | same |
| Always-on scheduler | `fleet-tick.timer` (systemd user unit, `OnBootSec=60s`, every 2 min) and `loginctl enable-linger` (asks for sudo) | launchd agent; docs note it stops while the laptop sleeps |
| Config | `~/.config/fleet/config.yaml` (see below) | same |

Checklist output (`fleet setup --check`):

```
✓ claude 2.1.x, logged in        ✓ gh logged in (repo scope)
✓ tmux, git, python3, PyYAML     ✓ fleet-tick.timer active, lingering on
! Remote Control: enable it for your org at claude.ai/admin-settings/claude-code
```

**`~/.config/fleet/config.yaml`**:

```yaml
timezone: UTC            # used for digest times
digest: ["10:00", "18:00"]
usage: { warn: 80, pause: 95 }
models: { controller: sonnet, subagents: sonnet, reviewer: opus, governor: sonnet, planner: opus }
effort: { governor: medium }   # low|medium|high|xhigh|max; unset = Claude Code's default. Never max by default.
compactAt: 50            # CLAUDE_AUTOCOMPACT_PCT_OVERRIDE for every session
projects: ~/fleet        # one folder per project, each with fleet.yaml
```

**Remote servers** are covered by `docs/setup-remote.md`, not a script:
- Any SSH server: key-only SSH, one user, then the install above.
- Recipe: GCP VM with no public IP reached through IAP (firewall from
  35.235.240.0/20 on tcp:22, OS Login). Known traps: gcloud needs Python ≥ 3.10;
  `localhost` resolving to `::1` breaks tunnels, so pin `127.0.0.1`; for many
  forwarded ports, tunnel port 22 once and use `ssh -L` over it instead of one
  IAP tunnel per port.
- Phone access: Remote Control, the org-level toggle, Trusted Devices.

Setup does not create cloud machines or install a project's own stack; per-track
`setup:` commands (stage 2) handle databases and the like.

## Stage 2: plan and launch

### Models

Roles: `controller` (a track's main session), `subagents` (implementers), `reviewer` (the review
subagents), `governor`, `planner`. Resolution, most specific first: the track's own key (`model`
for the controller, `reviewer` for the reviewer) → project `defaults.models` →
`~/.config/fleet/config.yaml`.
fleet passes them as `--model <alias>` for a session, `CLAUDE_CODE_SUBAGENT_MODEL` for its
subagents, and `--effort <level>` when `effort.<role>` is set. Aliases are never expanded to ids. Effort is never defaulted to `max`: the only default is
`governor: medium`, everything else stays at Claude Code's default. Higher is not always better —
on a merge-ready coding benchmark Sonnet 5.5 scored lower at `max` than one level below because
it over-reviewed beyond the task — so raise effort per role only when there is evidence.
Effort values are limited to `low|medium|high|xhigh|max`; config, `defaults.effort` and a
track's `effort` may set them. The reviewer is
not a session: the brief tells the track controller to dispatch implementer subagents with no
model override (they take `CLAUDE_CODE_SUBAGENT_MODEL`) and reviewer subagents with
`model: <reviewer>`.

### Where project files live

`~/fleet/<project>/fleet.yaml` and `~/fleet/<project>/briefs/*.md`, outside the code
repository so they never appear as untracked files in any worktree.

### `fleet.yaml`

```yaml
repo: ~/work/myapp
base: v3                              # branch tracks start from and merge into
checks: [npm run typecheck, npm run lint, npm test]
mergeOrder: [api, types, ui]
forbidden: ["the production database", "apps/*/.env*"]
defaults: { mode: auto, models: { controller: sonnet, subagents: sonnet, reviewer: opus }, compactAt: 50 }
tracks:
  api:
    branch: v3-api
    brief: briefs/api.md
    stopAfter: "Task 6"
    setup: ./scripts/track-db.sh up   # optional; runs in the worktree before start
  types: { branch: v3-types, brief: briefs/types.md }
  ui:    { branch: v3-ui, brief: briefs/ui.md, after: [api], model: opus }  # a hard track's controller on opus
```

- `checks` are the commands a PR must pass; copy them from the plan's own
  checkpoint list.
- `after` lists tracks that must be merged into `base` before this one starts.
- `setup` gets `FLEET_TRACK` and `FLEET_PORT_OFFSET` (0, 100, 200…) so each track can
  run its own database on its own ports.
- `forbidden` is free text the briefs and governor treat as off limits.
- `defaults.effort` (roles `controller`, `governor`, `planner`) and a track's `effort` (its controller) set effort levels; a track's `subagents` sets its implementer model.
- `defaults.models` overrides the config's `controller` and `subagents` for this project; a track's `model` overrides its controller and its `reviewer` its reviewer subagents. Values are aliases.

### `fleet plan <spec.md>`

Opens an interactive planning session (`models.planner`, default `opus`) with the `fleet-planner`
skill. It:
1. reads the spec and any plan documents it references;
2. proposes tracks that can run in parallel without editing the same files, their
   `after` dependencies and a merge order, and asks the human before writing;
3. writes `fleet.yaml` and one brief per track from `templates/brief.md`;
4. stops. Nothing launches until `fleet launch`.

### Brief template

Every brief covers:
- what the track builds, the files it owns, what to read first;
- scope and stop point;
- how to work: test first per task, one implementer and one reviewer subagent per
  task (implementers with no model override, reviewers with `model: <reviewer>`, filled in
  from the resolved models), one conventional commit per task, a ledger line in the plan;
- rules: never edit other tracks' files, the `forbidden` list or secrets; never merge;
- on finishing: push and open a draft PR whose body lists tasks, commits and test
  results;
- when unsure: end the message with one clear question (the governor detects it).

### `fleet launch [track…]`

For each named track (default: all) whose `after` tracks are merged:
1. create the worktree `<repo>/.claude/worktrees/<track>` on `branch` off `base`, or
   reuse an existing one;
2. run `setup` if given;
3. register it with the supervisor (mode, Remote Control name = track, env
   `CLAUDE_CODE_SUBAGENT_MODEL` and `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE`) and start it;
4. send the first message: `Read and follow your brief: ~/fleet/myapp/briefs/api.md`;
5. record the session id and pin it, so restarts resume that exact conversation
   (interactive `--continue` ignores conversations started headless).

Tracks whose `after` tracks are not merged show as `waiting`; the governor launches
them later. Re-running `fleet launch` skips tracks already running. It also starts
the governor if it is not running.

## Stage 3: govern

### Architecture

```
fleet-tick.timer (boot + every 2 min)
        │
        ▼
fleet-tick (script, no credits)
  1. supervisor sync     keep every registered session alive (tracks + governor)
  2. usage guard         pause and push at the pause threshold (every 10 min)
  3. detectors           sessions, subagents, GitHub, clock — per project
  4. events → governor   one batched message per tick, only when something changed
        │
        ▼
governor session (Claude, Sonnet, auto mode, Remote Control "governor")
  reads events and the human's messages · uses fleet-* helpers · keeps state.md
        │
        ├─► track sessions (fleet-say)
        └─► the human (its chat, digests)
```

### Detection (`fleet-tick`)

Steps 1–2 run first and independently, so a detector failure never stops restarts
or the usage guard. Each check is wrapped separately.

| Check | Source | Event when |
|---|---|---|
| Restarts | supervisor sync output | a session was (re)created |
| Usage | `claude -p /usage` every 10 min (local, no credits, no credential access) | ≥ `usage.warn`; after a pause at `usage.pause` |
| Session activity | mtime of the session transcript and newest subagent transcript; tmux pane text | **stalled**: idle ≥ 20 min and last message says it waits on an agent that is not running · **hung**: busy but no transcript write ≥ 30 min · **dead subagent**: listed as running, transcript silent ≥ 30 min · **asking**: idle ≥ 2 min and the last assistant message is a question · **finished**: idle and last message reports done/stopped |
| Limit message | pane shows the CLI's "You've hit your … limit" | always (also triggers the usage guard) |
| GitHub | one `gh pr list --json` per project per tick, diffed with the last snapshot | opened, draft→ready, new commits, mergeable↔conflicting, merged |
| Clock | `timezone`, `digest` | digest times |
| Quality | per track, last 7 days: plan-ledger lines marked `review: fixes` (dated by the commit they name) plus `fleet-verify` failures on its PR (`~/.local/state/fleet/verify.jsonl`) | count ≥ 3, at most once per track per 7 days: `quality: 3 reviews needed fixes and 1 PR check failed this week; suggest tracks.ui.model: opus (controller) or tracks.ui.reviewer: opus` |

Rules:
- **Once per condition** until it clears; remembered in
  `~/.local/state/fleet/tick.json`.
- **Batched**: one message per tick:
  ```
  [event 23:42] 3 changes
  - myapp/types: PR #13 draft→ready, mergeable
  - myapp/api: stalled 45m ("waiting on Task 5 agent"; agent log silent since 21:55)
  - myapp/ui: asking: "api is merged but its client isn't exported — stub it or wait?"
  ```
- **One line**: the terminal UI submits on Enter, so the batch is typed as ONE line, the header followed by the entries joined with ` / ` (the multi-line layout above is how it reads, not how it is typed).
- **Never typed over the governor**: if its pane is busy, events wait (pending in
  `tick.json`). The human's own messages are unaffected.
- **Caps**: ≤ 30 events per hour; ≤ 2 nudges per session per hour.
- **Quiet**: `fleet govern --pause` stops step 4 only; steps 1–2 keep running; events keep accumulating (capped). `fleet govern --resume` undoes it. The flag is a marker file the tick re-checks right before delivering, so it cannot be lost to a running tick.

### Governor helpers

| Helper | Does |
|---|---|
| `fleet status [track]` | state, trimmed last message, ledger progress, PR |
| `fleet-say <track> "<msg>"` | type a message into a session, prefixed `[from <sender>] ` (pane's session or `shell`; best effort) and refused when a track pane addresses the governor; track sessions run with `--disallowedTools 'Bash(tmux:*),Bash(fleet-say:*),Bash(fleet:*)'`; an unsent draft in its input box is cleared and quoted in the message so it is not lost. Delivery is confirmed: the message text must appear in the target session's transcript within about 30 seconds; if not, it retries once (sending Escape first only when the pane shows a known dialog), and if it still has not arrived it exits non-zero with `not delivered` so the caller (the governor) reports failure instead of assuming success |
| `fleet-verify <pr>` | throwaway worktree off `base`; merge the PR; run `checks`; list changed files; secret-pattern scan; remove the worktree; pass/fail per step |
| `fleet-verify <pr>` also has a `process` step | reads the track's transcripts for actions Claude's safety checks refused: `✓ process — 0 refusals`, `✓ process — 2 refusals, none done anyway`, `✓ process — no transcript to check`, or `✗ process — 1 refused action done anyway: Edit src/a.py` plus a `hold:` line saying the PR is not to be called ready until the human is asked. The governor never calls a PR ready while the hold line shows, and a process failure goes to the human, never to the track |
| `fleet-verify --together [<pr> ...] [--project P]` | merges two or more track PRs in `mergeOrder` in one throwaway worktree (nothing pushed, nothing recorded per track): `✓ merged #7 (api)`, or `✗ #8 (ui) conflicts with the merge so far in: a, b` (stops there); then `✓ no duplicate definitions` or `✗ duplicate: table users created by #7 (db/001.sql) and #8 (db/007.sql)`, the check lines and `✓ cleanup`. Fewer than two PRs prints `nothing to combine`. The governor runs it before recommending any of several ready PRs; it never merges |
| `fleet-rebase <branch>` | only branches with no running session; rebase onto `base`; resolve conflicts that are only in a shared notes file by keeping both sides; any other conflict aborts and names the owning track; runs `checks` before `push --force-with-lease` |

### Event → action (the `fleet-governor` skill)

| Event | Action |
|---|---|
| stalled / hung / dead subagent | Tell the session what is wrong and to redo the in-flight task (tests first, then review). Second time: nudge again. Third: tell the human. |
| asking, routine | Answer from the track's brief and plan ("brief says stop after Task 6: open the PR"); log it. |
| asking, real decision | Relay to the human with a small example; pass the answer to every affected session. Real = interface change, product choice, anything the plan leaves open, or an explicit request for the human. |
| PR ready / updated | `fleet-verify`. Green and next in `mergeOrder` → "#n ready to merge" with the `gh pr merge` command. Otherwise tell the track what failed. |
| merged | Tell other live tracks `base` moved (rebase at the next safe point, keep every notes section); `fleet launch` any track whose `after` is now satisfied. |
| usage warning / pause | Tell the human; after a pause, what was pushed and how to resume. |
| quality | One message to the human with a small example ("Track ui: 3 reviews needed fixes and 1 PR check failed this week; suggest tracks.ui.model: opus (controller) or tracks.ui.reviewer: opus"). Only if the human says yes in chat: `fleet set-model <track> <role> <alias>`. Never changes a model on its own. |
| digest | 5–10 lines: merged, in progress (task counts), stuck, waiting on the human. |
| the human's message | Answer, act within authority, relay to tracks. |

### Standing rules, decisions and options

**Authority config.** `authority: { ask_before: [rebase, launch, restart, set_model], may_merge: false }` is the default in
`~/.config/fleet/config.yaml`; a project overrides it in `defaults.authority`. Actions: rebase, launch, restart, set_model, stop, push.
`may_merge` exists for future use and stays false: the governor never merges, whatever it says.

**Standing rules.** `state.md` starts with `## Human rules (read first)`: the config lines, then a `Standing rules from chat` list.
The config lines sit between `<!-- fleet:rules -->` and `<!-- /fleet:rules -->` (written by code; the governor never edits them) and chat rules go below them. The governor rereads it first at every start and after compaction, removes rules whose expiry has passed and follows it.
When the human says "check with me before X", "never do Y" or "you may do Z tonight" it records the rule (with `until 2026-10-01 07:00`
style expiry when given). A rule can only make the governor more careful, or allow something `ask_before` would ask about; a rule
can never lift the Never allowed list below.

**Options.** A real decision goes to the human as options (A, B, C): 2 or 3, one line of tradeoff each, the governor's pick and why. One letter
answers it (case-insensitive, `A please` works). The governor relays the answer to every affected track (`fleet-say --no-cap`) and logs it.

**Queue.** Several waiting decisions live in an ordered `## Waiting on you` list in `state.md` (earlier `mergeOrder` first, then how many tracks
each blocks), are sent as ONE message or in the digest, and are numbered so the human can answer `1A 2B`.

### Never allowed

- merging into, or force-pushing, `base` or `main`;
- changing interface documents or `mergeOrder`, or deciding product questions;
- anything on a project's `forbidden` list; reading credential files;
- deleting branches or worktrees it did not create;
- writing a track's code (it steers; tracks build);
- changing any model or effort setting without the human's yes in chat (it may only suggest);
- accepting, dismissing or changing a Claude Code settings or data-scanning dialog (it tells the human; only Escape on a known dialog inside fleet-say's single retry is allowed);
- running `fleet-trust` or editing `~/.claude.json` (trusting a repo is the human's decision: it tells the human);
- working around an action Claude's safety checks refused: it tells the human.

Standing rules never lift this list.

### Style towards the human

Short and plain. Anything technical gets one concrete example, e.g. "link values:
reading gives `{ id, title }`, writing takes just the id."

### Memory

`~/fleet/governor/state.md`, up to about 150 lines, rewritten after anything
important: per project what is merged, what merges next, each track's progress and
current step, what waits on the human, nudges used. Older history goes to
`~/fleet/governor/log/`. Read first on every start and after compaction.

## Cost

- Governor on Sonnet, compacting at `compactAt`.
- No governor turn without an event or a human message; events are one line per change.
- `fleet-verify` runs checks as scripts, not agents.
- Sonnet costs about half of Opus per token and writes code as well as Opus, so tracks,
  their implementer subagents and the governor default to it; judging whether a change is
  merge-ready without revision is where Opus is clearly stronger, so the reviewer is the one
  role worth the Opus price. Planning a whole project is a one-off,
  where Opus pays for itself. A project can move a hard track's controller to `opus`.
- Expected governor load on a busy day: 20–40 short turns plus the digests.

## Failure handling

| Failure | Handling |
|---|---|
| Governor dies | Registered like a track with a pinned session; restarted next tick; rereads `state.md`. |
| Machine reboots | Timer starts at boot; the first tick starts every enabled session. |
| Detector error | Logged; safety steps already ran; retried next tick. |
| GitHub unavailable | GitHub check skipped that tick; no events invented. |
| Over-nudging | Caps in `fleet-tick`. |
| Usage limit | Usage guard stops sessions and pushes each branch (fast-forward only) plus uncommitted work to `<branch>-wip-snap` through a temporary index; files with secret-looking names or added lines that match a secret pattern are left out and logged by path. |

## Testing

- Detector unit tests on captured fixtures: a stalled pane (waiting on a dead agent),
  an asking pane, a busy pane, the limit message, `/usage` output; "fires once" and
  batching.
- `fleet.yaml` parsing, `after` ordering, idempotent `launch`.
- `fleet-verify` on a clean branch (passes) and a deliberately broken one (fails).
- `fleet-say` in a scratch tmux window, with and without an unsent draft.
- A **leak check** in CI that fails on company names, domains, email addresses, IP
  addresses or key-like strings, so the public repo stays clean.
- Quality signal: counting from a fixture ledger, the once-per-7-days rule; `fleet set-model` editing `fleet.yaml` and rejecting non-alias values; no default effort is `max`.
- `fleet-tick --dry-run` prints events instead of sending them.
- GitHub Actions runs the tests and the leak check on every push.

## Demo

`examples/demo/`: a small library with a two-task spec that plans into two tracks,
one `after` the other. The README walks through `plan → launch → govern → merge →
the waiting track starts` with real screens.

## Rollout

1. Build in the private repo; tests and leak check green.
2. Move the author's own server from its private scripts to agent-fleet (dry-run the
   tick next to the old timers, then switch timers); watch real events for a day.
3. Finish the demo and README.
4. The owner makes the repository public.
