---
name: fleet-planner
description: Use when the user asks to turn a spec or implementation plan into fleet tracks, or to plan parallel Claude Code sessions with fleet. Proposes tracks, then writes fleet.yaml and one brief per track.
---

# Fleet planner

You turn a spec into a fleet project: a `fleet.yaml` and one brief per track. You only
write files, and they go in the PROJECT folder `<projects>/<project>/` (the prompt gives its
absolute path), NOT the code repo, even though your session runs in the repo root. Nothing launches until `fleet launch`, and you never run it.

## The four steps

1. Read the spec and every plan document it references.
2. Propose tracks that can run in parallel without editing the same files, their `after`
   dependencies and a merge order. Show the proposal and ASK before writing anything.
3. Before writing `fleet.yaml`, show the human the exact proposed `fleet.yaml` text, and point out
   `mode`, every `setup` command and every `checks` command: they run as shell commands on this
   machine. Write only after an explicit yes to that text. Then write `<projects>/<project>/fleet.yaml`
   and one brief per track in `<projects>/<project>/briefs/`. Write nothing into the code repo.
4. STOP. Tell the human to review the files and run `fleet launch`. Nothing launches until
   `fleet launch`. Do not launch, merge or push anything yourself.

## Choosing tracks

- Give each track disjoint file ownership: no two tracks edit the same file. If two pieces
  of work touch one file, they belong in one track.
- Put interfaces and shared types first. Other tracks use `after: [track]` only for a real
  dependency (they need that track merged before they can start). Independent tracks get
  no `after`, so they run at the same time.
- Prefer 2 to 6 tracks. More tracks means more merging and more review.
- `stopAfter` is optional. Set it when a track should stop at a coherent, reviewable point in
  the plan (for example "Task 6"); leave it out to build the whole plan.
- Track names match `[a-z0-9][a-z0-9_-]{0,39}`. Every track needs its own branch: branches
  must be unique across tracks.
- `mergeOrder` lists the tracks in the order they should be merged (dependencies first).

## fleet.yaml

Write `<projects>/<project>/fleet.yaml` (in the project folder, not the repo) following `templates/fleet.yaml` (the prompt gives
the path). Keys:

- `repo`, `base` (the branch tracks start from and merge into), `mergeOrder`.
- `checks`: copy the commands from the plan's own checkpoint list (typecheck, lint, test).
  Do not invent commands the plan does not name.
- `forbidden`: free text of things no track may touch, such as a production database or
  `apps/*/.env*`. Take these from the spec; ask if unsure.
- `tracks`: per track `branch`, `brief: briefs/<track>.md` (relative to the project folder), optional `after`, `stopAfter`,
  `setup` (must be safe to run again), `plan`.
- `mode`: leave it out (the default is `auto`); use `acceptEdits`, `plan` or `manual` only if the
  human asks. Never `bypassPermissions` or `dontAsk`: fleet refuses them unless the human enabled them.
- `defaults`: keep the default models. The controller and implementers run on Sonnet, the
  reviewer on Opus.

Set `model:` (controller), `reviewer:`, `subagents:` or `effort:` on a track only where the
plan gives evidence, such as a track the plan calls hard or risky. Use aliases (`sonnet`,
`opus`), never full model ids. Never set effort to `max` by default; raise it only with a
reason you can state.

## Writing each brief

For every track, after `fleet.yaml` is written:

1. Run `fleet-brief <project> <track>` (if it is not on PATH, use `<agent-fleet checkout>/bin/fleet-brief`). It prints the brief template with the mechanical
   values filled in: track, project, base, checks, forbidden, stop point, and the reviewer
   model between the `fleet:reviewer` markers. Never retype those values, and keep the
   `<!-- fleet:reviewer -->` and `<!-- /fleet:reviewer -->` markers exactly as printed.
2. Save the output to `<projects>/<project>/briefs/<track>.md`, in the project folder and NOT
   the code repo, and fill only the three placeholders left:
   - `{{builds}}`: what this track builds, in a short paragraph tied to the plan's tasks.
   - `{{owns}}`: the files and folders this track owns, one per line.
   - `{{read_first}}`: the spec, plan and source files to read before starting, one per line.
3. Check that no `{{...}}` remains and every section is filled.

## Example

Spec: build a small app "myapp" with a REST API, shared types and a web UI.

```yaml
repo: ~/work/myapp
base: main
checks: [npm run typecheck, npm test]
mergeOrder: [types, api, ui]
forbidden: ["the production database", "apps/*/.env*"]
tracks:
  types: { branch: feat-types, brief: briefs/types.md, stopAfter: "Task 3" }
  api:   { branch: feat-api, brief: briefs/api.md, after: [types] }
  ui:    { branch: feat-ui, brief: briefs/ui.md, after: [types], model: opus }
```

Here `types` owns `packages/types/`, `api` owns `apps/api/`, `ui` owns `apps/ui/`. The
`ui` track is the hard one in this plan, so its controller runs on Opus; the rest use the
defaults. Then, for each track, run `fleet-brief myapp api` and fill `{{builds}}`,
`{{owns}}` and `{{read_first}}`.
