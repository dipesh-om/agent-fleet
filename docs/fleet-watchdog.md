# fleet-watchdog

A small non-AI check, run by a user timer every 3 minutes. It reports; the coordinator (wb-watch) acts.

It finds, per lane (tmux window in session `main`, matched to `claude agents --json` by worktree folder):
undelivered input (Enter pressed once, then re-checked), lanes idle 15 min or more, subagents that look hung,
a context that is nearly full, and a stuck coordinator. It also computes the lane cap from the 1-minute load.
It never answers dialogs, changes settings, runs `/clear`, restarts a lane, types message text or kills a process.

Files (under `COORD_DIR`, default `~/coord`): `watchdog/state.json`, `watchdog/cap.json` (`cap`, `load`, `since`),
`watchdog/health.json` (counts and lane names only), `inbox/<HHMM>-watchdog.md`, `inbox/ALERT-coordinator.md`,
`inbox/ALERT-delivery.md`. One pointer line goes to wb-watch with `nudge-tracks`, at most once per 10 minutes.

Look without touching anything: `fleet-watchdog --dry-run` (prints; writes no file, presses no key).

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
