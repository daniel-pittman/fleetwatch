# Changelog

All notable changes to fleetwatch are documented here.

## 1.15.1 (2026-12-28)

The first refresh that rebuilds an index after this update still embeds all of its text. Refreshes are faster from the next one on.

### Changed

- An index refresh embeds only text that is new or changed, and keeps the stored vectors of the rest. After one edited document in a small index, a refresh took 14 seconds instead of 67.
- A build is stopped after 30 minutes without progress, or after 4 hours in all. Before, it was stopped after 30 minutes even while it was advancing, and search could then refuse the index for hours. A custom build command that reports no progress still has 30 minutes in total.
- After `index refresh --all` has gone through every index, it tries those whose build timed out once more.
- After an interrupted refresh, the next one converts only the documents that changed or whose converted file is wrong, instead of all of them.
- `index refresh --full` always rebuilds and embeds everything again, even when no text changed.

### Fixed

- A document filed with `index file` while other privacy rules were in force is converted again at the next refresh, so text the current rules redact no longer stays searchable.
- `index file` no longer leaves a wrong record when two documents' names become the same after redaction.
- A stale converted file ending in `.MD` is removed like any other.

## 1.15.0 (2026-12-24)

### Added

- `fleetwatch hook design-review` reads the design of each pull request a session opens, on GitHub, in the repositories you list under `[design_review] repos`, and gives that session at most three notes. Off until a repository is listed. See [Hooks](README.md#hooks) for what it sends and what to expect.

### Fixed

- A to-do marked done `local only` no longer silences the `status-question` reminder, and `turn-context` no longer counts a to-do that is done or snoozed there as overdue.
- With two status files for one session ID, both hooks read the one the dashboard shows, the newest.
- The dashboard no longer lists a to-do stored with `done: true` as open.

## 1.14.3 (2026-12-23)

### Changed

- With `[hooks] ask_judge` set, the `status-question` reminder stays silent when the ask is already on the session's board. A second short `claude -p` call compares the end of the reply with the open questions and to-dos, so their text is sent to the model too.
- The ask judge no longer takes most optional offers ("if you find the file, send it and I'll add it") for requests.
- A to-do marked done on the dashboard no longer counts as an open item for the reminder.
- `status-question.log` records whether the closing question mark or the judge triggered each reminder.

### Security

- The `search` extra moves to transformers 5.27.1, and `uv.lock` to filelock 4.7.0, for their published advisories.
- Search keeps transformers' new Hub kernels off. From transformers 5.25, loading a model on an NVIDIA, AMD or Intel GPU otherwise downloads and runs compiled code from Hugging Face. Set `USE_HUB_KERNELS=YES` to turn them on.

## 1.14.2 (2026-12-23)

### Added

- `[hooks] ask_judge` names a Claude model that decides whether a reply with no closing question mark still waits on the person, so "please sign in when you have a minute" gets the reminder too. Off by default; each check is one short `claude -p` call. `fleetwatch doctor` reports it.

### Changed

- The `status-question` reminder names requests as well as questions, and points to `status todo add` for something the person must do.
- A session that repeats the same ask word for word, such as one on a timer, is reminded once a day rather than on every turn. The time of the report itself is ignored, and an answered or edited item starts over. A session on a timer (`cadence_min` in its status) that keeps its status current is not reminded again about a board it has already checked, until the board changes or a day passes.

### Fixed

- A routine status write no longer silences the `status-question` reminder. After a session's first turn, only a new or edited question or to-do counts.

## 1.14.1 (2026-12-23)

### Fixed

- Ctrl-K and the `fleetwatch jump` window hide headless Claude Code runs.
- When the old session's records are gone, `fleetwatch handover --from OLD_ID` lets its recorded successor request index transfers and shows the owner's command for protected indexes.
- `fleetwatch status` and `fleetwatch handover` now warn when a takeover keeps an invalid watch, just as `write-status` does.
- Search names invalid mappings in `search_config.yaml`, and `--all` still returns results from healthy indexes.
- `fleetwatch index forget` leaves records and tags intact when an unfinished refresh blocks the command.
- A resumed session shows as live when a killed headless run left a record with the same session ID.

## 1.14.0 (2026-12-21)

### Added

- Typed date shortcuts in the board date picker and `fleetwatch status todo edit --snooze`, including `tomorrow`, compact dates (`YYYYMMDD`), `15 dec`, and local day words.
- Confirmation prompt when a typed snooze date rolls over at local midnight between preview and pressing Enter (`Date changed. Check the preview and press Enter again.`).
- `fleetwatch index transfer --remove-transcripts ID ...` for removing mistakenly added session IDs (owner at a terminal only).
- Support for transferring a single index from a `registry.d/` file that holds multiple entries, preserving sibling entries unchanged with a `.bak` backup.
- Ownership advisories after a status takeover or session ID change: `write-status` warns and adds a board question with the transfer command, carried across repeated takeovers and cleared once transferred; `index status` and `doctor` report untransferred indexes.
- Support for accent-insensitive normalized SHA-256 hashes in index denylists alongside existing lowercased token hashes.
- `--name fleetwatch-index-tagger-<index>` passed to `claude -p` when supported.
- Trailing summary line when `fleetwatch persona commit` fails any module.
- Standard output and error logging (`notify.log` and `notify.err`) in the Linux `fleetwatch-notify.service` systemd unit, matching macOS launchd behavior.
- Journey, invariant, and property-based test suites using Hypothesis (added to the `test` extra), with test executables consolidated into `tests/shared_executables.py`.

### Changed

- Moved PyYAML into base dependencies so source watches run without optional extras; locked PyYAML and Hypothesis.
- Kept iTerm2 tab lookup caches across board snapshots until the terminal set changes or a minute passes, keeping process ownership current and clearing the cache on a failed jump.
- Documented that on recent macOS each new `osascript` process sending an Apple Event consumes a WindowServer port, so persona modules and plugins should not poll with it.
- Refused stale index searches and partial rebuilds (`index forget`, `index file`) after an interrupted refresh until `fleetwatch index refresh NAME` clears the stale state, while keeping live refreshes searchable.
- Mitigated Stop hook transcript lag by checking the status file's `updated` timestamp against the start of the turn before reminding the session.
- Reported disabled hooks as turned off rather than wired in `fleetwatch doctor`.
- Named `bulletin new` in `fleetwatch --help`, added `[bulletin]` to the README Settings section, named `HOME` and `XDG_STATE_HOME` for persona config and state folders, documented duplicate items after `prune --restore` of a carried file, noted the `gh_retry.py` requirement beside example GitHub persona modules, and updated `CLAUDE.md`, `docs/dev/test-stand-ins.md`, and `docs/dev/known-issues.md`.
- Aligned `[board] name_suffixes` descriptions and preview notes in the Settings editor and guide to specify Your to-dos and `--once` timelines.
- Aligned `fleetwatch status todo edit --snooze` help with the date parser (`today` is refused for snoozes and accepted for due dates).
- Refreshed the dependency inventory in `docs/dependencies.md` for terminal sends.

### Fixed

- Revealed folded questions before selecting a send target, resolved parked terminal items by writer ID, distinguished send box targets, and kept named terminals visible.
- Kept parked links consistent in `resume` and `prune`, and explained conversion refusals for missing IDs and merged to-dos within 80 columns.
- Stripped line separators and format controls from board text while preserving emoji joiners (including sequences ending in a left-right arrow).
- Counted silent sessions in Needs you and Sessions group headers, limited Needs you prompt details to matching filters, preserved filtered sort priority and silent counts in the finder, and repainted empty tabs at their first visible width.
- Kept focus on the date input after preview clicks and Tab, checked `today` separately for due dates and snoozes, and waited for confirmation when a midnight rollover changes the typed snooze preview.
- Assigned IDs to new full-write status items, kept the first ID and reassigned later duplicates on write, kept hold decisions consistent, refused stale board writes, and surfaced waiting warnings during previews.
- Refused slug collisions on takeover and carried reminders and validated watches against the replacement while preserving pending source declarations.
- Reconciled unfinished refreshes before serving or partially rebuilding, wrote `build-pending` before corpus writes, and closed the run marker on `SIGTERM`.
- Handled broken single-index configs and partial search failures cleanly in `fleetwatch search --all`.
- Allowed releasing a named presence pin without reading the registry and aligned policy enforcement diagnostics.
- Restored scrubber coverage for hyphenated names, lowercase name syllables, and initials, and bumped the scan rules version.
- Fixed Codex `agent_message` timestamps, cached prefix scans, and held failed rescans.
- Hardened source watch validation, symlink pruning, and outcome states; enforced the retarget hold on manual child stores and marked acked browser follow targets due.
- Recognized `python -m` and `uvx` wrappers for status writes in agent hooks, treated read-only `status scope` as a non-write, and bounded `status-question.log` and turn-context markers.
- Retried transient GitHub read failures (including plain EOF) within the retry budget in example persona modules and bounded the complete read with `timeout_s`.
- Set mode `0o700` when creating parent directories in `tests/shared_executables.py`. (`scripts/leak_check.py` already matches lowercase `popen` calls.)
