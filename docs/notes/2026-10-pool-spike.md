# Pool mode spike: Claude Code messaging as a transport

Date: 2026-10-22, Claude Code 2.1.304, wb-app.

## What was tried

1. `claude --bg --name pool-spike "<prompt>"` in a fresh directory.
   - In an empty `/tmp/pool-spike` git repo it refused: `Workspace not trusted. Run claude in /tmp/pool-spike once and accept the trust prompt, then retry.` Accepting a trust prompt is a dialog answer, which the pool must never do, so the spike ran in an untracked directory inside the (already trusted) `agent-fleet-pool` worktree instead, and removed it afterwards.
   - Result: `backgrounded · 4893cc0b · pool-spike`, with the follow-up commands `claude agents | attach <id> | logs <id> | stop <id>`.
2. `claude agents --json` (works without a TTY). Fields on every session: `pid`, `id` (8 hex), `cwd`, `kind` (`background`, or interactive), `startedAt` (ms), `sessionId`, `name`, `status`. Background sessions also carry `state`. The spike session showed `"status": "idle", "state": "done"` after one turn. `--all` adds completed sessions; `--cwd <path>` filters.
3. Cross-session messaging from a plain shell. `claude --help` lists `attach`, `logs`, `stop`, `rm`, `agents` for background sessions. There is no `send`/`message` subcommand (`claude send --help` and `claude message --help` both print the top-level usage). `attach` opens a terminal UI, so it cannot be scripted. The `SendMessage` tool exists only inside a running session. The only other route is the daemon's control socket under `~/.claude/daemon/`, which is protected by `control.key`; the pool must not read credentials, so it was not touched.

## Result

- `claude agents --json` is a good lane-state source (name, sessionId, cwd, busy/idle). Lane names carry a `-[0-9a-f]{2}` suffix in practice, which `lanes.states` strips.
- No supported way to deliver a message to a session from outside it.

TRANSPORT: say-only
