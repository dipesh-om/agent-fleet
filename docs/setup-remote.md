# Setup on a remote server

Remote servers are covered here by hand, not by a script; fleet does not create
cloud machines. Once you can log in, install as usual (`./install.sh`, then
`fleet setup`).

## Any SSH server

1. Key-only SSH: set `PasswordAuthentication no` in the SSH daemon config and
   reload it, after confirming your key works.
2. One user runs everything (tmux, the timer, Claude Code, gh). Do not share it.
3. `git clone https://github.com/<owner>/agent-fleet && cd agent-fleet && ./install.sh`, then `fleet setup`.
   Setup enables lingering (asks for sudo) so the timer runs with nobody logged in.
4. Log in once: run `claude` then `/login`, and `gh auth login`.

## GCP VM without a public IP (through IAP)

Replace the placeholders `<project-id>`, `<vm-name>`, `<zone>`, `<network>`.

1. Firewall: allow IAP's range on SSH only.

   ```console
   $ gcloud compute firewall-rules create allow-iap-ssh --project <project-id> \
       --network <network> --allow tcp:22 --source-ranges 35.235.240.0/20
   ```

2. Create the VM with no external address and OS Login enabled
   (`--no-address --metadata enable-oslogin=TRUE`), and give your user the
   OS Login role (`roles/compute.osAdminLogin`) and the IAP-tunnel role
   (`roles/iap.tunnelResourceAccessor`).
3. Connect:

   ```console
   $ gcloud compute ssh <vm-name> --zone <zone> --project <project-id> --tunnel-through-iap
   ```

Known traps:

- gcloud needs Python 3.10 or newer; an older system Python fails in odd ways.
- Pin `127.0.0.1`, not `localhost`. `localhost` can resolve to `::1` and the
  tunnel then refuses connections.
- For many forwarded ports (a dev server per track), do not open one IAP tunnel
  per port. Tunnel port 22 once and forward over SSH:

  ```console
  $ gcloud compute start-iap-tunnel <vm-name> 22 --local-host-port=127.0.0.1:2222 \
      --zone <zone> --project <project-id>
  $ ssh -p 2222 -L 127.0.0.1:3000:127.0.0.1:3000 -L 127.0.0.1:3100:127.0.0.1:3100 <user>@127.0.0.1
  ```

  The plain `ssh` step relies on the OS Login key and username that the earlier
  `gcloud compute ssh` registered for your account, so run that once first.
  Per-track port offsets (`FLEET_PORT_OFFSET`: 0, 100, 200...) keep those ports apart.

## Phone access

Sessions are reached with Claude Code Remote Control from the Claude app or
`claude.ai/code`. Each track appears under its track name, the governor as
`governor`.

- On Team and Enterprise plans Remote Control is off by default: an owner turns
  it on at claude.ai/admin-settings/claude-code. Until then it is accepted
  silently and nothing appears. Check with `/remote-control` inside a session.
- The VM only needs outbound internet; nothing inbound is opened for the phone.
- Trusted Devices: if your organization requires it, register the phone (and
  the machine) as a trusted device before sessions show up.
- "Session creation failed" is usually transient; retry rather than assuming a
  limit.

## Migrating from another supervisor

Already have Claude Code sessions running under some other supervisor, in a tmux
session and windows fleet did not create? Do not rename them and do not relaunch
them. Adopt them: fleet then watches each one where it is. A tmux target is
`<session>:<window>`, for example `legacy:myapp-a`; the window must have exactly one
pane and a name no other window in that session shares. Windows inside fleet's own
tmux session are refused.

The timer that `fleet setup` installs is already on, so an adoption starts
**observe-only**: real ticks detect events for the session and log each one once to
`tick.log` (`observed: myapp/a ...`) but send nothing to the governor, and
`fleet-say` refuses to type into it (`--adopted` overrides, for one message a human
types; the governor is told not to use it, and `fleet-say` refuses it when it runs in the governor's pane, best effort: `env` can hide the pane). This is what keeps the old supervisor and fleet from both driving
the same window while you compare.

0. **Write the project's `fleet.yaml`** listing the track (`fleet plan`, or by hand),
   so fleet-tick, `fleet status` and `fleet-say` know it. With the track present,
   its model, mode and env are copied into the record for a later `--restart`
   relaunch; without it a relaunch is bare (`claude --resume` only).
1. **Adopt each live session.** You need its Claude session id (a UUID), its
   working directory and its tmux window. Adopting starts, restarts, renames and
   types nothing, and refuses if the window does not exist. It warns (does not
   refuse) when no transcript exists yet or no `claude` runs in the pane.

   ```console
   $ fleet adopt myapp a --session-id <uuid> --cwd ~/src/myapp-a --tmux-target legacy:myapp-a
   $ fleet-tick --dry-run          # prints the events fleet would send; sends nothing
   $ fleet status
   track  state                 tasks  PR  last
   a      adopted (watch-only)  -      -   asking, 5m ago [target legacy:myapp-a]
   ```

   Adopted tracks always show in `fleet status`, whether or not the project has a
   `fleet.yaml` (without one they are grouped under the project name of the record; with
   one, the track appears once and keeps its tasks and PR columns). The state is
   `adopted (watch-only)` while observing and `adopted (live)` after `fleet adopt --live`.
   `last` holds any detected event, the age of the last transcript activity and
   `[target session:window]`, the window fleet watches. A window that was replaced or
   closed shows `window changed` or `window gone` there. `fleet status a` adds
   `tmux target:` and `mode:` lines.
2. **Compare for about an hour.** Run `fleet-tick --dry-run` now and then and set
   its events beside what the old supervisor does for the same sessions
   (finished, asking, stalled...). Fix the project file or the adoption if they
   disagree.
3. **Cut over one session at a time.** First disable the old supervisor for that
   session. Only then run

   ```console
   $ fleet adopt --live myapp a            # events reach the governor; fleet-say works
   $ fleet adopt --live myapp a --restart  # also relaunch with --resume if Claude exits
   ```

   `--live` flips only the observing switch (and re-reads model, mode and env from the
   project file if the track is there). The restart setting carries over from the adoption
   unless you pass `--restart` or `--no-restart`. Use `--restart` only after the old
   supervisor is off for that session: a second supervisor relaunching the same
   window is exactly the collision to avoid. Without `--restart` (the default,
   also spelled `--no-restart`) the session stays watch-only and is never
   relaunched. Even with it, the window is never created or killed, and a restart
   is skipped if the window has gone or gained more panes. Enable the timer if it
   is not on yet: `systemctl --user enable --now fleet-tick.timer` (macOS: the
   launchd agent `dev.agent-fleet.tick`, as in [setup-local.md](setup-local.md)).

**Never let both systems type into the same session.** Two supervisors nudging
one window interleave their text and confuse the agent. A window that is closed and recreated under the same name is treated as gone, not as the
adopted one: fleet remembers the tmux window id, and `fleet status` shows `window changed`
(re-adopt with `--force`). Keep the old one
disabled for a session before it goes live in fleet.

Adopted sessions are never stopped or started by fleet: `fleet stop` and
`fleet start` refuse them, and `fleet pause` (or the usage guard) prints
`myapp/a: adopted, not paused` and leaves them running. `fleet push` skips them
(`myapp/a: adopted, not pushed`) because their worktree is not the one fleet
derives; push from their own worktree. `fleet set-model` edits the file only.

**Un-adopt** with `fleet adopt --remove myapp a`. It deletes the record only;
the tmux window and the session in it are not touched. It refuses records that
fleet started itself.
