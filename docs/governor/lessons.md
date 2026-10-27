# Governor lessons

A dated log from running a pool of about 16 Claude Code lanes on one shared box. Each entry is an incident, the rule it produced, and where that rule is automated. **Status:**
- **auto** means done by a script or hook in agent-fleet;
- **board** means only reported, by the fleet board;
- **manual** means the LLM governor or the human does it;
- **todo** means it should become auto, with the task that will do it.

The rules themselves live in [playbook.md](playbook.md). Add new lessons at the top.

| date | what happened | rule | status |
|---|---|---|---|
| 25 Oct | the master status page was 3 days stale, and the board mis-mapped plans: two plans got the same short prefix and overwrote each other's rows, ids with a lowercase letter (C1b) or a non-T series (C2-M1) and tasks listed in tables were dropped, so migration showed 0% while in progress | the master page carries an 'as of' time and is refreshed at least daily by the coordinator check; every plan declares its task-id prefix; the board parser reads every id form a plan uses (headings, 'Tasks A, B', table rows, ranges) and a plan whose PRs exist but whose rows show none linked is an alert | board (parser fixed); manual (daily refresh in the fleet check); todo: board alert on PRs with ids that match no row |
| 24 Oct | the coordinator read refusals from its own safety check as the human's "no" and idled ~6 h "waiting on you"; its PR survey covered only the platform repo, so 10 green workspace PRs sat unmerged for 30 h while 49 lanes were idle | a safety-check refusal is not a human "no": record, narrow once, then needs-human with the command; "waiting on the human" older than 30 min tops the pending list, alert at 2 h; the PR survey covers every fleet repo; green PR unreviewed > 4 h alerts | manual (relayed human decision); todo: governor alert on stale "waiting on human" and on unreviewed green PRs across repos |
| 23 Oct | a generator built a whole workspace as drafts and stopped at "a person publishes"; nobody was that person, so for 3 days nothing reached live and no board row showed it | a step that says "a person does X" names the person and gets a board row; builds of user-facing screens wait on a recorded human approval (a gate command the coordinator runs before assigning) | manual; board (screens gate section); gate command in the workspace repo |
| 23 Oct | the board read plans from one repo only, so plans in a second repo had no rows | the board reads every repo the fleet works in, plans included | board |
| 23 Oct | two runners added to cut CI queues weren't in the CI port-base map; both used the default base, their test stacks collided ('port is already allocated'), and about 10 PRs went red | adding a runner includes its port base in every workflow map; an unknown runner fails loudly; check the first jobs on a new runner | manual; fixed in the platform CI (HYG-CI-PORTS) |
| 23 Oct | the same ~7 integration files and 3 e2e tests failed on unrelated PRs; PRs sat open 24–47 h; the full suite never ran on main | fix or quarantine (owner, expiry ≤48 h) shared failures centrally; run the suite on main; failures only in the known list count as green for review | manual; todo: HYG-INT-3, HYG-E2E-1, HYG-MAIN-CI |
| 23 Oct | a lane's tools read config from another lane's working copy (the old workspace id); two blocks and a needless mint attempt; the key already existed | every lane gets its own clone or worktree; check stored credentials before minting | manual; todo: per-lane clone in launch |
| 23 Oct | one wall-clock-budget test (`test_say` restore budget) failed on a busy runner; a single runner queued 12 runs, half of them push and PR duplicates | tests use a fake clock, never wall-clock speed; cancel queued duplicate push runs; one run per change | manual (cancel); todo: FLEET-CI-2 fake clock, FLEET-CI-3 |
| 23 Oct | 2 more workflow-builder runners (4 → 6) went straight to busy: jobs had been queueing 17–38 min | add runners when all are busy >⅓ of the time and memory allows | manual (sudo script) |
| 23 Oct | idle time by reason (11.5 h): finished-not-reassigned 45%, context_full 23%, CI 22%, review 11% | measure idle minutes per reason; reassign within 15 min; act on context_full | board; FLEET-POOL (no_work), manual (/clear) |
| 23 Oct | finished lanes showed as `unknown` because their branch's PR had merged | no open PR and the last task finished means `no_work` | board |
| 23 Oct | agent-fleet CI ran every push twice (push + pull_request: 42 + 28 runs a day) on one runner | one run per change; cancel superseded PR runs | auto (FLEET-CI-3, af#14) |
| 23 Oct | ~60 workflow-builder CI runs a day cancelled mid-way by new pushes | push once per task, plus once per review round | manual (lane rule) |
| 23 Oct | an orphaned dev server (parent systemd, no port) leaked to 77 GB over 9 days; swap full, CPU saturated | reap orphans after 6 h; per-lane RAM/CPU reporting; box memory guard | board; FLEET-WD-2 todo; PQ-LEAK-1 |
| 23 Oct | live showed no leak (light traffic), but load-driven leaks can appear later | per-process memory alerts on live servers | auto (cloud monitoring) |
| 22 Oct | a delete script read config from a shared clone with the wrong id; the classifier blocked the lane's edit | scripts take the config path as an argument; one-off edits are done, run and reverted by the coordinator in one step | manual |
| 22 Oct | a note from the governor to the coordinator sat unread for 4 h | the coordinator's check lists notes addressed to it at the top | auto (coordinator check) |
| 22 Oct | a stray `git merge` landed in the checkout the build queue runs from; that queue's code had never been pushed | never work in a live tool checkout; every tool the fleet runs lives on a remote branch | manual; FLEET-HEAVY (af#13) |
| 22 Oct | CI for a private-repo checkout failed with "could not read Username" | Basic auth `x-access-token:<token>` over HTTPS, not Bearer | fixed in the workspace repo |
| 22 Oct | a repo's CI failed at job start with no log: the runner variable was never set there | every repo needs the runner switch plus a runner | manual check; todo: coordinator check verifies per repo |
| 22 Oct | agent-fleet tests failed only between 10:00 and 11:00 UTC (a digest hour in the default config) | tests must not depend on the time of day | auto once FLEET-CI-2 merges |
| 22 Oct | the coordinator's 3-hourly check sat on a permission prompt for 36 h and blocked every later run, so a release handover was missed | every scheduled run has timeouts, skips denied steps and finishes in 15 min | auto (coordinator check) |
| 22 Oct | the live release needed 2 retries and had 18 min of downtime: role grants differed between box and live, verify wasn't the last safe point, gcloud as a snap refused a non-/home user, a missing env value | read-only preflight plus a dry restore before any drop; rehearse with live's role layout | todo (CLEAN2-T4b) |
| 22 Oct | the human's pending items were spread across chat, the status file and needs-human | one pending list from three sources, in fixed formats | board |
| 22 Oct | "permission" items were really merge conflicts or a missing CI variable | check before asking the human | manual |
| 22 Oct | the board's plan totals were 35 tasks short: plans had moved to a new folder | read every plan directory; totals must match the plan files | board |
| 21–22 Oct | 4 messages typed but never sent (Enter didn't land) | confirm delivery; press Enter for undelivered text | board; FLEET-WD |
| 21–22 Oct | lanes idle for hours: no pull model, a stale backlog, the cap never raised again, a merge freeze that blocked new work | pull from a queue (Stop hook); compute the cap; a freeze holds merges, not work | FLEET-POOL, FLEET-WD |
| 21 Oct | a whole plan (seed tiers) was lost for 5 days | every plan task gets a queue row from the plan file | board; FLEET-POOL importer |
