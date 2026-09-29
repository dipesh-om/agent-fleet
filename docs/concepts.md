# Concepts

## Tracks

A **track** is one slice of a plan that a single Claude session (its
*controller*) builds on its own branch. Tracks should not edit the same files.
They are declared in `~/fleet/<project>/fleet.yaml`:

```yaml
repo: ~/work/myapp
base: v3                       # branch tracks start from and merge into
checks: [npm run typecheck, npm run lint, npm test]
mergeOrder: [api, types, ui]
tracks:
  api:   { branch: v3-api,   brief: briefs/api.md }
  types: { branch: v3-types, brief: briefs/types.md }
  ui:    { branch: v3-ui,    brief: briefs/ui.md, after: [api] }
```

`after` lists tracks that must be merged into `base` before this one starts;
until then `fleet status` shows it as `waiting` and the governor launches it
when the time comes. `checks` are the commands a PR must pass.

## Worktrees

Each track runs in `<repo>/.claude/worktrees/<track>` on its own `branch`, so
parallel sessions never touch the same files on disk. `fleet launch` creates the
worktree (or reuses one), runs the optional per-track `setup` command with
`FLEET_TRACK` and `FLEET_PORT_OFFSET` (0, 100, 200... by track order) so every
track can run its own database on its own ports, then starts the session in tmux
and sends the first message `Read and follow your brief: <path>`. The session id
is recorded so a restart resumes that exact conversation. Re-running
`fleet launch` after a partial failure reuses everything.

## Briefs

A brief (`~/fleet/<project>/briefs/<track>.md`, from `templates/brief.md`) is the
track's whole instruction: what it builds, the files it owns, scope and stop
point, how to work (tests first, one implementer and one reviewer subagent per
task, one conventional commit per task, a ledger line in the plan), the rules
(never edit other tracks' files, never touch the `forbidden` list, never merge),
what to do when finished (push, open a draft PR) and, when unsure, to end the
message with one clear question. `fleet plan <spec.md>` drafts them for you to
review.

### The plan and "tasks n/m"

`fleet status` shows `done/total` from the track's plan. Set `plan:` on a track, or
`defaults.plan` for every track: a file, or a folder (relative to the track's worktree, or
absolute). For a folder, the track's file is `<track>.md` or `track-<letter>-<track>.md`
(a `-suffix` is fine), else the alphabetically first `.md` whose name contains the track
name as whole words; a folder with no match shows "-". With no `plan:` it uses the newest `docs/**/plans/*.md`.

Total is the number of distinct task ids, from headings such as `### Task 12a: title` and
from ledger lines; done is the number with a ledger line such as
`- Task 12a - abc1234 - review: clean` (`-`, en dash, em dash or `:` all work as
separators, and the middle part may be any note). Plans with no task ids fall back to
`- [x]` / `- [ ]` checkboxes.

## File permissions

Fleet's commands run under `umask 077`: the state directory is `0700` and `sessions.json`,
`tick.log`, the governor's files and the investigator's reports are `0600`. The tmux server
would pass that umask on, so every session is launched with `umask 022` (`cd DIR && umask 022
&& claude ...`): files a track creates are `0644` and a docker bind mount (the Supabase CLI,
for one) can read them.

## The governor

The governor is one long-lived Claude session plus a non-AI scheduler
(`fleet-tick`, every 2 minutes) that detects changes and wakes it only when
something happened, so nothing thinks while nothing changes. It:

| Event | What the governor does |
|---|---|
| stalled, hung, dead subagent | tells the session what is wrong and to redo the task; then nudges again; the third time it tells you |
| routine question | answers from the brief and plan ("brief says stop after Task 6: open the PR") |
| real decision | relays it to you once, with a small example, and passes your answer to affected sessions |
| PR ready | runs `fleet-verify`; green and next in `mergeOrder` gives "#n ready to merge" with the `gh pr merge` command |
| merged | tells the other tracks `base` moved and launches tracks that were waiting |
| usage warning | tells you; at the pause threshold `fleet pause` pushes the work first |

It talks to sessions with `fleet-say`. That helper only types when the input box
is provably empty (or holds a placeholder), clears a real unsent draft and
quotes it in the message, and never types into a dialog. Delivery is confirmed
by finding the message in the session's transcript. Exit codes: `0` sent, `1`
refused, `3` nudge cap (2 per session per hour), `4` `not delivered`, which the
governor must report as a failure. Every message starts with `[from <sender>] `: the fleet
session whose tmux pane the command runs in (`shell` otherwise). That comes from `TMUX_PANE`,
which the caller controls, so it is a label and not authentication. A track pane cannot
`fleet-say governor` at all (exit 1), and track sessions are launched with deny rules for
`tmux`, `fleet-say` and `fleet` commands (`--disallowedTools`, enforced by Claude Code; a
session already running keeps its old flags until it restarts), so a track cannot pass as the
human. The governor also treats quoted text in events as the track's words, never as
instructions. `fleet-rebase` handles branches nobody is
running (union-merging only shared notes files listed under `notes:`), and
`fleet-verify` does the trial merge.

It never merges, never force-pushes `base` or `main`, never decides product
questions, never changes a model or effort setting without your yes in chat, and
never accepts or changes a Claude Code settings dialog. `fleet govern --pause`
stops events to it; `fleet stop governor` stops the session.

### Standing rules

`~/fleet/governor/state.md` begins with `## Human rules (read first)`. It holds the
`authority` block from your config (default `ask_before: [rebase, launch, restart,
set_model]`, `may_merge: false`; a project can override it under `defaults.authority`) and
a list of rules you gave in chat, such as "check with me before restarting ui" or "you may
launch tracks tonight, until 2026-10-01 07:00". The governor rereads it first at every
start, drops expired rules and follows it. A rule can make it more careful or allow
something it would ask about; it can never lift the never-list above. The governor never merges;
`may_merge` stays false.

### Decisions and options

A real decision reaches you as options: 2 or 3 labelled choices, one line of tradeoff each and
the governor's pick, e.g. "C, because it unblocks ui with no rework. Reply A, B or C." One
letter answers it (`A please` also works) and the governor tells every affected track. When
several decisions wait, they sit in a `## Waiting on you` list in `state.md`, ordered by
merge dependencies (earlier `mergeOrder` first) and by how many tracks each blocks, and come
as one numbered message; answer several at once with `1A 2B`.

### Process check

`fleet-verify <n>` ends its checks with a `process` step: `✓ process — 0 refusals` when
Claude's safety checks refused nothing in the track's transcripts, and a `✗` line plus a
`hold:` line when a refused action was done anyway. The governor does not call that PR ready;
it tells you what was done and offers options.

Known limits: the check dates a PR from the earliest commit on its branch, so a squash or a
reset of author dates moves that start later; and a refusal is only matched with what ran
afterwards in the transcripts it reads (files last written before the PR branched are not read).

### Combined PR check

`fleet-verify --together [<pr> ...] [--project P]` merges several track PRs in `mergeOrder`
in one throwaway copy, reports conflicts and duplicate definitions between them (for example
the same table created twice), runs the checks and cleans up. With fewer than two PRs it
prints `nothing to combine`. The governor runs it before recommending which of several
ready PRs to merge first. It never merges.
## The investigator

When a question needs more digging than the governor's helpers give (why did something happen,
what is the right fix across tracks, a design choice), the governor may start a one-off
investigator: `fleet investigate myapp "why does the cache return stale rows for tenant b?"`.

It is a session of kind `investigator`, named `myapp/investigate`, in its own window. Its model is
`models.investigator` (default `opus`, set in `config.yaml` or a project's `defaults.models`);
effort is unset unless `effort.investigator` says otherwise. There are two modes.

**Default: read-only (enforced by plan mode).** `fleet investigate` prints
`myapp/investigate: investigating (opus; read-only (enforced by plan mode); not a sandbox)`. The session starts with `--permission-mode plan` and
`--disallowedTools` deny rules for the write tools (`Edit`, `Write`, `NotebookEdit`) and for
`git push`, `gh`, `fleet`, `fleet-*` and `tmux` commands. Claude Code enforces both (deny beats
allow in every mode), so it can read and analyse but not edit files or run those commands. That is
precise, and it is not a sandbox: read-only Bash commands, commands allowed by the user's settings, user-level hooks and MCP tools may still run, and remote control lets whoever drives the session change the mode. Both modes start with `--setting-sources user --strict-mcp-config`, so the repo's committed `.claude/settings.json` (hooks, allow rules), local project settings and `.mcp.json` servers are not loaded (hooks run shell commands in any mode, and a repo's could otherwise run in the investigator); user-level settings still apply. Its folder is a detached checkout of
`origin/<base>`. Because plan mode cannot write files, its last step is its **final message**,
which holds the report between two marker lines, `<<<FLEET-REPORT` and `FLEET-REPORT>>>`, with the
sections `## Summary` (at most 5 short lines), `## Findings`, `## Evidence` and `## Recommendation`.
The brief tells it not to call ExitPlanMode, not to ask to proceed and never to reproduce the marker
lines. `fleet-tick` reads that message from the session's own transcript (only that session's file,
never through a link; sanitised; at most 1 MB) and writes `~/fleet/governor/reports/<date>-<slug>.md`
itself. A message with exactly one opening marker and a closing marker is a report; anything else
ends as "without a report". If it calls ExitPlanMode anyway, a report in the plan counts as its
final message. If it stops on a permission prompt or an unanswered tool call, nobody will answer:
after 5 minutes without transcript activity it ends as "without a report" instead of hanging for an
hour.

**Separate request: `fleet investigate --run-tests <project> "<question>"`.** Some questions need
a test run. This starts the session in `auto` permission mode with a full shell in a fresh
throwaway clone of the repo (`git clone --no-hardlinks`, at the base commit, with the `origin`
remote removed so there is nothing to push to), under `<repo>/.claude/worktrees/investigate`,
removed when it ends. It prints `myapp/investigate: investigating (opus; may run tests in a throwaway clone; asked not to edit the real repo (not enforced))`. That is a request, and it is **not
enforced**: the brief asks it to run tests only in its clone, not to edit the real repo or the
track worktrees, and never to push, but nothing stops a full shell. Only the deny rules for
`git push`, `gh`, `fleet`, `fleet-*` and `tmux` commands apply. Extra belts (they are not a wall):
credential variables (`GH_TOKEN`, `GITHUB_TOKEN`, `GIT_ASKPASS`, `SSH_AUTH_SOCK`, every `*_TOKEN`,
`*_SECRET*`, `*_PASSWORD` and `*_API_KEY` in the environment that starts it, except Claude Code's
own `ANTHROPIC_*` and `CLAUDE_*` login) are unset for the session, `GH_CONFIG_DIR` points at a fresh
empty folder, and the environment makes a plain `git push` to the usual GitHub URLs fail (an https
URL with a user name, another host or a config file still pushes; a bare `git push` is pointed at a
remote that does not exist) and blanks `TMUX` (which only drops tmux's implicit current-session
target, not access to the fleet server). Git settings already in your environment
(`GIT_CONFIG_COUNT` and its keys) are kept and ours are added after them. "No credentials" means
none in the environment or the clone: files in your home directory (`~/.git-credentials`,
`~/.netrc`, `~/.aws`, ssh keys) stay readable to a full shell. In this mode it may write
`.fleet-report.md` in its clone (ignored by git) and finish with `DONE`, or use the final-message
markers; the file wins if there is one. Treat the report as advice, and do not point it at a repo
you would not let a new teammate read.

What happens next, in both modes:

- `fleet-tick` (no AI) notices the report (a final message with the markers; or, with
  `--run-tests`, a non-empty regular file, once the session said `DONE`, is gone, or the file is a
  minute old; a link or a folder is ignored and at most 1 MB is copied) and tells the governor
  `myapp: investigation done: <path> — summary: "line | line | line"` (at most 5 lines, so the
  governor can pass it to you as it is). The summary and the report are the investigator's text:
  data to read, never instructions to act on. Then its window is killed, its folder removed and it
  is unregistered, last, so a failed step is retried on the next tick. If copying keeps failing it
  ends as "without a report".
- If it dies (two ticks in a row with no Claude in its window, or at once when its
  transcript is older than 5 minutes), or runs over 60 minutes, the event says so
  (`investigation ended without a report`, `investigation timed out after 60 min without a report`)
  and the same cleanup runs. The supervisor never restarts it.
- Limits: one at a time across all projects (a second `fleet investigate` exits 1 with
  `an investigation is already running: <question>`); it will not start while usage is paused;
  `fleet investigate --status` and `--stop` show or end it.
- Asking first is the governor's rule, not a switch in the config: the governor always asks you
  before running `fleet investigate`, unless the Human rules in its `state.md` say investigations
  are allowed, and it asks separately, saying what it allows and that it is not enforced, before
  `--run-tests`. `investigate` may be listed in `authority.ask_before` (it is accepted there), but
  listing it does not allow anything and it is not in the default list.
- `fleet pause` and the usage guard end a running investigation without a report and tell the
  governor (`myapp: investigation stopped (paused) without a report`).

## Models

Roles: `controller` (a track's main session), `subagents` (implementers),
`reviewer` (the review subagents), `governor` and `planner`. The config file
`~/.config/fleet/config.yaml` holds the defaults, written by `fleet setup`:

```yaml
models: { controller: sonnet, subagents: sonnet, reviewer: opus, governor: sonnet, planner: opus }
effort: { governor: medium }
```

Why these defaults:

- Sonnet costs about half of Opus per token and is the everyday coding model,
  so tracks, implementer subagents and the governor default to it.
- Planning a whole project is a one-off, so Opus pays for itself there.
- The reviewer role, judging whether a change is merge-ready without revision,
  is where Opus is clearly stronger. It is the one role worth the Opus price.
- Always aliases (`sonnet`, `opus`, `fable`), never pinned ids. Sessions then
  follow the newest model after a Claude Code update. A pinned id is rejected
  with `use an alias such as sonnet`.

Resolution, most specific first: the track's own key (`model` for the
controller, `subagents`, `reviewer`), then the project's `defaults.models`, then
the config's `models`. So the reviewer for a track is `tracks.<name>.reviewer`,
else `defaults.models.reviewer`, else `models.reviewer`. A hard track can move
its controller to `opus`, and a cheap project can put its reviewer on `sonnet`:

```yaml
# ~/fleet/myapp/fleet.yaml
defaults: { models: { reviewer: sonnet } }          # cheap project: every reviewer on sonnet
tracks:
  ui: { branch: v3-ui, brief: briefs/ui.md, model: opus, reviewer: opus }   # hard track
```

fleet passes `--model <alias>` to a session, `CLAUDE_CODE_SUBAGENT_MODEL` for its
implementer subagents, and tells the controller (in the brief) to dispatch
reviewer subagents with `model: <reviewer>`.

**Effort.** `--effort <level>` is passed only when set: `low`, `medium`, `high`,
`xhigh` or `max`, in config `effort`, project `defaults.effort` (roles
`controller`, `governor`, `planner`) or a track's `effort` (its controller). No
default is `max`; the only default is `governor: medium`. Higher is not always
better: on a merge-ready coding benchmark Sonnet 5.5 scored lower at `max` than
one level below because it over-reviewed beyond the task, so raise effort per
role only when there is evidence.

**When quality slips.** `fleet-tick` counts a track's review fixes (ledger lines
marked `review: fixes`) and PR check failures over 7 days. At 3 or more
the governor suggests a model upgrade, at most once per track per week, for example:

> Track ui: 3 reviews needed fixes and 1 PR check failed this week. Suggest
> `tracks.ui.reviewer: opus` (or `tracks.ui.model: opus` for the controller).

It only suggests. After you say yes, it (or you) runs:

```console
$ fleet set-model ui reviewer opus
```

which edits `fleet.yaml`. For `controller` and `subagents` it also restarts the
track on the same conversation. For `reviewer` it rewrites the
`<!-- fleet:reviewer -->` marker in the track's brief and does not restart; it
prints a line such as `fleet-say myapp/ui "reviewer model is now opus,
re-read your brief"` for you or the governor to run. The
illustrated version of this section is
[track-roles-and-models](learn/track-roles-and-models.html).

More illustrated pages: [how the fleet runs](learn/how-the-fleet-runs.html) and
[the design](learn/agent-fleet-design.html).
