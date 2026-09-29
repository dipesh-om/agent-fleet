# Demo: two tracks, one after the other

A tiny project, `slugify`, with a two-task spec (`spec.md`). `fleet plan` turns it into
two tracks: `core` (the function) and `cli` (a command-line wrapper that needs `core`,
so it has `after: [core]`). `fleet.yaml` and `briefs/` here are what the planner writes.

What is in this folder:

- `spec.md` is the input. Nothing else here goes into your repository.
- `fleet.yaml` and `briefs/` are the planner's output (step 1 shows how to skip the planner).
- `lib/` and `tests/` are the finished work of the `core` track, the content of its
  pull request. They are here for reading and for checking that the tests pass. Do not
  copy them into your repository: the `core` track writes them itself.

The screens below are real: `tests/test_demo_e2e.py` runs every command against stub
`claude` and `gh` programs, compares the output with `screens/*.txt` and fails on any
difference (`FLEET_WRITE_SCREENS=1` rewrites them). A test also checks that the blocks
in this file equal those files. The stubs stand in for live sessions and GitHub, so
the states shown are what the fleet reports, not what a real model would type.

## 0. A fresh repository

The project needs its own git repository whose `main` holds only the spec, and a
GitHub remote (the fleet lists and watches pull requests with `gh`):

```sh
mkdir -p ~/src/slugify && cd ~/src/slugify && git init -b main
cp /path/to/agent-fleet/examples/demo/spec.md . && git add spec.md && git commit -m "add spec"
gh repo create slugify --private --source . --push
fleet-trust ~/src/slugify
```

`fleet-trust` marks the folder as trusted for Claude Code so the track sessions do
not stop at the trust prompt.

## 1. Plan

`fleet plan` finds the repository from the spec's folder, so run it on the spec
inside the fresh repository:

```sh
fleet plan spec.md --project demo
```

The planner (a Claude session) asks you questions and writes `~/fleet/demo/fleet.yaml`
and `~/fleet/demo/briefs/{core,cli}.md`. To skip it, copy the shipped files and check
that `repo:` in `fleet.yaml` points at your clone (`~/src/slugify`):

```sh
mkdir -p ~/fleet/demo && cp -r /path/to/agent-fleet/examples/demo/{fleet.yaml,briefs} ~/fleet/demo/
```

## 2. Launch

Only `core` starts; `cli` waits for `core` to be merged.

```console
$ fleet launch
checks for demo: python3 -m unittest -q
core: started
cli: waiting (after: core)
```

```console
$ fleet status
track  state    tasks  PR  last
core   idle     -      -   -
cli    waiting  -      -   after: core
```

## 3. Govern

`fleet-tick` runs every two minutes (a systemd timer, or launchd on macOS). It watches the
sessions and the pull requests and hands the governor, a session that is always running
next to the tracks, a batch of events. That is why the dry run below says it would sync
2 registered sessions: the `core` track and the governor. Here `core` has finished and
opened PR #1 (`--dry-run` prints the batch instead of delivering it):

```console
$ fleet-tick --dry-run
dry run: would sync 2 registered sessions and restart any that stopped (skipped)
dry run: would run the usage guard (claude -p /usage, at most every 10 min; skipped)
[event 09:14] 2 changes
- demo/core: finished: "All done. Draft PR #1 is open."
- demo/core: PR #1 opened
```

## 4. Merge

Before you merge, trial-merge the PR into a throwaway worktree and run the project's checks:

```console
$ fleet-verify 1
✓ fetch
✓ worktree
✓ merge
✓ python3 -m unittest -q
✓ secrets
✓ process — 0 refusals
✓ cleanup
✓ files (4)
  lib/__init__.py
  lib/slugify.py
  tests/__init__.py
  tests/test_slugify.py
```

Then merge it yourself (`gh pr merge 1`). The fleet never merges.

## 5. The waiting track starts

Once GitHub reports the PR merged, `cli` is no longer waiting. Its state reads `down`
because it has no session yet, and `core` reads `finished` because its last message
says the work is done.

```console
$ fleet status
track  state     tasks  PR  last
core   finished  -      #1  5m ago
cli    down      -      -   -
```

```console
$ fleet launch
core: already running
cli: started
```

`core` keeps its session; `cli` gets a worktree and a session of its own, started
from the merged `main`.
