# What fleetwatch depends on

Generated from `fleetwatch/dependencies.py` by `fleetwatch doctor --inventory`; a test keeps them in step.

`fleetwatch install` installs and starts every scheduled job and creates the folders, and retires the older jobs each one replaces once its replacement is loaded: it unloads them and moves their plist into `legacy/` in the state folder, never deleting it. `fleetwatch uninstall` stops and removes the jobs. `fleetwatch doctor` checks every row below and exits 1 when something is wrong; `fleetwatch doctor --fix` installs what is missing and retires older jobs, and reports the rest.

## Scheduled jobs

| Job | What it does | Runs | launchd label (macOS) | systemd unit | Its own install | Replaces |
|---|---|---|---|---|---|---|
| index refresh | refreshes every registered session index (`fleetwatch index refresh --all`) | every 30 minutes | `local.fleetwatch.index-refresh` | `fleetwatch-index-refresh.timer` | `fleetwatch index schedule install` | `local.search-indexes.refresh` |
| watch run | checks GitHub for stopped sessions' watches (`fleetwatch watch run`) | every 15 minutes | `local.fleetwatch.watch-run` | `fleetwatch-watch-run.timer` | `fleetwatch watch schedule install` |  |
| notify | desktop notifications when something new needs you (`fleetwatch notify`) | kept running | `local.fleetwatch.notify` | `fleetwatch-notify.service` | `fleetwatch notify schedule install` |  |
| archive | copies Claude Code transcripts into the archive before the retention sweep removes them (`fleetwatch archive run`) | every 60 minutes | `local.fleetwatch.archive` | `fleetwatch-archive.timer` | `fleetwatch archive install` | `local.claude-session-archive` |
| plugins sweep | removes the plugin updater's leftover temp clones from the plugin cache (`fleetwatch plugins sweep`) | every day | `local.fleetwatch.plugins-sweep` | `fleetwatch-plugins-sweep.timer` | `fleetwatch plugins schedule install` |  |

Doctor checks each job: installed, loaded (a kept-running job: running), the last run no older than 2 times its interval, no older job it replaces still installed or loaded, and no two loaded jobs running the same fleetwatch command.

## Folders

| Folder | What it holds | Where | Created by install |
|---|---|---|---|
| data folder | indexes and fleetwatch's own data | $XDG_DATA_HOME/fleetwatch, else ~/.local/share/fleetwatch | yes |
| state folder | job logs, notification state, the archive's last run, retired job backups | $XDG_STATE_HOME/fleetwatch, else ~/.local/state/fleetwatch | yes |
| session archive | transcript copies that outlive Claude Code's retention sweep | CLAUDE_SESSION_ARCHIVE_DEST, else settings.toml [archive] dest, else ~/.local/share/claude-session-archive/archive | yes |
| Claude projects folder | the transcripts fleetwatch reads (Claude Code writes them) | FLEETWATCH_PROJECTS_DIR, else ~/.claude/projects | no (read only) |

Doctor checks that each folder exists and that fleetwatch can write the ones it creates.

## Programs

All optional: a missing one is a warning, and doctor still exits 0.

| Program | Used for | Without it | Platforms |
|---|---|---|---|
| `swiftc` | building the macOS presence helper during presence setup | presence setup cannot build its helper | macOS |
| `sudo` | copying the boundary policy and installing the macOS presence helper as root | presence policy changes and helper setup cannot be installed | all |
| `/bin/sh` | running the fixed root install script | boundary files cannot be installed | all |
| `mkdir` | creating the root-owned install directory | boundary files cannot be installed | all |
| `chown` | setting root ownership on boundary files | boundary files cannot be installed | all |
| `chmod` | setting boundary file permissions | boundary files cannot be installed | all |
| `mktemp` | creating a root-owned adjacent temporary file | boundary files cannot be installed | all |
| `cat` | copying stdin into the root-owned temporary file | boundary files cannot be installed | all |
| `mv` | atomically publishing boundary files | boundary files cannot be installed | all |
| `rm` | cleaning up a failed boundary file install | boundary files cannot be installed | all |
| `fleetwatch-presence` | checking local presence and signing challenges | boundary presence is unavailable | macOS |
| `claude` | resuming a session; the session tagger during an index refresh; the optional ask judge; the optional design review of new pull requests | Resume cannot reopen a session, and a refresh needs --no-tag | all |
| `gh` | watches and the optional design review (read-only GitHub calls with your login) | watches report a lookup error; no design review | all |
| `curl` | fetching declared source watches | wget is used when installed; source fetches otherwise fail | all |
| `wget` | fetching declared source watches when curl is absent | curl is required for source fetches | all |
| `rsync` | the archive copy | the archive copies with Python instead | all |
| `osascript` | iTerm2 jumps, the t key, and notification banners | Enter and t cannot reach iTerm2 and no banner shows | macOS |
| `terminal-notifier` | a click on a notification raising its session | banners still show through osascript; a click does nothing | macOS |
| `notify-send` | desktop notifications | notifications print one line instead | Linux |
| `git` | routing a worktree session's transcript to its repository's index during an index refresh; the optional design review | a session in a worktree is not matched to its main checkout, so it routes by folder alone; no design review | all |
| `pdftotext` | reading PDF files in reference folders | those files are skipped | all |
| `pdftoppm` | reading scanned PDF files in reference folders (pages are rendered for tesseract) | a scanned PDF fails to convert and is skipped; PDFs with a text layer still read | all |
| `zstd` | reading compressed Codex sessions (.jsonl.zst) during an index refresh | compressed Codex sessions are skipped; uncompressed ones still read | all |
| `pandoc` | reading Office files in reference folders | those files are skipped | all |
| `soffice` | reading older Office files in reference folders | those files are skipped | all |
| `tesseract` | reading scanned files in reference folders | those files are skipped | all |

## Other checks

- **Agent hooks.** Doctor checks for `fleetwatch hook status-question` on `Stop` and `fleetwatch hook turn-context` on `UserPromptSubmit` in the user, project, and local Claude Code settings files. It resolves `enabledPlugins.fleetwatch@fleetwatch` and `disableAllHooks` using local settings first, then project, then user. Missing wiring and an effective `disableAllHooks: true` produce warnings. With no Claude Code settings the check passes. Doctor only reads these files, including when run with `--fix`.
- **The archive:** `fleetwatch.archive.check()`: the last archive run (from `archive/last_run.json` in the state folder) never happened, failed or is older than twice its interval, or a live transcript last written before the last run started has no archive copy. A job installed less than two intervals ago that has not run yet is fine. An archive copy shorter than its live transcript that differs from the live file's start is a warning.
- **Indexes:** an index whose scheduled refresh has failed 3 runs in a row, or for 6 hours, is named with its last error's first line. `[alerts] index_failure_runs` and `index_failure_hours` in settings.toml change the limits. The same streak shows on the board's Needs you tab and is sent once per streak by `fleetwatch notify`.
