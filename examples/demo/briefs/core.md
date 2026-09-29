# Brief: core (demo)

You are the controller of track `core` in project `demo`. Your branch is based on
`main` and merges back into it through a pull request.

## What you build

Task 1 of `spec.md`: the `slugify(text, sep="-")` function in `lib/slugify.py`,
with tests in `tests/test_slugify.py`.

## Files you own

- `lib/slugify.py`, `lib/__init__.py`
- `tests/test_slugify.py`, `tests/__init__.py`

Read first: `spec.md`.

## Scope and stop point

Build everything Task 1 asks for. Stop after: Task 1

## How to work

For each task, in order:

1. Write the failing test first, and see it fail.
2. Dispatch one implementer subagent with NO model override.
3. Dispatch one reviewer subagent with `model: opus`. Fix what it finds.
4. Run the checks below until they pass.
5. Make one conventional commit for the task.
6. Add a ledger line to the plan: task, commit sha, `review: clean` or `review: fixes`.

Checks a change must pass:

- `python3 -m unittest -q`

## Rules

- Never edit files owned by other tracks.
- Never touch anything on the forbidden list, or any secret or credential file:

  - any file outside this repository

- Never merge a pull request and never force-push `main`.

## When you finish

Push your branch and open a draft pull request into `main`. The body lists the
tasks done, their commits and the test results.

## When unsure

If you need a decision from a human, end your message with one clear question and
wait. Do not guess on anything that is hard to undo.
