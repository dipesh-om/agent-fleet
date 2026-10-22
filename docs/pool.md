# Pool mode

## The agent-fleet board

The pool has its own live board, separate from fleet-board. The two never write to each other's repo.

| | fleet-board | agent-fleet board |
|---|---|---|
| Repo | `dipesh-om/fleet-board` | `dipesh-om/agent-fleet-board` (private) |
| Shows | The whole fleet | The pool only: lanes, queue, leases, deliveries, reviews, events, pilot metrics, dispatcher health |
| Built by | `board-sync` and `board-publish` | `fleet-pool board`, from `queue.db` and `claude agents --json` |

`README.md` has the sections Dispatcher, Lanes, Queue, Reviews, Events, Pilot and Chart. `queue.csv` and `series.csv` sit next to it. Only counts, ids, lane names, times and task titles (cut to 60 characters) are published. No pane text, no message text, and no event detail beyond a delivery result code. CSV cells that start with `=`, `+`, `-` or `@` get a leading `'` so a spreadsheet never evaluates them.

Config keys (`pool.yaml`): `board_repo` (default `dipesh-om/agent-fleet-board`) and `board_clone` (default `~/fleet/pool/board`). The Mac session creates the GitHub repo; lanes never do.

Commands:

- `fleet-pool board --dry-run` prints the README and writes nothing.
- `fleet-pool board` publishes now and prints `pushed`, `unchanged` or `push failed: <why>`.

### Safety

- `board_repo` must name a repository called exactly `agent-fleet-board`: either the shorthand `dipesh-om/agent-fleet-board`, or a URL or local path whose repo name is `agent-fleet-board`. Anything else, including `dipesh-om/fleet-board`, is refused before git runs.
- An existing `board_clone` whose `origin` is not such a repo is refused too.
- Publishing is a plain `git push` of one new commit on top of the clone's history, after a fetch and a fast-forward. It never force-pushes or rewrites history. **This deliberately differs from the plan's "force-push ONE commit"**: the board keeps its history, and a diverged remote is reported as `push failed`, not overwritten.
- A publish with nothing new (only the `Updated` line changed) is `unchanged`. The README is still republished every 15 minutes, so the Mac fleet check ("agent-fleet board stale" when `Updated` is over 20 minutes old) does not fire on a quiet pool.

### Contract with the tick

`tick.py` calls two plain functions from `fleetlib.pool.board`:

- `board.append_series(db, now, cfg=None)`: once per tick, appends `(ts, ready, claimed)` to `pool_dir()/series.csv` and drops rows older than 72 hours. It feeds the chart.
- `board.maybe_publish(cfg, tick_no, now, shadow=False)`: once per tick, after the other steps. It publishes on every 5th tick and returns `None` on the others. The tick passes `shadow=True` in shadow mode, and the README header then says **SHADOW**.

The board reads what the tick already writes: events of kind `review` (task and verdict) for results, `reviews.json` for running reviewers, `lane-reasons-view.json` for each lane's reason (it never reads `lanes.json`, which is the transcript-size file), and `tick.log` (its modified time is the last tick, and its "failed" lines from the last hour are the dispatcher errors). The board step runs after step 8 on every tick, also while paused, so a paused pool shows PAUSED on the board.
