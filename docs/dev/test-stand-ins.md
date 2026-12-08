# Test executable stand-ins

This audit covers executable files made by tests on `tranche/1.10`. Counts are
per test invocation; a range means only some tests in the module create the
file. The source scan covered every Python file under `tests/` for `chmod`,
`fchmod`, executable modes, shebangs and mode-preserving copies, then read each matching creation site.
It did not read unrelated test bodies line by line, shell files outside the
matching sites, or the full suite's runtime trace. The coordinator runs
`scripts/dev/count_stand_ins.py` on the full suite for measured totals.

| Test file or helper | Command represented | New executables per test | Removed in per-test cleanup? | Class |
| --- | --- | ---: | --- | --- |
| `test_archive.py` | `rsync` | 0 or 1 | Yes | a |
| `test_ci_workflow.py` | `brew`; `pandoc`/`soffice`/`tesseract`/`pdftotext`/`pdftoppm`; copied `pre-push` and `leak_check.py` | 0 or 1 brew; 0 to 5 document tools; or 2 copied hooks | Yes | b: shell workflow |
| `test_indexer_checks.py` | `soffice`, `pandoc`, `tesseract` | 0 to 2 | Yes | b: standalone check process |
| `test_persona_board.py` | configured persona module | 1 | Yes | a |
| `test_persona_examples.py` | `gh` for example modules; copied example modules for the engine contract | 1 to 3 | Yes | b: example module contract |
| `test_persona_modules.py` | configured persona module; extra copies in permission and multi-module cases | 1 to 3 | Yes | b: persona module contract and CLI |
| `test_presence.py` | software signing helper, sometimes a second path for trust tests | 1 or 2 | Yes | a |
| `test_presence_guard.py` helper `standin()` (also used by `test_handover.py` and `test_index_transfer.py`) | software signing helper | 1 | Yes | a |
| `test_resume.py` | `claude`, `osascript`, `fleetwatch` in shell and CLI tests | 0 to 2 | Yes | a for direct logic, b for shell/CLI and exec lock contract |
| `test_routing.py` helper `make_fake_git()` | `git rev-parse` | 0 or 1 | Yes | a |
| `test_workflows.py` | `gh`, sometimes `git` | 1 or 2 | Yes | b: shell workflow |

The `test_persona_modules.py` permission cases deliberately change executable
bits and rewrite a module to test trust rejection. Those operations are part of
the process contract, so they need a distinct solution from a runner fake.
Directory permission changes and non-executable file modes in `test_policy.py`,
`test_settings_edit.py`, `test_bulletin.py` and `test_refresh_reconcile.py`
are not executable creation. `tests/standin.py` writes data files only;
`tests/fake_gh.py`, `tests/fake_gh_rest.py`, `tests/fake_launchctl.py` and
`tests/persona_fixtures/scenario.py` are source fixtures, not generated files.

## Measurement

Run the tool with a temporary HOME, from the project's virtual environment (see CONTRIBUTING.md):

```bash
HOME="$(mktemp -d)" python -P scripts/dev/count_stand_ins.py
```

It uses the same `unittest` discovery pattern as `python -m unittest discover
-s tests`. Positional test file paths limit a development run to named modules.
It counts executable `os.chmod` calls and `os.open` creations with executable
mode, launches of written or temporary programs, and deletion of tracked
executables. The process audit hook cannot see inside child processes; those
children are counted when launched by the parent, not for their own child
launches. The hook attributes events to the active `unittest.TestCase` module.

The process boundary tests are `test_ci_workflow.py`, `test_indexer_checks.py`,
`test_persona_examples.py`, `test_persona_modules.py`, the shell and CLI classes
in `test_resume.py`, and the shell workflow classes in `test_workflows.py`.

## Shared process fixture

`tests/shared_executables.py` owns one unique folder per test process. Each
fixed script is written and made executable once. Tests pass case data through
environment variables, JSON files, or script arguments. Tests that need an
isolated `PATH` create symlinks to the shared scripts. Per-test cleanup removes
those links and data files only. The fixture folder is removed at process exit,
after synchronous children and registered child cleanups have finished.

The process-boundary tests named above use this fixture. Persona permission
tests change the mode of the shared module through `set_mode()`, which checks
that the path belongs to the fixture. They restore its owner-executable mode
when a test ends. No test rewrites or removes that module while a child runs.
The board tests only inspect module configuration and use an in-process path
trust response; archive, routing, and presence logic tests use runner fakes.

`test_stand_in_guard.py` parses every Python test source with `ast`. It rejects
new executable `chmod` and `os.open` creation modes, variable mode calls, and
mode-preserving copies outside the shared fixture. Existing directory permission
tests and variable modes known to keep regular files non-executable are pinned
by their exact call expressions. This fails closed for new executable creation
sites while preserving tests of directory trust and regular-file permissions.
