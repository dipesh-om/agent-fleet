# slugify

A tiny library that turns titles into URL slugs, plus a command-line wrapper.

    slugify("Hello, World!")  ->  "hello-world"

## Task 1: core

`lib/slugify.py` exposes `slugify(text, sep="-")`:

- lowercase the text and drop accents (`é` becomes `e`);
- every run of characters that are not letters or digits becomes one separator;
- no separator at the start or the end;
- an empty result stays empty.

Tests live in `tests/test_slugify.py` and run with `python3 -m unittest -q`.

## Task 2: cli (after core)

`lib/cli.py` wraps the function: `python3 -m lib.cli "Hello, World!"` prints
`hello-world`. `--sep _` changes the separator; with no argument it reads
standard input, one title per line. Tests go in `tests/test_cli.py`.
Task 2 uses `slugify`, so it starts only after Task 1 is merged.
