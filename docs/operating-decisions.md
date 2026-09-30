# Operating decisions

Decisions taken while running a real fleet: about 20 Claude Code sessions (one per track, plus parallel parts of
the longest tracks) building a multi-wave web platform on one 16-vCPU / 64 GB Linux box, governed by one
coordinator session. Each row records what was decided, by whom, and why. Rows are dated and never rewritten;
a later row supersedes an earlier one.

"Human" means the person who owns the project. "Coordinator" means the governing Claude session.

## Authority and messages

| Date | Decision | Why |
| --- | --- | --- |
| 2026-09-29 | Never speak for the human. Coordinator instructions start with "From the coordinator (Claude):". Only what the human actually decided is relayed as "Human decision (relayed by the coordinator):", worded as they decided it. | Sessions cannot tell the coordinator from the human, so the label carries the human's authority. An early run prefixed everything as the human's words, including the coordinator's own calls. |
| 2026-09-29 | Tracks never merge. The coordinator merges a PR only when it is verified and no human decision is pending on it; anything outside the rules goes to the human. | The human first withdrew, then re-granted merge rights. Verified, decision-free merges keep the fleet moving without the human in the loop for routine work. |
| 2026-09-30 | Tracks carry out coordinator instructions without asking for confirmation. | Sessions that asked "shall I proceed?" sat idle until the next watch cycle. |
| 2026-09-30 | Long messages (over ~480 characters) go into a file inside the session's worktree (`.claude/inbox/<stamp>.md`). The session gets a short typed pointer to it, and the brief says inbox files come from the coordinator. | Long typed text collapses into "[Pasted text]", and careful agents rightly treat pasted content as untrusted. One track ignored an instruction for this reason. |
| 2026-09-30 | Every delivery is confirmed in the session transcript, matched on the start of the message and cut at the first quote character. | Typed messages can be dropped or mangled. Quotes broke the match. |
| 2026-09-29 | A safety refusal (a classifier denial or a permission dialog) is never worked around. The coordinator writes a script the human runs, or asks. Settings dialogs are declined, never accepted on the human's behalf. | Their options change the human's settings, and refusals exist for a reason. Both production-database access and stopping live services were refused, and the human ran those steps. |

## Briefs and kickoff

| Date | Decision | Why |
| --- | --- | --- |
| 2026-09-29 | Every brief says: after each task, report briefly and continue to the next task in the same turn; stop only to ask one clear question or when the plan is done. | "Report after task X" made every session end its turn and sit idle. |
| 2026-09-29 | Briefs and reference files live inside the worktree (`.claude/`, git-ignored), never in a shared folder. | Reading outside the working directory raises a permission dialog that blocks the session. |
| 2026-09-29 | Start a fresh session per wave (a pinned session id) instead of resuming a huge transcript. | Context above ~150k tokens was most of the spend. |

## Merging and cross-track work

| Date | Decision | Why |
| --- | --- | --- |
| 2026-09-29 | "Verified" means a trial merge into a throwaway worktree, then typecheck, lint, build, test catalog and unit tests green, plus the track's own integration and database test counts reported in the PR. The same check runs against a parent branch when a part PRs into its track. | A PR that is green on its own branch can still break the target. |
| 2026-09-30 | Merge any ready track whose dependencies are merged, even ahead of the planned order. Later tracks re-merge the target branch. | Waiting for plan order left finished work idle for hours. |
| 2026-09-29 | A track that needs a change in another track's files makes it, lists the lines in its PR, and the owning track confirms through a fresh review session that posts "APPROVE" or "CHANGES NEEDED". | Owners know their invariants. A fresh session keeps the review independent of the owner's working context. |
| 2026-09-30 | Lines that only record a decision in another track's docs need no owner confirmation. Code and design edits still do. | Confirmation for pure record-keeping added delay without catching anything. |
| 2026-09-30 | Every human decision goes into a dated decisions log in the repository, via small docs PRs, and later into the architecture docs. | Decisions made in chat are lost when a session ends or is compacted. |

## Parallelism

| Date | Decision | Why |
| --- | --- | --- |
| 2026-09-30 | Split the longest tracks into parallel parts: each part has its own worktree, branch, brief and session, and PRs into its track's branch (or the target when the part is independent). The coordinator merges part PRs, and the track session merges them in. | Throughput. The longest tracks set the finish date. |
| 2026-09-30 | Each track or part runs its own database stack on its own port block; the live environment's ports are never used. A track may reset or re-migrate only its OWN stack. | One agent reset a shared database and broke the live environment's login. |
| 2026-09-30 | New stacks get their signing keys before the first start; stacks already running without them are restarted. | Missing keys failed auth tests in a way that looked like code bugs. |
| 2026-09-30 | Heavy test suites go through a box-wide queue with two slots. Add a slot only while load stays below the core count. | Parallel full suites ran the box out of memory and killed sessions. |
| 2026-09-30 | Retire finished tracks promptly: close the session, stop its stack, prune merged worktrees and caches. Watch memory, load and disk. | Idle stacks held about 20 GB, and worktrees (about 1.4 GB each with dependencies) filled the disk. The box was resized from 32 to 64 GB and the disk grown online. |

## Cost

| Date | Decision | Why |
| --- | --- | --- |
| 2026-09-29 | Sonnet everywhere by alias (controllers and subagents), pinned per session so no controller drifts to Opus. Opus is used for the planner and one designated high-risk track. | A 24-hour profile showed 62% of spend in calls above 150k context, 50% on Opus, and 15–20% on stray Opus controllers. |
| 2026-09-30 | Opus reviews only high-risk tasks (access control, tenancy, row-level security, auth, secrets, storage policies, SQL migrations), plus one final whole-PR review. Sonnet reviews routine tasks and fix re-reviews. No review is ever skipped. | Most of the review spend went on routine tasks where Sonnet found the same issues. |
| 2026-09-30 | Auto-compact earlier (20%), and give a controller a fresh session when its context passes ~200k, but only when it is clean, pushed and idle. | Context size drives cost more than anything else. |
| 2026-09-30 | Run until the weekly limit reaches 99%, spending the last budget on the tracks with the most work left. At the threshold, pause every session after pushing its branch and snapshotting uncommitted work to `<branch>-wip-snap`. A timer resumes and re-nudges the listed tracks once every limit is below 98%. | Unused weekly budget is wasted. Snapshots make a pause lossless. |

## Scope

| Date | Decision | Why |
| --- | --- | --- |
| 2026-09-30 | To reach a usable app sooner, defer work that no feature depends on (stress and scale data, architecture docs, automated end-to-end suites) until the human has tried the app. Keep the demo seed, and keep the final security review before real users. | Without seed data a first check faces an empty app. Deferred items only verify or document. |
| 2026-09-30 | Put a new cross-cutting subsystem (for example a rules engine) through its own spec, reviewed by the human, before any track builds it. Tracks already running get only small, additive "asks" (use the shared evaluator, use the shared schema) so they can integrate later. | Changing shared semantics mid-wave churns every running track. |

## Not in agent-fleet yet

These practices were run by hand-written scripts during the build and are candidates for the tool:

- inbox files for long messages, with a typed pointer;
- the "continue to the next task in the same turn" rule in the brief template;
- owner confirmation of cross-track edits by a fresh review session;
- a decisions log the governor appends to;
- a box-wide test queue with slots;
- rotating a controller to a fresh session above a context threshold;
- parallel parts of one track, with their own stacks and port blocks;
- memory, load and disk checks, and retiring finished tracks' stacks;
- a weekly-limit threshold with lossless pause (WIP snapshots) and automatic resume.

## Planned: resource governance (not started)

Noted on 2026-09-30 at the human's request, to be designed later with its own spec. The fleet should govern the
box's CPU, memory and storage itself instead of relying on the coordinator noticing trouble:

- **Watch:** alert on low available memory, load above the core count (5-minute average, so short spikes don't
  trigger it) and disk above ~85%, once per change of state.
- **Admission:** start a new track, parallel part or heavy test run only when there is headroom. Scale the test
  queue's slots to load and memory.
- **Budgets:** per-track limits for database stacks and processes, and lean test stacks (no log or analytics
  containers when tests do not use them).
- **Retirement:** when a track's PR merges, close its session, stop its stack, prune its worktree and caches.
- **Safe actions:** do these through commands the human has pre-approved, so a safety refusal never leaves the
  box full while a script waits for the human.

Incidents behind it: out-of-memory kills of running sessions on a 32 GB box, a full 96 GB disk (worktrees with
dependencies plus stacks), load at 2.6× the core count, and about 20 GB held by stacks of finished tracks.
