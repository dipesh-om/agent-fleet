# fleet-watchdog

A small non-AI check, run by a user timer every 3 minutes. It reports; the coordinator (wb-watch) acts.

It finds, per lane (tmux window in session `main`, matched to `claude agents --json` by worktree folder):
undelivered input (Enter pressed once, then re-checked), lanes idle 15 min or more, subagents that look hung,
a context that is nearly full, and a stuck coordinator. It also computes the lane cap (1, 2 or 3) from the 5-minute load average and `MemAvailable`.
It never answers dialogs, changes settings, runs `/clear`, restarts a lane or types message text. The only process it can
stop is a stray one found by the orphan reaper (below), and only when started with `--reap`.

Files (under `COORD_DIR`, default `~/coord`): `watchdog/state.json`, `watchdog/cap.json` (`cap`, `load5`, `mem_available_gib`, `since`),
`watchdog/health.json` (counts and lane names only), `inbox/<HHMM>-watchdog.md`, `inbox/ALERT-coordinator.md`,
`inbox/ALERT-delivery.md`. One pointer line goes to wb-watch with `nudge-tracks`, at most once per 10 minutes.

Look without touching anything: `fleet-watchdog --dry-run` (prints; writes no file, presses no key, signals nothing, even with `--reap`).

## The lane cap

`load5 > 30` or `MemAvailable < 30 GiB` gives 1; `load5 < 22` and `MemAvailable >= 40 GiB` gives 3; anything else 2.
Unreadable load or memory gives 1. A lower cap applies at once; a higher one only after 2 consecutive readings
agree on it. With no previous state, or a corrupt `state.json`, the cap starts at 1 and that first reading does not
count towards a raise.

A consumer must treat a missing, corrupt or stale `cap.json` as cap 1. Stale means the file was not rewritten for
10 minutes (the watchdog rewrites it on every run, so look at the file's modification time, not at `since`).

## The orphan reaper

`stacks-sweep` only handles compose stacks; an orphaned `nest` in a lane worktree once grew to 77 GB. The reaper
(`lib/fleetlib/reaper.py`) finds `node`, `nest` and `next` processes that

- belong to the current user and whose parent is pid 1 or the user's systemd manager (`systemd --user`, found with
  `systemctl show -p MainPID --value` on the user session unit),
- have no listening TCP socket (read from `/proc/net/tcp{,6}` and the process's fd inodes),
- are older than 6 hours, and
- have a working directory inside a lane's worktree (the cwd of that lane's agent).

A lane whose footer PR is merged (checked with `gh pr view`, only in the real deps; any doubt counts as not merged)
is treated more loosely: the process may be 1 hour old and may listen (a test server left behind). Everything
else still applies.

**The default is alert only.** Each orphan gets a line such as
`lane X: orphan node pid 4242 age 7h rss 2048 MiB (would reap)` in the normal alert file (again after 6 hours at the
earliest), and a line in `watchdog/reaper.log`:
`<iso> pid=<n> age_h=<n> rss_mib=<n> worktree=<folder> action=<code>`. `health.json` gets counts only
(`reaper.orphans_found`, `reaped`, `skipped` by reason). No command line, pane text or full path is ever written.

**Signals are sent only with `--reap`.** To enable, change the one line in the installed service
(`~/.config/systemd/user/fleet-watchdog.service`; the shipped file does not have it):

```
ExecStart=/usr/bin/flock -n %t/fleet-watchdog.lock %h/.local/bin/fleet-watchdog --reap
```

then `systemctl --user daemon-reload`. With `--reap`, an orphan whose lane is idle gets SIGTERM, and SIGKILL 10 seconds
later only if the same process is still alive. `--dry-run` never signals, with or without `--reap`.

Safety, all fail closed (any error or doubt is a skip with a reason code, never a kill):

- Explicit pids only: no `pkill` and no pattern kills.
- Right before each signal the process is read again: same start time (from `/proc/PID/stat`), same parent, same cwd,
  still no listening socket, same owner, lane still idle. A recycled pid is therefore never signalled.
- Skipped: a busy lane, or one whose state is unknown (`lane_busy`, `lane_unknown`); a process with a listening
  child (`child_listening`) or an unknown socket state (`listening_unknown`).
- Never touched, including when an ancestor matches: anything with `wb-live` in its cwd or command, the snapshot
  builder, `Runner.Worker` and `actions-runner` directories, the heavy-run queue (`heavy-run`, `heavy/queue.mjs`, a
  heavy-run systemd scope), and every entry of `~/coord/protected.txt` (a path prefix of the cwd, a `pid:N`, or a
  name found in the command or cwd). If that file cannot be read, nothing is reaped (`protected_unreadable`).
- Reason codes: `wb_live`, `snapshot_builder`, `runner`, `heavy_run`, `protected`, `protected_unreadable`,
  `lane_busy`, `lane_unknown`, `child_listening`, `listening_unknown`, `changed`, `gone`, `signal_failed`.

## What is written

Lane names, fixed reason codes and counts only (the reaper also writes pids, ages, RSS and worktree folder names): no pane text and no subagent descriptions in any file or in the
pointer line. Each idle episode of a lane is reported once (it starts again after the lane has been busy). Other
alerts repeat at most every 30 minutes per lane. Enter is pressed at most once for the same stuck text; the marker
is kept until the box is seen empty or holding other text, or the lane has been gone for 10 runs. Files are written
through a unique temp file, fsync and rename.

## Timer

The spec asked for `OnUnitActiveSec=3min`. The timer uses `OnCalendar=*:0/3` plus `OnBootSec=60s` instead, like
`fleet-tick.timer` and `stacks-sweep.timer`: this repo documents that `OnUnitActiveSec` on a oneshot service can
end up with no NEXT activation, while a wall-clock schedule always has one. The lane session is `main`, set in the
service by `WATCHDOG_TMUX_SESSION=main`; set another value there to watch a different tmux session.

## Install

```console
$ ./install.sh                      # puts bin/fleet-watchdog and lib/ under ~/.local
$ mkdir -p ~/.config/systemd/user
$ cp systemd/fleet-watchdog.service systemd/fleet-watchdog.timer ~/.config/systemd/user/
$ systemctl --user daemon-reload && systemctl --user enable --now fleet-watchdog.timer
$ systemctl --user list-timers fleet-watchdog.timer
```

Remove: `systemctl --user disable --now fleet-watchdog.timer`.

## The line for wb-watch

> Every few minutes read `~/coord/watchdog/cap.json` and keep the number of working lanes at or below `cap`.
> Act on each alert in `~/coord/inbox/*-watchdog.md` and on any `ALERT-*.md` there. Always send to lanes with
> `nudge-tracks`, never by typing into a pane. Do not leave lanes idle, except during a merge freeze.
