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
