# Setup on your own Mac or Linux laptop

```console
$ git clone https://github.com/<owner>/agent-fleet && cd agent-fleet
$ ./install.sh
$ fleet setup
```

`fleet setup` installs what is missing (git, tmux, gh, python3, PyYAML, Claude
Code) after asking, checks that you are logged in (`claude auth status`,
`gh auth status`; if not, run `claude` then `/login`, and `gh auth login`),
writes `~/.config/fleet/config.yaml` and sets up the always-on scheduler.
`fleet setup --check` only prints the checklist.

**`--yes` skips every question.** `fleet setup --yes` auto-confirms the `sudo`
steps (lingering, packages) and the Claude Code installer, which is fetched and
run as `curl | bash`. Read what `fleet setup --check` lists first, and leave
`--yes` off unless you accept both.

| | Linux | Mac |
|---|---|---|
| packages | `apt` (asks) | `brew` / `pip` (asks) |
| scheduler | systemd user unit `fleet-tick.timer` (60 s after boot, then every 2 min) and lingering, so it runs when nobody is logged in (asks for sudo) | launchd agent `dev.agent-fleet.tick` running every 2 minutes |

**Sleep.** launchd does not run while the laptop sleeps, so on a Mac nothing is
detected, restarted or delivered until it wakes; sessions in tmux resume by
themselves, and the next tick catches up. For work that must go on overnight, use
a server ([setup-remote.md](setup-remote.md)) or keep the machine awake.

Then follow the quickstart in the [README](../README.md). Remote Control lets you
reach the sessions from your phone as long as the laptop is awake and online.

## Before trusting it

The tests run against a stub `claude`, so a few things about the real Claude Code
can only be confirmed by you, once, in a real session before you rely on fleet
unattended:

- the prompt shape and the placeholder text in an empty input box (`❯`, `Try "..."`),
  which fleet reads to decide whether it may type;
- the wording and layout of permission and trust dialogs, which fleet must
  recognise so it never types into one;
- the transcript record shapes under `~/.claude/projects/` (user, assistant and
  queued records) that the detectors and delivery check read;
- that the tmux pane command is `claude` (`comm` is `claude`), which is how a
  running session is told from a shell;
- that `--permission-mode auto` is accepted by your Claude Code version. fleet.yaml `mode` is limited
  to `auto`, `acceptEdits`, `plan` and `manual`; `bypassPermissions` and `dontAsk` (no prompts at all)
  are refused unless `allow_unsafe_modes: true` is set in `~/.config/fleet/config.yaml`. A track's
  `setup` and the project's `checks` run as shell commands: `fleet launch` prints them the first time
  and whenever they change, so read them;
- that the session id stays the same after `/clear`, so a pinned session can be resumed.

If one of these differs, the affected detector or nudge fails safe (does nothing),
but nothing will tell you it is not working.

## Merging pull requests with a noreply identity

fleet never merges: you do. Merge with a noreply identity so your personal address does
not become part of a public repository's history (a merge commit records it for good).

- On GitHub, turn on "Keep my email addresses private" and "Block command line pushes
  that expose my email" in Settings > Emails. Web merges then use your noreply address.
- Locally, set the address before you merge or commit:

  ```console
  $ git config user.email "<id>+<name>@users.noreply.github.com"
  ```

  (`<id>` and `<name>` are on the Settings > Emails page.)

`tests/leak_check.py` flags any commit that is not yet on `origin/main` (else `main`) and
has an author or committer address without `noreply`. Commits already on main are not
re-checked; without either branch it checks every commit and says so.
