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
(`lib/fleetlib/reaper.py`) finds processes whose `comm` is exactly `node`, `nest`, `next`, `next-server`,
`next-server (v1` (the truncated title) or `next-router-worker` (a `MainThread` or `npm exec ...` title is never matched) that

- belong to the current user and whose parent is pid 1 or the user's systemd manager (`systemd --user`, found with
  `systemctl show -p MainPID --value` on the user session unit),
- have no listening socket: TCP in LISTEN state, a UDP socket with a bound port, or a unix socket in state 01
  (from `/proc/net/{tcp,tcp6,udp,udp6,unix}` and the process's fd inodes). An fd link that cannot be read, or a
  missing table, means unknown and the process is skipped. The same test is applied to every descendant,
- are older than 6 hours, and
- have a working directory inside a lane's worktree (the cwd of that lane's agent).

**Merged PR.** A lane whose footer PR is merged is checked with `gh pr view N --json state,mergedAt,headRefName` (once per
lane per run, only in the real deps; any error or doubt counts as not merged). The merged rule applies only when the PR's
head branch is the branch checked out in that worktree and the process started before `mergedAt`. It lowers the age to 1 hour. A
process that is listening under the merged rule is alert only (`merged_listening`): it is never signalled. Only
non-listening orphans may be reaped, and every other rule below still applies.

**The default is alert only.** Each orphan gets a line such as
`lane X: orphan node pid 4242 age 7h rss 2048 MiB (would reap)` in the normal alert file (again after 6 hours at the
earliest), and a line in `watchdog/reaper.log`:
`<iso> pid=<n> age_h=<n> rss_mib=<n> worktree=<folder> action=<code>`. `health.json` gets counts only
(`reaper.orphans_found`, `reaped`, `skipped` by reason). No command line, pane text or full path is ever written.
The reap record (state and `reaper.log`) is written right after the signals are sent, before the alert text is built.

**Signals are sent only with `--reap`.** To enable, change the one line in the installed service
(`~/.config/systemd/user/fleet-watchdog.service`; the shipped file does not have it):

```
ExecStart=/usr/bin/flock -n %t/fleet-watchdog.lock %h/.local/bin/fleet-watchdog --reap
```

then `systemctl --user daemon-reload`. With `--reap`, an orphan whose lane is idle and quiet gets SIGTERM, and SIGKILL 10 seconds
later only if the same process is still alive. `--dry-run` never signals, with or without `--reap`.

Safety, all fail closed (any error or doubt is a skip with a reason code, never a kill):

- Explicit pids only: no `pkill` and no pattern kills. A pid must be an int above 1 and never the watchdog itself, its
  parent or its process group (`pid_guard`). Signals go through a pidfd (`pidfd_open`, `pidfd_send_signal`) opened
  before the final re-read, falling back to `kill` where that is unavailable.
- Before TERM, and again before KILL, the process is read again and everything is re-checked: same start time (from
  `/proc/PID/stat`), parent, cwd, owner and `comm`; the safety rules below (including a fresh read of
  `protected.txt`); no listening socket on it or any descendant; lane idle (the KILL check asks `claude agents` again;
  the TERM check uses the run's one answer per lane) and quiet. A recycled pid is therefore never signalled.
- Lane state: a busy or unknown lane is alert only (`lane_busy`, `lane_unknown`). The lane must also have had no
  transcript growth for 10 minutes (`lane_active`, or `lane_unknown` when the transcript time is unknown).
- Lane mapping: a lane whose folder name is shared by several agents, whose root is neither under a `worktrees`
  directory nor has a `.git` of its own, or which contains (or equals) another lane's root is `lane_ambiguous`.
- Never the lane's own agent: the pid of every agent from `claude agents --json` and all its descendants
  (`agent_tree`).
- Never touched: a process with an empty or unreadable `cmdline` (`cmdline_unknown`) or `cgroup` (`cgroup_unknown`);
  one in any systemd `*.service` cgroup, system or user, other than the user manager itself (`systemd_service`; tmux
  and session scopes are fine).
- Never touched: the process, any of its ancestors up to pid 1 or the user manager, or (`child_protected`) any of its
  descendants, that has `wb-live` in its cwd or command (`wb_live`), is the snapshot builder (`snapshot_builder`), is
  a `Runner.Worker` or in an `actions-runner` directory (`runner`), is part of the heavy-run queue (`heavy-run`,
  `heavy/queue.mjs`, or a heavy-run systemd scope: `heavy_run`), or matches an entry of `~/coord/protected.txt`
  (`protected`).
- `protected.txt`: one entry per line, `#` comments. `~`, `$HOME` and `${HOME}` are expanded. An entry with a `/` or
  starting with `~` or `$` is a path and must be absolute afterwards (it protects a cwd inside it, or a command line
  containing it); `pid:N` protects that pid number for as long as it lives (it cannot tell a recycled pid, so prefer
  `pid:N@STARTTICKS`, field 22 of `/proc/N/stat`, which pins the process); anything else is a name matched in
  the command line, cwd or `comm`. A missing or unreadable file, a relative or unexpandable path entry or a malformed
  `pid:` entry means nothing is reaped (`protected_unreadable`).
- Reason codes: `wb_live`, `snapshot_builder`, `runner`, `heavy_run`, `protected`, `protected_unreadable`,
  `systemd_service`, `cmdline_unknown`, `cgroup_unknown`, `agent_tree`, `child_protected`, `lane_busy`, `lane_active`,
  `lane_unknown`, `lane_ambiguous`, `child_listening`, `listening_unknown`, `merged_listening`, `pid_guard`,
  `changed`, `gone`, `signal_failed`.

## Lane reasons

Every lane gets one reason per run, from `lib/fleetlib/reasons.py`: a code, an automatic action, an owner and an
escalation time. The first match wins, in this order: `undelivered`, `orphan_process`, `mem_hog`,
`permission_blocked`, `usage_limit`, `hung_subagent`, `cpu_hog`, `context_full`, `ci_failed`, `waiting_human`,
`waiting_dependency`, `waiting_ci`, `waiting_review`, `capped`, `no_work`, `unknown`. Busy lanes are `working`.
The table with actions, owners and times is Task 13 of the pool-mode plan. A reason that lasts past its escalation
time raises one alert per episode (`lane X: CODE for N min (owner O)`). The watchdog still only presses Enter for
`undelivered`; it never types text, answers a prompt or changes settings.

- `orphan_process`: the orphan reaper above is the action. It escalates at once when the largest orphan holds 4 GB RSS or more.
- `orphan_process` and `mem_hog` come right after `undelivered` in the order, before `working`: a busy lane that holds an orphan or is a memory hog is shown with that code, not as `working`.
  An orphan of 4 GiB or more always gets its own alert text ("largest orphan >= 4 GiB", one per process, with its own dedupe key), even after a smaller orphan alert.
- `mem_hog`: the lane's process tree (the agent's children plus processes whose cwd is in its worktree) holds 8 GB RSS or more, or grew
  1 GB/h or more over three strictly rising samples (at least two minutes apart; the first and last must be 20 minutes or more apart, and the total growth 1 GiB or more; a series whose newest sample is over 15 minutes old, or in the future, is dropped). The alert names the top process, its RSS and age. If the lane is idle and
  that process is a listening dev or test server, the alert text asks the lane to stop its stack. This is text in the alert only; nothing is typed. Owner wb-watch, 15 min.
- `cpu_hog`: one process at 90% CPU or more (from /proc tick deltas, samples 30 s or more apart) for 30 min or more while the lane is idle and its
  transcript has had no tool call for 5 min (time spent busy, or with a recent tool call, does not count toward the 30 minutes). The alert asks the lane what it runs. Owner wb-watch, 30 min.

The box guard: MemAvailable under 15 GiB or swap used over 80% raises an alert at once, naming the three lanes with the most RAM (lane
names and RSS only), and lowers the published cap by one step (minimum 1). It ends when MemAvailable is 18 GiB or more and swap is under 70%;
an unreadable swap counts as fine. While it lasts, the entry alert is repeated every 60 minutes (the 30-minute alert cooldown still applies).
The guard stacks with the memory and load rule of the lane cap: the published cap is that rule's value minus one step, never below 1.
The natural cap in state.json is not changed, and the guard's `since` is the time it was entered; the time of the last guard alert is kept apart.
If the guard code itself fails, the natural cap is published.

Process names in alerts and `lanes.json` are cut to the characters A-Z a-z 0-9 . _ + - and at most 15 of them. When `claude agents --json` fails, `lanes.json`, the reasons and the samples in state.json are left as they were.
A failure in one lane's sampling or classification is counted in `lane_errors` and the other lanes carry on.

`lanes.json` (in the watchdog directory) lists `lane, status, code, detail, since, action, owner, escalate_at` per lane, with no pane text and no
command lines. `health.json` gains `idle_minutes_by_reason` per day. Samples in state.json hold only times, RSS numbers, pids and tick counts.

Limits: the watchdog does not know a lane's PR checks, task, dependencies or needs-human entries, so `ci_failed`, `waiting_human`,
`waiting_dependency`, `waiting_ci`, `waiting_review` and `no_work` are never raised from here (the facts stay empty); those need the pool or the
Mac session to supply them. `usage_limit` comes from a limit message in the last pane lines only, and a classifier denial in the transcript is not read.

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
