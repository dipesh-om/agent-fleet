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
them. Adopt them: fleet then watches each one where it is. One tmux target is
`<session>:<window>`, for example `main:myapp-a`.

1. **Adopt each live session in dry-run.** You need its Claude session id (a
   UUID), its working directory and its tmux window. Adopting starts, restarts,
   renames and types nothing, and refuses if the window does not exist.

   ```console
   $ fleet adopt myapp a --session-id <uuid> --cwd ~/src/myapp-a --tmux-target main:myapp-a
   $ fleet-tick --dry-run          # prints the events fleet would send; sends nothing
   ```

   By default an adopted session is watch-only (`--no-restart`): the supervisor
   never relaunches it and `fleet stop`, `fleet start` and `fleet pause` skip it.
   `--restart` is the opt-in that lets the supervisor run `claude --resume` in
   that same window when Claude has left a bare shell there; it never creates or
   kills the window. `--force` replaces an earlier adoption.
2. **Compare for about an hour.** Run `fleet-tick --dry-run` now and then and set
   its events beside what the old supervisor does for the same sessions
   (finished, asking, stalled...). Fix the project file or the adoption if they
   disagree.
3. **Cut over one session at a time.** Turn the old supervisor off for that
   session first, then let fleet take over: on Linux
   `systemctl --user enable --now fleet-tick.timer` (macOS: the launchd agent
   `dev.agent-fleet.tick`, as in [setup-local.md](setup-local.md)). Check
   `fleet status` afterwards.

**Never let both systems type into the same session.** Two supervisors nudging
one window interleave their text and confuse the agent. Disable the old one for
a session before fleet is allowed to talk to it (before the timer is enabled and
before you use `fleet-say` on it), and keep it disabled.

**Un-adopt** with `fleet adopt --remove myapp a`. It deletes the record only;
the tmux window and the session in it are not touched. It refuses records that
fleet started itself.
