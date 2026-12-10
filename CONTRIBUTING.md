# Contributing to fleetwatch

Thanks for helping. Small, focused changes are the easiest to review.

## Set up

```bash
git clone https://github.com/daniel-pittman/fleetwatch.git
cd fleetwatch
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[memory,test]"
pip install ruff
```

The `search` extra installs sentence-transformers and torch. Tests do not need it:
they build their indexes with the TF-IDF backend and never download a model.

The document-format check uses `pandoc`, `tesseract` and a stand-in for `soffice`. Install
`pandoc tesseract poppler` with Homebrew or `pandoc tesseract-ocr poppler-utils` on Debian
and Ubuntu. The check reports any missing required program and skips when one is absent.
CI sets `FLEETWATCH_REQUIRE_DOC_TOOLS=1` so missing required programs fail the check.

Tests must use an in-process fake through `fleetwatch.runner` for command results,
or reuse `tests/shared_executables.py` when they must cross a real process boundary.
Never write, chmod, launch, and delete a new executable per test. Keep case
behavior in environment variables or argument files, and let the shared fixture
remove its executable folder only at process exit. `test_stand_in_guard.py`
checks executable creation sites in test source.

To exercise real LibreOffice conversions, install LibreOffice and make sure `soffice` is on
`PATH`. Then run `FLEETWATCH_TEST_REAL_SOFFICE=1 python -m unittest tests.test_indexer_checks.IndexerChecks.test_doc_formats`.

## Before you open a pull request

```bash
ruff check .
FLEETWATCH_NO_MIGRATE=1 python -m unittest discover -s tests
python scripts/leak_check.py
```

All three must pass; CI runs the same commands, the suite on Python 3.11 to 3.14, on Linux and macOS.
Add tests for new behavior and bug fixes.
For boundary policy changes, test trust with a temporary policy path and stub the sudo copy;
never install a policy file during tests. Run the relevant guard and index tests before review.
Patch `policy._system_path()` and `data._identity_sessions_dir_override` in process; environment
overrides cannot replace enforcement paths. Stub the stdin installer and keep tests away from sudo.
Presence tests use a software signing stand-in and never invoke a real authentication prompt.
The macOS helper may be compiled and its non-prompting `can-evaluate` verb checked locally.
For index ownership changes, test direct owners and orphan claims with session records and
registry files under a temporary HOME, including each refusal rule. Check whether a transfer
would change read access across the whole registry, and keep refused drop-ins byte-identical.
For source watches, test canonical output paths against every ownership form, use a temporary
HOME for state and owner approval settings, and inject fetchers when loopback is unavailable.

## Keep the docs current

A change is done when the docs say what the code now does. In the same pull request, update
everything the change affects: the README, command help and usage text, this file and
SECURITY.md, and `docs/` (`docs/how-it-works.md`). If the change alters a screen, retake
its screenshots with `scripts/capture_screenshots.py` (it runs the board in `--demo` mode, so
only fictional data appears).

## Nothing personal in the design

fleetwatch has users other than its maintainer. Nothing specific to one person's tools, paths,
names, sessions or workflows enters the repository:

- no default that points into a private folder (a notes folder, a methodology library, a folder
  under the home `.claude/` that Claude Code itself does not write);
- no program run by name unless `fleetwatch/dependencies.py` declares it as a `Tool`, so
  `fleetwatch doctor` can report it missing;
- no behavior keyed to one team's naming habits or one repository's workflow.

Extend instead: a persona module the user opts into for a read of their own tools
(`examples/persona-modules/`), a `settings.toml` key or an environment override for a path or a
preference, and an example with public tools and fictional names for a workflow.

The test for any line you add: would a stranger with a different chat tool, tracker and folder
layout get correct behavior with no edits? Reviewers treat a miss as a design defect, not a
style note.

The leak check's `coupling` category catches two shapes of it: a path under the home `.claude/`
outside Claude Code's own folders and files, and a program a `fleetwatch/` module runs that is
neither a declared `Tool` nor an operating-system basic.

**Before you post** an issue, a pull request body or a comment, write it to a file and scan it,
then post from the file only when the check exits 0:

```bash
python scripts/leak_check.py --text body.md     # or: ... --text - < body.md
```

It prints `line N: <category>` for each hit, with private terms redacted.

## No personal data

This repository is public. Tests, fixtures, docs and examples use fictional names
only: made-up people, projects and session names, paths under a placeholder user
(`/Users/alex/...`), and `example.com` addresses. Never paste a real session name,
transcript text, home directory, email address, cloud-drive path or token.

`tests/test_leak_check.py` fails the suite when a tracked file holds a home path, an
email address outside `example.*` or `noreply`, a cloud-drive path fragment, or a
key or token shape. To add your own names to the check without putting them in the
repository, write them one per line in a text file outside the repo and point
`FLEETWATCH_LEAK_TERMS` at it.

### Pre-push hook

The hook runs the same check, with your private list, over the tracked files and the
messages, added lines and author and committer addresses of the commits you are pushing:

```bash
ln -sf ../../scripts/pre-push .git/hooks/pre-push
```

### Private term lists

`scripts/leak_check.py` reads the private list from `FLEETWATCH_LEAK_TERMS`, or from
`~/.config/fleetwatch-leak-terms.txt` when that file exists, in every mode. The list stays
on your machine: CI never sees it and applies the public rules only. The script scans the
repository of the current folder, or the one `--root PATH` names.

Write one entry per line. `#` starts a comment. Plain entries match substrings
case-insensitively. Prefix an entry with `word:` to require non-word characters or the
start or end of the line around the term. For example, `word: pebble` matches `Pebble`
and `(pebble)`, while a plain `pebble` entry also matches `pebbles`.

Add `allow example-org/widget: pebble` to exempt `pebble` in `example-org/widget`.
The exemption applies to both plain and `word:` entries for that term. Use
`--text body.md --repo example-org/widget` to identify the target when scanning a
body. The pre-push hook uses Git's push destination URL for its tracked-file,
`--messages`, and `--history` scans. Those scans use the checkout's `origin` remote
when run without a push URL. The term applies as usual when the target is another
repository or is unknown.

Set `FLEETWATCH_LEAK_EXTRA_TERMS` to add files in the same format. Separate paths
with `os.pathsep`, which is `:` on macOS and Linux and `;` on Windows. The variable
defaults to an empty list of files. The script warns once for each missing extra file
and continues scanning with the available sources.

## What runs on a pull request

- **CI** runs ruff, the leak check and the full test suite. The `CI gate` check summarizes
  it. The leak check scans the tracked files and, on a pull request, the messages and author and
  committer addresses of its commits. Commit with your GitHub `noreply` address (GitHub's email
  settings) so your own address does not fail it. The pre-push hook also scans each commit's
  added lines, so a line added and later removed is caught before it is published.
- **Code review**: a Semgrep (OSS) scan and the CI result are posted as comments, then
  Claude reviews the diff and comments with findings. It flags source changes that
  arrive without tests. Treat its findings like any reviewer's. The review is advisory
  and does not block a merge. The reviewer can read and search the checkout and
  comment on the PR, and nothing else: it has no shell, and it cannot edit files, push, or
  reach the web. Comments from anyone without write access never reach it. It cannot
  authenticate on a pull request from a fork, and it skips any pull request whose author lacks write access, so a maintainer reviews those locally. Dependabot pull requests skip it too. It runs
  only when a pull request is opened or updated; there is no manual trigger. A pull request
  that edits `.github/workflows/claude*.yml` gets no Claude review (the action skips
  workflows that differ from the default branch's), so the change lands by administrator
  override.
- **`@claude`**: a maintainer or collaborator can mention `@claude` in an issue or PR
  comment to ask a question about the code. It runs only when the commenter and the
  author of the issue or PR both have write access, and never on a fork's pull request. It is
  read-only: it reads and searches the checkout and replies, and it cannot edit files, run
  shell commands, or push. It ignores everyone else, and comments in the thread from people
  without write access are not shown to it.

A first-time outside contributor's workflow run needs a maintainer's approval before it starts.

## Reporting bugs and vulnerabilities

Open an issue with steps to reproduce. For a security problem, do not open an
issue: follow `SECURITY.md`.

## Branches

Open pull requests against `develop`. `main` holds released code.
