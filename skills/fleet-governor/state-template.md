## Human rules (read first)
<!-- fleet:rules -->
<!-- /fleet:rules -->

### Standing rules from chat
- (rules the human gave in chat, one per line, e.g. `check with me before restarting ui` or
  `you may launch tracks tonight, until 2026-10-01 07:00`; delete a rule when it expires)

# Governor state

Keep this file to about 150 lines. Rewrite it after anything important. Move older
history to `~/fleet/governor/log/<date>.md`. Repeat the sections below for each project.

## Waiting on you
1. (decision, what it blocks: N tracks; A) ... B) ... My pick: X, because ...)

## Project: <name>

### Merged
- (track, PR number, date)

### Next to merge
- (the track that is next in `mergeOrder`, and what it still waits for)

### Tracks
- <track>: progress <done>/<total> tasks, current step: <what it is doing now>

### Waiting on the human
- (question asked, when, which tracks are waiting on the answer)

### Nudges used
- <track>: <count> for the current problem, last at <HH:MM>

### Models
- suggested: (track, role, alias, date; the human has not answered yet)
- applied: (track, role, alias, date; the human said yes)
