# Pool mode

## The agent-fleet board

The pool has its own live board, separate from fleet-board. The two never write to each other's repo.

| | fleet-board | agent-fleet board |
|---|---|---|
| Repo | `example-org/fleet-board` | `example-org/agent-fleet-board` (private) |
| Shows | The whole fleet | The pool only: lanes, queue, leases, deliveries, reviews, events, pilot metrics, dispatcher health |
| Built by | `board-sync` and `board-publish` | `fleet-pool board`, from `queue.db` and `claude agents --json` |

`README.md` has the sections Dispatcher, Lanes, Queue, Reviews, Events, Pilot and Chart. `queue.csv` and `series.csv` sit next to it. Only counts, ids, lane names, times and task titles (cut to 60 characters) are published. No pane text, no message text, and no event detail beyond a delivery result code. CSV cells that start with `=`, `+`, `-` or `@` get a leading `'` so a spreadsheet never evaluates them.

Config keys (`pool.yaml`): `board_repo` (required, no default; e.g. `example-org/agent-fleet-board`) and `board_clone` (default `~/fleet/pool/board`). The Mac session creates the GitHub repo; lanes never do.

Commands:

- `fleet-pool board --dry-run` prints the README and writes nothing.
- `fleet-pool board` publishes now and prints `pushed`, `unchanged` or `push failed: <why>`.

### Safety

- `board_repo` must name a repository called exactly `agent-fleet-board`: either the shorthand `example-org/agent-fleet-board`, or a URL or local path whose repo name is `agent-fleet-board`. Anything else, including `example-org/fleet-board`, is refused before git runs.
- An existing `board_clone` whose `origin` is not such a repo is refused too.
- Publishing is a plain `git push` of one new commit on top of the clone's history, after a fetch and a fast-forward. It never force-pushes or rewrites history. **This deliberately differs from the plan's "force-push ONE commit"**: the board keeps its history, and a diverged remote is reported as `push failed`, not overwritten.
- The guard also checks the clone's own config, not just `board_repo`. `git remote get-url --push --all origin` and `git ls-remote --get-url origin` must each give exactly one URL, there must be no `pushurl`, and it must equal `board_repo` (local paths compared by `realpath`, so a symlink to fleet-board is refused). The push goes to that explicit URL, so `insteadOf` rewrites cannot redirect it. `GIT_*` environment variables are stripped from every git call.
- Git is bounded: 25 s per call, `GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=10"`, and a 60 s budget for one publish. A failed or timed-out publish backs off for 5 minutes. A clone with any `url.*.insteadOf` rule is refused.
- A new commit is made only when `README.md` or `queue.csv` changed (ignoring the `Updated` line), or 15 minutes have passed since the last publish, so the Mac fleet check ("agent-fleet board stale" when `Updated` is over 20 minutes old) does not fire on a quiet pool. `unchanged` never hides an unpushed local commit. README and CSVs are written without following symlinks.

### Shadow mode

**The board repo MUST be private.** Every publish, also in shadow and while paused, pushes task titles (cut to 60 characters) and lane names to it. The README header carries a one-line reminder. The code makes no network call to check the repo's visibility.

In shadow the tick works on a snapshot of the queue and the board follows part A's inert rule. `tick_step(db, cfg, now, shadow=True, states=...)` renders from the tick's snapshot db (the real queue is never opened), with a **SHADOW** header, and commits and pushes to the board repo (per plan Task 12 step 3; paused ticks publish too, every 5th tick). No local state files are written (no `series.csv`, no `board-tick.json`); only `tick.log`. The every-5th-tick decision is stateless: `int(now // 60) % 5 == 0`. Live behaviour is unchanged.

### Pilot measures

- The idle measure is the sum of idle-with-ready minutes divided by the number of (lane, day) pairs that have `lane_idle` samples, not by lanes x days, so days without samples and a partial first day cannot dilute it into a false PASS. With no samples it is n/a.
- `lane_idle` and `stall_detected` are samples, not news: the board's "Events" table and `fleet-pool status` "Last events" leave them out. Each idle lane adds one `lane_idle` row per tick (about 1,440 per idle lane per day); the daily metrics step deletes them after 14 days.
- Detect time: the quiet watchdog counts from the first tick that saw no transcript growth, which already follows a 10-minute no-growth window, so the recorded detect time reads about 10 minutes short of the real stall, and `QUIET_MIN=20` cannot meet the "10 minutes or less" target. Read the measure as a lower bound until the quiet threshold is lowered.

Days follow the `timezone` config key everywhere (tick, board, `fleet-pool metrics`). A measure with no samples shows n/a, never PASS. The tick samples `lane_idle` (per idle lane per tick, with whether work was ready) and `stall_detected` in live mode only. `deliveries_without_result` counts deliveries with no final result: still pending, or failed/undelivered/error with no later `sent` for the same lane and kind that day. `busy` and `down` are reported separately as refused deliveries.

The board reads what the tick already writes: events of kind `review` (task and verdict) for results, `reviews.json` for running reviewers, `lane-reasons-view.json` for each lane's reason (it never reads `lanes.json`, which is the transcript-size file), and `tick.log` (its modified time is the last tick, and its "failed" lines from the last hour are the dispatcher errors). The board step runs after step 8 on every tick, also while paused, so a paused pool shows PAUSED on the board.

### Reviewer base branch

`review.start(cfg, repo_key, pr, head_sha, base_ref="main")` fetches the PR's base branch (`gh pr view --json baseRefName`, read by the tick) into the source repo's `refs/remotes/origin/<base>` before the reviewer clone copies it, and the brief says `git diff origin/<base>...HEAD`. A stacked PR is therefore diffed against its own base. If the base cannot be fetched the review is not started; the tick retries on the next tick.
