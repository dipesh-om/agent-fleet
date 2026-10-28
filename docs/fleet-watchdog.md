# fleet-watchdog

A small non-AI check, run by a user timer every 3 minutes. It reports; the coordinator (wb-watch) acts.

It finds, per lane (tmux window in session `main`, matched to `claude agents --json` by worktree folder):
undelivered input (Enter pressed once, then re-checked), lanes idle 15 min or more, subagents that look hung,
a context that is nearly full, and a stuck coordinator. It also computes the lane cap (1, 2 or 3) from the 5-minute load average and `MemAvailable`.
It never answers dialogs, changes settings, runs `/clear`, restarts a lane, types message text or kills a process.

Files (under `COORD_DIR`, default `~/coord`): `watchdog/state.json`, `watchdog/cap.json` (`cap`, `load5`, `mem_available_gib`, `since`),
`watchdog/health.json` (counts and lane names only), `inbox/<HHMM>-watchdog.md`, `inbox/ALERT-coordinator.md`,
`inbox/ALERT-delivery.md`. One pointer line goes to wb-watch with `nudge-tracks`, at most once per 10 minutes.

Look without touching anything: `fleet-watchdog --dry-run` (prints; writes no file, presses no key).

## The lane cap

`load5 > 30` or `MemAvailable < 30 GiB` gives 1; `load5 < 22` and `MemAvailable >= 40 GiB` gives 3; anything else 2.
Unreadable load or memory gives 1. A lower cap applies at once; a higher one only after 2 consecutive readings
agree on it. With no previous state, or a corrupt `state.json`, the cap starts at 1 and that first reading does not
count towards a raise.

A consumer must treat a missing, corrupt or stale `cap.json` as cap 1. Stale means the file was not rewritten for
10 minutes (the watchdog rewrites it on every run, so look at the file's modification time, not at `since`).

## What is written

Lane names, fixed reason codes and counts only: no pane text and no subagent descriptions in any file or in the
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
