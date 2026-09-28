# claude-tasks

Keep multiple Claude Code sessions alive as named tasks, each in its own tmux
window and git worktree, and reach them from anywhere — including your phone.

A Claude Code [Remote Control](https://code.claude.com/docs/en/remote-control)
session has to be started **on the machine**, and it disappears when the
process dies. So if you close a session, or the box reboots, there is nothing
for the phone or `claude.ai/code` to connect to and no way to start one
remotely. `claude-tasks` fixes that: you declare the tasks you care about, and
a systemd timer keeps them running.

```console
$ ct ls
  task                   state        where
  api-refactor           running      ~/work/backend  [worktree api-refactor]
  bugfix-logging         running      ~/work/backend  [worktree bugfix-logging]
  docs                   running      ~/work/docs
```

Each task is a separate Remote Control session, so they show up individually in
the Claude app and you can switch between them there.

## Why worktrees

Two Claude sessions sharing one working tree will overwrite each other's edits
and collide on git operations. Every task gets its own checkout on its own
branch (`worktree-<task>`) off a single clone, so they genuinely run in
parallel. Pass `--no-worktree` for a directory that isn't a repo.

## Install

Needs Linux with a systemd user session, `tmux`, `python3`, and
[Claude Code](https://code.claude.com). Tested on Ubuntu 24.04.

```bash
git clone https://github.com/<you>/claude-tasks
cd claude-tasks && ./install.sh
```

That puts the scripts in `~/.local/bin`, enables a timer that reconciles every
2 minutes, and enables linger so it runs without anyone logged in. Without
systemd, run `ct-sync` from cron instead — the installer tells you how.

## Use

```bash
ct new                                # dated task: Task-YYYY-MM-DD, own directory
ct add api-refactor ~/work/backend    # register a task, with its own worktree
ct add notes ~/notes --no-worktree
ct add track-m ~/work/repo --no-rc     # runs, but not reachable from the phone
ct ls                                 # what is registered, and what is running
ct stop api-refactor                  # leave it registered, shut the session
ct start api-refactor
ct rm api-refactor                    # unregister and close the window
ct revive 7                           # register a task per conversation from the last 7 days
ct reconnect <name>                   # retry Remote Control on a session showing FAILED
ct sync                               # reconcile now instead of waiting
```

Claude Code refuses `--worktree` in an untrusted directory, so register once
with `trust <dir>` (or run `claude` there and accept the dialog). `trust` is
deliberately a separate, explicit command — that prompt exists to stop Claude
running in code you have not vetted.

Extra helpers: `sessions` lists saved conversations, `reopen <id>` brings one
back as a live Remote Control session in the directory it started in, `dev`
attaches the tmux session, `paras` shows windows, agents and worktrees.

## Starting a task from your phone

You still cannot originate a session from the Claude app. But you can talk to
one that is already running, and ask it to start another:

> run `ct add api-refactor ~/work/backend`

The new session appears in the app seconds later. Keep one long-lived task as a
launcher and this always works.

## Running is not the same as reachable

Remote Control session creation fails transiently. When it does, the window
carries on working locally and `state` still says `running`, but the session
never appears on your phone:

```
● Remote Control disconnected — Session creation failed — see debug log
```

`ct ls` therefore shows an `rc` column — `active`, `FAILED`, or `?` when the
banner has scrolled past the 4000-line capture. `ct reconnect <name>` retries
it, and refuses if there is unsent text in the prompt rather than corrupting
it.

Nothing retries this automatically: sending keystrokes into a session someone
may be typing in is worse than the problem.

## Recovering a conversation, and the session limit

Two failures that look like lost work but are not.

**A removed worktree does not remove its history.** The transcript lives under
`~/.claude/projects/<mangled worktree path>/`, so deleting the worktree (to
rewrite history, say) leaves it intact. Earlier versions of this tool assumed
"no worktree directory" meant "first run" and launched without `--continue`,
which came back as a blank session. It now checks for a transcript either way.
To pick a specific conversation: `sessions` for the id, then
`claude --resume <id>`.

**A resumed conversation cannot reattach Remote Control.** Its reconnection
record points at an RC session that no longer exists, and `/remote-control`
keeps retrying that dead record:

> Couldn't reconnect to your Remote Control session. Retry, or start a fresh
> session without --resume.

`--fork-session` fixes it: the conversation is resumed under a **new** session
id, so there is no stale record. The message then changes to *"Session creation
failed"*, which is the ordinary path.

```bash
claude --resume <id> --fork-session --remote-control <name>
```

**"Session creation failed" is usually transient.** It can persist across
several retries and then clear on its own. There is **no documented per-account
limit** on concurrent Remote Control sessions — server mode's `--capacity`
defaults to 32 — so do not assume you have hit a cap. Retry, and if it keeps
failing check that the subscription is active, which is what the docs point at.

For tasks you only drive from a terminal, `--no-rc` skips Remote Control
entirely. `ct ls` shows `off` for those.

## One session per directory

Two tasks pointing at the same directory both `--continue` the most recent
conversation there, so the second one **takes the Remote Control registration
off the first**, which reports:

> Remote Control disconnected — another connection took over this session
> (code 4090)

The first session keeps running but vanishes from the app, and it does not
recover on its own — restart it. `ct add` now refuses two `--no-worktree` tasks
in one directory, and `ct new` gives each dated task its own folder. Worktree
tasks were never affected.

## Configuration

| variable | default | meaning |
|---|---|---|
| `CLAUDE_TASKS_SESSION` | `main` | tmux session name |
| `CLAUDE_TASKS_HOME` | `~/.config/claude-tasks` | where `tasks.json` lives |
| `CLAUDE_TASKS_ROOT` | `~/work` | default root for the one-off helpers |

The registry is plain JSON — edit it directly if you prefer, then `ct sync`.

## How it works

`ct sync` compares `tasks.json` against tmux and fixes the difference: creates a
missing window, or restarts Claude if a window dropped back to a bare shell.
It is idempotent, which is what makes it safe on a timer.

Health is decided by **walking the pane's process tree** for a Claude process,
not by reading `pane_current_command` — see below.

## Notes from building it

Four things that cost real debugging time, in case they save you some:

- **`claude --continue` with no history exits** in interactive mode
  (*"No conversation found to continue"*). `claude -p --continue` quietly starts
  fresh instead, so a `-p` smoke test hides the bug entirely. `claude-tasks`
  checks for an existing transcript and only passes `--continue` when there is
  one.
- **`send-keys` into a freshly created tmux window races the shell's startup.**
  The text lands in the input buffer and gets replayed, running your command
  twice. Windows are created with the command as their process instead.
- **`pane_current_command` reports the pane's own process.** For a window
  created as `bash -lc '<cmd>; exec bash -l'` that is `bash`, and Claude is its
  child — so a perfectly healthy session reads as exited.
- **A tmux server started directly by a systemd oneshot dies with the unit's
  cgroup**, which is exactly the boot case the unit exists for. It is launched
  via `systemd-run --user --scope` so it survives.

Also: `RemainAfterExit=yes` on a oneshot makes `systemctl start` a silent no-op
once active and stops a timer re-triggering it — and `daemon-reload` does not
clear that state, so a unit can sit `active (exited)` with the timer showing
`Trigger: n/a` until you explicitly `stop` it.

## Caveats

- **Remote Control is off by default on Team and Enterprise plans.** An Owner
  has to enable it at
  [claude.ai/admin-settings/claude-code](https://claude.ai/admin-settings/claude-code).
  Until then `--remote-control` is accepted silently and nothing appears in the
  app. Diagnose with `/remote-control` inside a session, not by staring at the
  app.
- This leans on Claude Code internals — the `~/.claude/projects` layout and the
  rule that a project path is mangled by turning `/`, `_` and `.` into `-`.
  Both could change between versions. Built against Claude Code 2.1.273.
- Linux and systemd only. macOS would need a launchd equivalent.
- While a Remote Control session is connected, its transcript is stored on
  Anthropic's servers to sync across devices. Execution stays local.

## Licence

MIT
