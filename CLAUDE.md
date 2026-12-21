# fleetwatch: notes for agents

**This repository is public, and its users are not its maintainer.** Design every change for a
stranger who runs a different chat tool, a different tracker and a different folder layout.

## Nothing personal in the design

Nothing specific to one person's tools, paths, names, sessions or workflows enters the repository:
not in code, defaults, tests, fixtures, comments, docs or commit messages.

- No default that points into a private folder (a notes folder, a methodology library, a folder
  under the home `.claude/` that Claude Code itself does not write).
- No program run by name unless `fleetwatch/dependencies.py` declares it as a `Tool`, so
  `fleetwatch doctor` can report it missing, except the operating-system basics exempted in
  `scripts/leak_check.py` (`ps`, `launchctl`, `systemctl`, `textutil`, and `fleetwatch` itself).
- No behavior keyed to one team's naming habits or one repository's workflow.

**Extend instead:**

- a read of someone's own tools or data: a persona module the user opts into
  (`examples/persona-modules/`), never a built-in;
- a path or a preference: a `settings.toml` key or an environment override, default empty or
  generic;
- a workflow: an example, using public tools and fictional names (`example-org/widget`, `alex`,
  `/Users/alex/...`, `example.com`).

**The test:** would a stranger with a different chat tool, tracker and folder layout get correct
behavior with no edits?

## Before you post anything

Before posting an issue, a pull request body or a comment, write it to a file and run:

    python scripts/leak_check.py --text FILE

Post from the file only on exit 0. No home paths, private names, session names or internal
document names.

## Tests and fixtures

Fictional names and paths only. Every test runs in a temp HOME with temp config, state and data
folders; never the real `~/.config/fleetwatch`, `~/.local/share/fleetwatch`, `~/.claude` or the
launchd and systemd folders.

## For reviewers

Personal-workflow coupling is a design defect, not a style note: HIGH when it ships as a default
that reads or writes a private path or runs an undeclared program, MEDIUM otherwise.

## Commands

    ruff check .
    FLEETWATCH_NO_MIGRATE=1 python -m unittest discover -s tests
    python scripts/leak_check.py

`CONTRIBUTING.md` has the setup, the pre-push hook and the private term list.
