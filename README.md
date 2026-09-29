# agent-fleet

Run many Claude Code sessions in parallel on one project, each building one
**track** of a plan, and keep them moving without watching them all day.

You write (or let Claude draft) a `fleet.yaml` that splits the work into tracks.
`fleet launch` gives every track its own git worktree, brief and tmux session.
A small non-AI scheduler notices stuck sessions and wakes one **governor**
session, which restarts, nudges, answers routine questions, verifies pull
requests and tells you what is ready to merge. You talk to the governor from any
device through Claude Code
[Remote Control](https://code.claude.com/docs/en/remote-control). The human
always merges.

```console
$ fleet status
track  state     tasks  PR   last
api    coding    4/9    #12  2m ago
types  finished  6/6    #13  1h ago
ui     waiting   -      -    after: api
```

Python 3 (stdlib + PyYAML), bash, tmux, git, gh and Claude Code. MIT licence.

## Quickstart (about 5 minutes)

```console
$ git clone https://github.com/<owner>/agent-fleet && cd agent-fleet
$ ./install.sh                    # copies bin/, lib/ and skills/; starts nothing
$ fleet setup                     # once per machine; --check only prints the checklist
$ fleet plan ~/work/myapp/docs/spec.md   # Claude drafts fleet.yaml and one brief per track; you edit
$ fleet launch                    # worktrees, sessions, first message; also starts the governor
$ fleet status
```

`fleet plan` takes the project from the repository that contains the spec: that
repository becomes the project's `repo`, and the project is named after its
folder unless you pass `--project <name>`.

`fleet setup` is idempotent and asks before anything that needs `sudo` or
downloads software. It checks `claude auth status` and `gh auth status` and
tells you what to run if you are logged out; fleet never reads credentials.
Add `~/.local/bin` to your `PATH` if the installer says so.

`fleet setup --yes` answers every question with yes, including the `sudo`
steps and the Claude Code installer, which is downloaded and run as
`curl | bash`. Use it only on a machine where you are happy with both;
without `--yes` each step asks first.

A ready-made sample project lives in [examples/demo/](examples/demo/README.md): a small repository with a
`fleet.yaml` and briefs you can read before trusting the tool with real work.

## Commands

| Command | Does |
|---|---|
| `fleet setup [--check] [--yes]` | Prepare this machine; `--check` prints the checklist only. |
| `fleet plan <spec.md> [--project <name>] [--force]` | Planning session drafts `fleet.yaml` and briefs for review. Nothing launches. |
| `fleet launch [--project <p>] [track...]` | Worktrees, per-track setup, sessions, first message. Tracks whose `after` tracks are not merged show as `waiting`. Safe to re-run. |
| `fleet status [--project <p>] [track]` | Per track: state, task progress, PR, last activity. Adopted sessions are listed too (`adopted (watch-only)` or `adopted (live)`, with their `[target session:window]`). With a track, also its last message. |
| `fleet govern [--pause\|--resume]` | Start the governor; `--pause` stops events to it, `--resume` restarts them. |
| `fleet stop <track>` | Stop one track's session (or `governor`). |
| `fleet start <track>` | Start a stopped session. |
| `fleet pause` | Stop all track sessions and push their work; the governor keeps running. |
| `fleet resume` | Bring the tracks back after a pause. |
| `fleet push [--project <p>] [track]` | Push every track's work to GitHub now; sessions keep running. |
| `fleet adopt <project> <track> --session-id <uuid> --cwd <dir> --tmux-target <session:window> [--restart] [--force]` | Watch a session that already runs in another tmux window. Starts, renames and types nothing; observe-only (no events reach the governor, `fleet-say` refuses) and never relaunched until `fleet adopt --live <project> <track> [--restart]`. `fleet adopt --remove <project> <track>` deletes the record only. See [Migrating from another supervisor](docs/setup-remote.md#migrating-from-another-supervisor). |
| `fleet investigate [--run-tests] <project> "<question>"` | Start a one-off investigator session (model `models.investigator`, default `opus`) for a question the governor's helpers cannot answer. Default: `investigating (opus; read-only (enforced by plan mode); not a sandbox)`: plan mode plus deny rules for the write tools, `git push`, `gh`, `fleet` and `tmux`, enforced by Claude Code, but not a sandbox: read-only Bash commands, commands allowed by the repo's or user's settings, hooks and MCP tools may still run, and remote control lets whoever drives the session change the mode. Project settings (`.claude/settings.json`, hooks, allow rules) and `.mcp.json` servers are not loaded (`--setting-sources user --strict-mcp-config`); user-level settings still apply. It answers in its final message and the tick writes `~/fleet/governor/reports/<date>-<slug>.md`. `--run-tests`: `investigating (opus; may run tests in a throwaway clone; asked not to edit the real repo (not enforced))`, in auto mode in a throwaway clone with no remote. The tick tells the governor with a 5-line summary and the session ends. One at a time, never while usage is paused; the governor always asks you first unless its Human rules allow it (and asks separately for `--run-tests`). `--status` shows it, `--stop` ends it. See [The investigator](docs/concepts.md#the-investigator). |
| `fleet set-model <track> <controller\|reviewer\|subagents> <alias>` | Edit that track's model in `fleet.yaml`. Controller or subagents: restarts the track on the same conversation. Reviewer: rewrites the `<!-- fleet:reviewer -->` marker in the brief, does not restart, and prints a `fleet-say <project>/<track> "reviewer model is now X, re-read your brief"` line for you or the governor to run. Aliases only. |

Helpers the governor uses (you can run them too):

| Helper | Does |
|---|---|
| `fleet-say <track> "<msg>"` | Type a message into a session, prefixed `[from <sender>] ` (the fleet session whose pane runs it, else `shell`; a label, not authentication). Refused when a track pane addresses `governor`. Refuses if the pane is busy or in a dialog; a real unsent draft is cleared and quoted, never lost. Delivery is confirmed in the session transcript. |
| `fleet-verify <pr>` | Trial-merge the PR in a throwaway worktree off `base`, run `checks`, list changed files, pattern-scan the added lines for secrets (a heuristic, not a guarantee), clean up. Never pushes. Exit 0 only when every step passed. |
| `fleet-verify --together [<pr> ...]` | Merge several track PRs in `mergeOrder` in one throwaway worktree and report conflicts or duplicate definitions between them; `fleet-verify <pr>` also has a `process` step that flags refused actions done anyway. Never merges. Standing rules and `authority` are in [docs/concepts.md](docs/concepts.md). |
| `fleet-rebase <branch>` | Rebase a branch that has no running session onto `base`; only conflicts in shared notes files are resolved (keep both sides); runs `checks`, then `push --force-with-lease` of that branch only. |
| `fleet-trust <dir>` | Mark a directory trusted for Claude Code (explicit, on purpose). |

`fleet-say` exit codes: `0` sent (or `sent (unconfirmed: ...)` when the session
has no transcript to check), `1` refused (busy, dialog, empty message, unknown
target, multi-line draft), `3` nudge cap reached (2 per session per hour, unless
`--no-cap`), `4` `not delivered`: the text never showed up in the session
transcript (each attempt waits about 30 seconds, so up to about a minute with the one retry). A caller must treat 4
as a failure, not as success.

## Why worktrees

Two Claude sessions sharing one working tree overwrite each other's edits and
collide on git operations. Every track gets its own checkout at
`<repo>/.claude/worktrees/<track>` on its own branch, off a single clone, so
tracks genuinely run in parallel. Project files (`fleet.yaml`, briefs) live
outside the repository in `~/fleet/<project>/`, so they never show up as
untracked files in a worktree.

## Small examples

```console
$ fleet launch api                       # just one track
$ fleet status ui                        # detail for one track
$ fleet set-model ui reviewer opus       # after the governor suggests it and you agree
$ fleet-verify 12                        # do the checks pass for PR #12? (a green run is not a security review)
$ fleet-say api "brief says stop after Task 6: open the PR"
sent to myapp/api
$ fleet pause                            # usage limit close, or you are leaving
```

## Reaching it from your phone

A Remote Control session has to start on the machine and disappears when its
process dies. fleet keeps each track (Remote Control name = track name) and the
governor (`governor`) alive with a timer, so there is always something for the
Claude app or `claude.ai/code` to connect to. Talk to the governor for status,
decisions and digests (default 10:00 and 18:00). Remote Control is off by
default on Team and Enterprise plans; an owner enables it at
claude.ai/admin-settings/claude-code. Running is not the same as reachable: a
session can work locally while Remote Control shows a transient "Session creation
failed"; check with `/remote-control` inside the session.

## Models and cost

Everything is an alias (`sonnet`, `opus`), never a pinned id. Defaults: track
controllers, implementer subagents and the governor on `sonnet`; the reviewer
and the planning session on `opus`. Override per project (`defaults.models`) or
per track (`model`, `subagents`, `reviewer`). See
[concepts](docs/concepts.md#models) and the illustrated page
[docs/learn/track-roles-and-models.html](docs/learn/track-roles-and-models.html).

Illustrated pages: [how the fleet runs](docs/learn/how-the-fleet-runs.html),
[the design](docs/learn/agent-fleet-design.html) and
[track roles and models](docs/learn/track-roles-and-models.html).

## Documentation

- [docs/concepts.md](docs/concepts.md): tracks, worktrees, briefs, the governor, models
- [docs/setup-local.md](docs/setup-local.md): Mac or Linux laptop
- [docs/setup-remote.md](docs/setup-remote.md): any SSH server, GCP VM behind IAP, phone access
- [docs/specs/2026-09-29-agent-fleet-design.md](docs/specs/2026-09-29-agent-fleet-design.md): the full design

## Notes and caveats

- fleet never merges, and never force-pushes `base` or `main`. When you merge, use a noreply identity
  so your personal email stays out of a public history; see
  [docs/setup-local.md](docs/setup-local.md#merging-pull-requests-with-a-noreply-identity).
- It leans on Claude Code internals (the `~/.claude/projects` layout).
- While a Remote Control session is connected, its transcript is stored on
  Anthropic's servers to sync across devices. Execution stays local.
- Two sessions must never share one directory: they take Remote Control away
  from each other (`another connection took over this session`). Worktrees per
  track avoid this.

## Licence

MIT
