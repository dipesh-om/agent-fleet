# Demo: two tracks, one after the other

A tiny project, `slugify`, with a two-task spec (`spec.md`). `fleet plan` turns it into
two tracks: `core` (the function) and `cli` (a command-line wrapper that needs `core`,
so it has `after: [core]`). `fleet.yaml` and `briefs/` here are what the planner writes.

The output below is real: `tests/test_demo_e2e.py` runs every command against stub
`claude` and `gh` programs and writes it to `screens/` (`FLEET_WRITE_SCREENS=1`).

## 1. Plan

```console
$ fleet plan spec.md --project demo
```

The planner (a Claude session) writes `~/fleet/demo/fleet.yaml` and `briefs/core.md`,
`briefs/cli.md`. To skip it, copy them from this folder and set `repo:` to your clone:

```console
$ mkdir -p ~/fleet/demo && cp -r fleet.yaml briefs ~/fleet/demo/
```

## 2. Launch

Only `core` starts; `cli` waits for `core` to be merged.

```console
$ fleet launch
```

[`screens/launch-1.txt`](screens/launch-1.txt)

```console
$ fleet status
```

[`screens/status-1.txt`](screens/status-1.txt)

## 3. Govern

`fleet-tick` runs every two minutes. It watches the sessions and the pull requests and
hands the governor a batch of events. Here `core` has finished and opened PR #1
(`--dry-run` prints the batch instead of delivering it):

```console
$ fleet-tick --dry-run
```

[`screens/tick-dry.txt`](screens/tick-dry.txt)

## 4. Merge

Before you merge, trial-merge the PR into a throwaway worktree and run the checks:

```console
$ fleet-verify 1
```

[`screens/verify.txt`](screens/verify.txt)

Then merge it yourself (`gh pr merge 1`). The fleet never merges.

## 5. The waiting track starts

```console
$ fleet status
```

[`screens/status-2.txt`](screens/status-2.txt)

```console
$ fleet launch
```

[`screens/launch-2.txt`](screens/launch-2.txt)

`core` keeps its session, `cli` gets a worktree and a session of its own.
