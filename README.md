<p align="center">
  <img src="docs/images/fleetwatch-logo.png" width="160" alt="fleetwatch logo: a radar scope on a navy rounded square, its sweep lighting one amber blip among teal ones">
</p>

<h1 align="center">fleetwatch</h1>

<p align="center">
  <a href="https://github.com/daniel-pittman/fleetwatch/actions/workflows/ci.yml"><img src="https://github.com/daniel-pittman/fleetwatch/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/daniel-pittman/fleetwatch/releases"><img src="https://img.shields.io/github/v/release/daniel-pittman/fleetwatch" alt="Latest release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/daniel-pittman/fleetwatch" alt="License: MIT"></a>
  <a href="https://doi.org/10.5281/zenodo.24775863"><img src="https://zenodo.org/badge/DOI/10.5281/zenodo.24775863.svg" alt="DOI 10.5281/zenodo.24775863"></a>
  <img src="https://img.shields.io/python/required-version-toml?tomlFilePath=https%3A%2F%2Fraw.githubusercontent.com%2Fdaniel-pittman%2Ffleetwatch%2Fmain%2Fpyproject.toml" alt="Python versions">
</p>

When you run many Claude Code sessions at once, each on its own job and some of them personas that watch a team's channel on a timer, the hard parts are knowing which one needs you and getting back what a session knew before it compacted or ended. fleetwatch is one screen of every session and what it needs from you (stuck permission prompts, questions, overdue and undated to-dos), a way back to the sessions you finished with, and a scrubbed, searchable memory of each session's transcript and reference folders. It runs on one machine, with no service and no account.

<p align="center">
  <img src="docs/images/board.png" width="900" alt="The fleetwatch board on its demo data: Needs you lists Billing API, stuck on a prompt with two questions; Release Notes, with an overdue item in red; Checkout Flow, with two questions; and Newsletter, with an item due today. Each session row says whether it is idle, and an Indexes section lists three indexes that need a look. A radar mark floats over the bottom right corner with one amber blip.">
</p>

## Is fleetwatch for you?

**Do you run many Claude Code sessions at once, and lose track of which ones need you?** One is stuck on a permission prompt. Another asked you a question twenty minutes ago, and it scrolled out of view. A third left you a to-do with a deadline, and you only find out when you happen to click into its tab. fleetwatch puts all of that on one screen: every session, what it is working on, and exactly what it is waiting on from you, with the oldest question first. One hotkey brings the board up over whatever you are doing, and Enter takes you straight to that session's terminal tab. You stop checking tabs one by one and spend your time answering the sessions that are actually waiting.

**Has compaction made a session forget something you settled an hour ago?** When a long conversation is compacted, the details go first: the exact decision, the error message, the reason you chose one approach over another. fleetwatch can keep a searchable index of each session's full transcript and its reference documents, so the session, or you, can pull those details back with one command instead of explaining them again. Search combines keyword matching with semantic similarity, so "what did we decide about retries" finds the right exchange even when the wording differs.

**Do you want a nudge when something new needs you?** `fleetwatch notify` is an opt-in background process that raises a desktop notification when a session gets stuck, asks a new question or has an item come due, and a click takes you to that session's tab. It shows names and kinds only unless you ask for more.

**Do you look after GitHub repos?** A session can declare watches on them, and `fleetwatch watch run` checks pull request hygiene and outside contributors on a timer, so the board flags what needs you while the session is closed.

**Do you want that memory without sending your data anywhere?** The indexes live on your machine, in folders you choose. Every transcript is scrubbed before anything is stored: secrets, email addresses, phone numbers, ids and person names are replaced with placeholders, and you can add rules of your own.

**Do you want your agents to share what they learn, but not everything?** Every index belongs to a trust group, and the groups decide which sessions may read which indexes. A session always reads its own. You can open a shared group to many sessions at once, for team lessons learned, a methodology library or project notes, while personal indexes stay readable only by their owner. Protected groups, such as one for student records, are readable by their owner session and the sessions you name, and their stricter scrubbing rules cannot be switched off by accident.

**The headline: a board that floats over every terminal.** On macOS with iTerm2, one command puts fleetwatch behind a hotkey:

    fleetwatch iterm install

Press Control-Shift-F from anywhere and the board floats over whatever you are doing, across every Space; press it again to hide it. Enter on any row jumps to that session's iTerm2 tab, in whichever window and Space it lives, so the board is one keystroke from every terminal. `fleetwatch iterm status` shows what is installed and `fleetwatch iterm uninstall` removes it (see Hotkey window).

**Try it without any sessions.** `fleetwatch --demo` runs the live board on a fictional fleet: seven sessions in two groups, with a stuck permission prompt, questions, an overdue and a due-today item, a helper, and two sessions to resume, one of them parked. It reads and writes only a temporary folder, never your own files, and Enter on a Resume row resumes nothing. `fleetwatch --demo --once` prints a plain snapshot.

How the pieces fit together, what the scrubber keeps and how trust groups work: [docs/how-it-works.md](docs/how-it-works.md).

## Install

fleetwatch needs Python 3.11 or newer. The board, `write-status`, `prune`, `resume` and `park` need only Textual; session memory and search need both extras.

    pip install 'git+https://github.com/daniel-pittman/fleetwatch'                                   # the board
    pip install 'fleetwatch[search,memory] @ git+https://github.com/daniel-pittman/fleetwatch'      # plus session memory

From a checkout: `pip install -e .`, or `pip install -e '.[search,memory]'`. The console script is `fleetwatch`. `bin/fleetwatch` is a launcher for a checkout installed in `~/.venvs/fleetwatch`.

The `search` extra pulls in PyTorch and sentence-transformers. The first index build and the first `--similar` search download the embedding model and the reranker once (about 1.1 GB) into the Hugging Face cache and say so; after that, models load offline.

Reference folders with PDF, Office or scanned files also use `pdftotext`, `pandoc`, LibreOffice's `soffice` and `tesseract` when they are on the PATH.

**Other programs it uses.** fleetwatch itself needs only Claude Code (it reads its records). Everything else is optional and switches on one feature:

| Program | Used for | Without it |
|---|---|---|
| iTerm2 (macOS) | the hotkey window, Enter jumping to a session's tab, and `t` typing into it | the board runs in any terminal; Enter and `t` say they cannot reach iTerm2 |
| `claude` (the Claude Code CLI) | Resume reopening a session; the session tagger during an index refresh | Resume cannot reopen; run refresh with `--no-tag` |
| `gh`, logged in (`gh auth login`) | watches (read-only GitHub calls with your login) | watches report a lookup error |
| `terminal-notifier` (macOS, `brew install terminal-notifier`) | a click on a notification raising that session's tab | banners still appear through `osascript`; a click does nothing |
| `notify-send` (Linux) | desktop notifications | notifications print one line instead |
| `pdftotext`, `pandoc`, `soffice`, `tesseract` | reading PDF, Office and scanned files in reference folders | those files are skipped, listed as "conversion failed" in the run report |
| `rsync` | the transcript archive's copy | the archive copies with Python instead |

### Background jobs: `fleetwatch install`, then `fleetwatch doctor`

    fleetwatch install --dry-run    # say what would change, change nothing
    fleetwatch install              # install and start every job, retire the older ones
    fleetwatch doctor               # check everything; exit 1 when something is wrong
    fleetwatch doctor --fix         # make the safe repairs, report the rest
    fleetwatch uninstall            # stop and remove every job

fleetwatch runs five background jobs, as launchd agents on macOS (in `~/Library/LaunchAgents`) or systemd user units elsewhere (systemd 240 or later), each logging to fleetwatch's state folder:

| Job | What it does | Runs | Its own command |
|---|---|---|---|
| `local.fleetwatch.index-refresh` | `fleetwatch index refresh --all`: refreshes every registered index | every 30 minutes | `fleetwatch index schedule` |
| `local.fleetwatch.watch-run` | `fleetwatch watch run`: checks GitHub for stopped sessions' watches | every 15 minutes | `fleetwatch watch schedule` |
| `local.fleetwatch.notify` | `fleetwatch notify`: desktop notifications | kept running | `fleetwatch notify schedule` |
| `local.fleetwatch.archive` | `fleetwatch archive run`: copies transcripts into the archive before Claude Code's retention sweep removes them | every 60 minutes | `fleetwatch archive` |
| `local.fleetwatch.plugins-sweep` | `fleetwatch plugins sweep`: removes the plugin updater's leftover temp clones from `~/.claude/plugins/cache` | every day | `fleetwatch plugins schedule` |

`fleetwatch install` writes every job and starts it (`launchctl bootstrap`, or `systemctl --user enable --now`), and creates fleetwatch's data and state folders and the archive folder. It is idempotent: a job that is current and loaded is left alone, and one whose file changed is reloaded. It also retires the older jobs these replace, `local.search-indexes.refresh` (the previous index refresher) and `local.claude-session-archive` (the previous archiver): each is unloaded once its replacement has started, and its plist is moved into `legacy/` in the state folder, never deleted. A job that does not start leaves the older job it replaces in place. `fleetwatch uninstall` stops and removes fleetwatch's own jobs; folders, the archive, the indexes and the retired plists stay. Each job's own `schedule install` command still writes its file alone and only prints the command that starts it.

`fleetwatch doctor` checks every job (installed; loaded, or running for notify; the last run no older than twice its interval; no older job it replaces still installed or loaded; no two loaded jobs running the same fleetwatch command), the folders, the optional programs, the archive (its last run, and coverage: a live transcript written before the last run started that has no archive copy is a problem) and the indexes (one whose scheduled refresh has failed 3 runs in a row, or for 6 hours, is named with its last error's first line). A missing optional program is a warning only. `--json` prints the checks as JSON. `--fix` makes only the safe repairs: it installs or starts a job that is missing, not loaded or not running, creates a missing folder, and retires an older job, keeping its plist. A stale run, a duplicate job and an archive gap are reported for you to look at. The full inventory, generated from `fleetwatch/dependencies.py`, is [docs/dependencies.md](docs/dependencies.md).

**Trying it without touching your own jobs.** `FLEETWATCH_LAUNCH_AGENTS_DIR` (or `FLEETWATCH_SYSTEMD_USER_DIR`) moves where these commands write their files. With one set and no replacement command, `fleetwatch install`, `uninstall` and `doctor` never run the real `launchctl` or `systemctl`; they write the files and say what they would have run. `FLEETWATCH_LAUNCHCTL` and `FLEETWATCH_SYSTEMCTL` replace those commands (split like a shell command line), for a stand-in such as `tests/fake_launchd.py`.

### Boundary-enforced index groups

On macOS, `fleetwatch presence enforce GROUP` proposes a root-owned policy change, prints its diff, and
uses sudo to stream the final bytes into a root-owned temporary file beside the policy, then
atomically replace it. `--dry-run` prints the diff without changing the file. Enforcing a group
also pins its current index names in the policy; `release GROUP` removes those pins.
Indexes added to the group later, including indexes moved into it by editing the registry, need
`fleetwatch presence enforce GROUP` again. `fleetwatch index add` warns about an unpinned index,
and `fleetwatch doctor` lists unpinned indexes in enforced groups.
`fleetwatch presence enforce --index NAME` pins one index by name under its registry group;
`fleetwatch presence release --index NAME` removes that pin. On other platforms, enforce
refuses without changing policy because local presence is unavailable.
`fleetwatch presence grant GROUP --reader OTHER_GROUP` or `--extra-reader INDEX=SESSION`
adds read grants for that group; `revoke` removes a grant, and `release` removes enforcement.
An enforced index lets its owner session read silently only when its process is bound and the
entry records its session ID. Other authorized reads require presence, including reads by the
owner at a terminal. Changing an enforced index requires one presence check for the named action;
handover asks once for all enforced indexes it moves. Listings and dry runs never prompt.
`fleetwatch doctor` reports policy trust, enforced groups, the pinned key fingerprint, and presence
availability when enforcement is active. A default install with no policy reports that no groups
are enforced. See
[SECURITY.md](SECURITY.md#boundary-enforced-groups) for the boundary's scope.

**The plugin cache sweep.** Claude Code's plugin updater leaves a full clone of each marketplace plugin it checks in a `temp_git_*` or `temp_subdir_*` folder under `~/.claude/plugins/cache` and never removes it; one machine had 374 of them (698 MB) after 25 days, and nothing reads them. `fleetwatch plugins sweep` removes only entries directly under that folder whose whole name matches `temp_(git|subdir)_<13 digits>_<6 lowercase letters or digits>` with an optional `.clone`, that are real directories (a symbolic link is skipped, never followed or removed), and that were last modified more than 24 hours ago. It removes each by its own path, does not follow links inside it, logs each removal with the count and bytes freed, and goes on after a folder it cannot remove (exit 1 at the end). `--dry-run` prints what it would remove and changes nothing. It refuses to run if the cache folder resolves outside your home folder. `fleetwatch plugins schedule install|remove|status` writes the daily job; `fleetwatch install` installs it with the others. This works around a missing cleanup in the updater; it does not touch the named plugin folders beside the temp ones.

## Quickstart

1. **Look.** `fleetwatch --demo`.
2. **Install the overlay** (macOS, iTerm2): `fleetwatch iterm install`, then Control-Shift-F.
3. **Name the sessions you want to keep.** fleetwatch keys a session on its name: its status file, its group, its index and the Resume tab all follow the name you give it. Name a session when you start it (`claude -n "Billing API"`) or later from inside it (`/rename Billing API`). A session you never name is treated as ephemeral: it still shows on the board while it runs, but Resume never lists it, so once it ends fleetwatch cannot bring it back.
4. **Required: teach every session to report.** The board sees that a session is running on its own, but it learns what a session is working on, what it is asking you and what it needs you to do only from the status the session writes. So this instruction has to reach every session: put it in your global `~/.claude/CLAUDE.md`, which every Claude Code session reads at startup.

   ```markdown
   ## fleetwatch: report your status (every session)

   Use `fleetwatch status` to report what you are doing and what you need from me.
   - Use `fleetwatch status working-on "Reviewing invoices"` at the end of a turn
     that leaves work running.
   - Use `fleetwatch status question add "Approve the refund?"` for decisions
     waiting on me. Remove a question with `fleetwatch status question answer ID`
     in the same turn it is answered.
   - Use `fleetwatch status todo add "Send the form" --due YYYY-MM-DD` for dated
     things I must do myself. When the real date is unknown, add `--kind checkin`
     and use the day I should look again.

   If you run on a loop or schedule, send a full JSON update to
   `fleetwatch write-status` on every firing. Carry forward open questions and
   upcoming items, and include a current `working_on` line.
   A session reports on behalf of its subagents, worktree lanes and headless runs.

   Recommended, if you look after GitHub repos: declare `watches` (see Watches
   in the fleetwatch README) for the repos you own, and run
   `fleetwatch watch report` when you resume.

   Recommended, if you use session memory: at the start of a new interactive
   session with no index of its own (`fleetwatch search "x"` answers "no index
   is registered for the session"), ask me
   once whether this session should have one, and in which group
   (`fleetwatch index list` shows the groups). On yes, run
   `fleetwatch index add --group <group>`, then `fleetwatch index refresh`.
   Do not ask again once I have answered.
   ```

   A session then writes, for example:

   ```
   echo '{"working_on": "adding retry to the invoice job",
          "questions": ["Should refunds over the limit need a second approver?"],
          "upcoming": [{"what": "Approve the retry PR", "due": "2026-11-14", "kind": "todo"}]}' \
     | fleetwatch write-status
   ```

   `write-status` finds the session it runs under, stamps the name, id and time, and refuses a malformed item with a message that tells the session how to fix it, so sessions learn the format on their first try. The full format is under How sessions report. Hooks that back this block up are under What makes fleetwatch work.

5. **Run the board.** `fleetwatch` in any terminal, or Control-Shift-F.
6. **Optional: give a session a memory** (needs the extras). Session memory is opt-in, one session at a time. Leave it off for a private session: a session with no index still shows on the board, and nothing from its transcript is stored. A session can opt itself in, with no setup by hand: ask it to "give yourself a fleetwatch index in the work group", and it runs `fleetwatch index add --group work`, then `fleetwatch index refresh` (the first one downloads the models, see Install). `index add` finds the session it runs under and registers that session's own transcripts. From then on, the session searches its own memory with `fleetwatch search "what did we decide about retries"`. The recommended paragraph in the step 4 block makes every new session ask you this once, so no session is indexed without your yes.
7. **Start the background jobs.** `fleetwatch install` installs and starts the index refresh, the watch run, notifications, the transcript archive and the plugin cache sweep, and retires older jobs they replace. Then `fleetwatch doctor` checks that everything is in place. See Background jobs.
8. **Optional: check notifications.** `fleetwatch notify --test` sends one. See Notifications.

## What makes fleetwatch work

The board shows what sessions report, so it is only as good as the reporting. Two things make that reliable: instructions every session reads, and optional hooks that catch the two lapses instructions alone miss.

### Instructions

Put this in the instructions file your agent tool reads at startup: `CLAUDE.md` (user or project), `AGENTS.md` or `GEMINI.md`. It is the Quickstart step 4 block, condensed:

```markdown
## fleetwatch: report your status

- Write your status at the start and the end of any work, and whenever your questions change:
  `fleetwatch status working-on "Reviewing invoices"`.
- Every question for me goes on the board the turn you ask it, an offer ("Should I ...?") included:
  `fleetwatch status question add "Approve the refund?"`. When I reply, answer it in that same turn:
  `fleetwatch status question answer ID`.
- Dated things I must do myself: `fleetwatch status todo add "Send the form" --due YYYY-MM-DD`.
- On a loop or schedule, send the full status to `fleetwatch write-status` on every firing, built
  from the live file (`fleetwatch write-status --print-path`), never from a saved copy.
- Keep `cadence_min` true: the interval you actually write at, no longer.
```

### Hooks

Hooks run a small command at a fixed point in a session, so the reminder arrives whether or not the session remembers its instructions. They are optional, read the event as JSON on stdin, print their answer as JSON, and fail open: any error prints nothing and exits 0.

| Hook | Claude Code event | What it does | The lapse it prevents |
|---|---|---|---|
| `fleetwatch hook status-question` | `Stop` | When a turn ends on a question and added or edited no question or to-do on the board, asks the session to add it, or to end if it was rhetorical. Fires once per turn at most, and once a day for an ask the session keeps repeating word for word. A session on a timer (`cadence_min` in its status) that keeps its status current is not reminded again about a board it has checked until the board changes or a day passes. | A question asked in chat only, which the board never shows, so it waits unseen. |
| `fleetwatch hook turn-context` | `UserPromptSubmit` | Adds one line to the turn: how old the session's status is (and whether it is overdue for its `cadence_min`), open questions, overdue to-dos. A session with no status yet is told once how to write one. | A session that forgets to report goes stale, or forgets it owes you an answer. |
| `fleetwatch hook design-review` | `PostToolUse` | When a session opens a pull request in a repository you listed, a Claude model reads the design of the change in the background and gives the session at most three notes. Off until you list a repository. | Structure that gets harder to change, unnoticed because the tests pass. |

The first two hooks stay silent in helper sessions. Turn context requires the event's session ID to match the calling session's ID. When the `Stop` hook fires, Claude Code shows the reminder as Stop hook feedback and hands the turn back to the session to record the question (or end if it was rhetorical); it fires once per turn at most so it never loops.

`[hooks] status_question` and `[hooks] turn_context` in `settings.toml` (both `true` by default once wired) turn a hook off without editing the agent tool's settings.

**Requests without a question mark.** On its own, the `Stop` hook only notices a reply that ends in `?`. "When you have a minute, please sign in" passes unseen. To catch those too, name a Claude model in `settings.toml`:

```toml
[hooks]
ask_judge = "haiku"
```

The hook then asks that model whether the reply still waits on you. It is off by default because it uses your Claude account: one short `claude -p` call for each reply that has no closing `?`, unless the session recorded its ask or is repeating one. The call sends only the end of the reply (its last paragraph, up to 1,000 characters, with the line that introduces it when it is a list).

When a reply does wait on you, with or without a `?`, a second short call compares it with the session's open questions and to-dos, and the hook stays silent if one of them already records it. That call also sends the text of those items: up to 40 of them, 200 characters each. In our tests with Haiku, the first check caught 20 of 22 requests in real replies and flagged none of 34 plain reports. On 50 made-up cases, the second recognized all 24 asks that were on the board, and silenced 3 of 26 new ones because a related item was there. So an ask close to something already listed can go unreminded.

Each call takes two or three seconds, and both must finish within 7. If `claude` is missing, fails or runs out of time on the first call, only the closing `?` counts; on the second, the session is reminded. `fleetwatch doctor` shows whether the judge is on and can run.

To tell a new ask from a repeated one, the hook keeps one small file per session under `hooks/asks` in the state folder. It holds hashes, never the text of a reply or a to-do.

**A design review of new pull requests.** List your checkouts of the GitHub repositories you want reviewed:

```toml
[design_review]
repos = ["~/code/widget"]
```

After a session opens a pull request there with `gh pr create`, from the checkout or any worktree of it, a Claude model reads the pull request's changes, opens files in the checkout where it needs to, and looks for five things: another special case where one rule would do, a file or function given a second job, logic the codebase already has, a workaround near its cause, and code in the wrong place. It cannot write or run anything. The session keeps working meanwhile, and hears about it only if there is something worth changing now, even if it has gone idle. The notes are advice: nothing is blocked and nothing is posted on the pull request.

It is off by default because it uses your Claude account and sends the change, and any file the model opens, to that model. In our tests on 60 merged pull requests from three repositories, the default model, Opus, raised notes on 23 of them; two other model reviews agreed that 28 of its 31 notes were real, and that 17 were worth raising before the merge. A read took about 12 seconds and $0.27 at list prices. So expect a note on more than one pull request in three, and expect to leave some of them.

`[design_review] model` names another Claude model. The hook asks GitHub for the pull request's commits with your `gh` login, read-only, and needs the branch still checked out. It covers github.com only, and a `gh pr create` that runs in the background is not noticed. Each review is recorded with its notes, or the reason it could not run, in `hooks/design-review.jsonl` in the state folder, so you can check whether the notes are worth having.

**Wire them** by installing the optional Claude Code plugin (`/plugin marketplace add daniel-pittman/fleetwatch`, then `/plugin install fleetwatch@fleetwatch`), or by pasting what `fleetwatch hook --list` prints into `~/.claude/settings.json` (every session) or a project's `.claude/settings.json`:

```json
{
  "hooks": {
    "Stop": [
      {"hooks": [{"type": "command", "command": "fleetwatch hook status-question", "timeout": 10}]}
    ],
    "UserPromptSubmit": [
      {"hooks": [{"type": "command", "command": "fleetwatch hook turn-context", "timeout": 10}]}
    ],
    "PostToolUse": [
      {"matcher": "Bash", "hooks": [{"type": "command", "command": "fleetwatch hook design-review", "timeout": 330,
                                     "if": "Bash(gh pr create*)", "asyncRewake": true}]}
    ]
  }
}
```

`fleetwatch doctor` reports each hook under `agent hooks` and warns if it needs wiring or Claude Code's effective `disableAllHooks` is true. Doctor only reads Claude Code's settings files, including when run with `--fix`.

### Other agent tools

The hook commands speak Claude Code's hook format: they read its event JSON and transcript, find the session through Claude Code's own session records, and answer with the JSON Claude Code expects. Another agent tool with a hook system needs a small adapter that translates its events into that shape and back. Where a tool has no equivalent event (Codex and others), rely on the instructions above; the board works the same either way.

## The three layers

1. **The board** (`fleetwatch`): every session and what it needs from you, fed by Claude Code's own records and a small status file each session writes with `fleetwatch write-status`. Resume and park, the iTerm2 hotkey overlay, and the radar mark.
2. **Session memory** (`fleetwatch index ...`, `fleetwatch search`): a searchable, tagged index of each session's own transcript plus its reference folders, so a session can recall what compaction dropped. A privacy scrubber runs before anything is written, and trust groups decide at search time which session may read which index.
3. **The search engine** (`fleetwatch.search.engine`): a plain library over SQLite FTS5, sentence-transformer embeddings and a cross-encoder reranker, usable for any folder of Markdown. It knows nothing about sessions.

The board loads the memory layers only for the `search` and `index` commands, so `fleetwatch` and `write-status` start quickly without the model libraries.

## The board

    fleetwatch [--once] [--interval N] [--window 6h|3d|90m] [--all] [--json] [--horizon 30d|90d] [--groups]
               [--sessions-dir D] [--jobs-dir D] [--status-dir D] [--command CMD]
    fleetwatch resume [name] [--here]
    fleetwatch park [name] --note "what it is waiting on"
    fleetwatch unpark [name]
    fleetwatch prune [--yes] [--include-named] [--restore NAME] [--quiet 3d]
    fleetwatch jump [NAME | --session-id ID]
    fleetwatch iterm install | status | uninstall
    fleetwatch --demo [--once]

Live by default on a terminal: a Textual app with six tabs along the bottom, redrawn every 5 seconds (`--interval`, or `[board] interval` in `settings.toml`) without moving the cursor, expanded rows or scroll position. Piped output, `--once` and `--json` print one snapshot with no escape codes and carry the full data.

Tabs (switch with `1` to `6`, Tab, Shift-Tab or the mouse; each label but Settings carries a count):

1. **Needs you**: one folded row per top-level session that is stuck on a prompt, holds questions, or reports at least one item (from `upcoming` or the old `remind` strings) that is overdue, due today (in your time zone, see Settings) or undated. Items due tomorrow or later stay on Your to-dos. A folded row says what is waiting in words, not only in color: `1 overdue`, `1 due today` and `2 tasks` (the undated rest), for example `idle · 1 question · 1 overdue · 2 tasks`; overdue stays red as well. Under it, the oldest question is previewed on a second line (its first 60 characters, then its age: `Should refunds over the limit need a second approver? · 35m`), the same text the open row lists. Under the open session, before its numbered questions, each item gets a row: `Overdue (Nov 6): <what>` in red, `Due today: <what>` (`Due today 3:00 PM: <what>` when the item has a time), then `Needs a date: <what>` in dim text. Within a kind the oldest due comes first, then text. An item of kind `checkin` reads `Check-in overdue (Nov 6): <what>` and `Check in today: <what>`. A live session whose status has gone more than 3 times its `cadence_min` without an update also gets a row, with a line `no status for 2 h 10 min (expected every 15 min): possibly waiting on a prompt in its session` (a loop can sit behind a prompt its session cannot report); the Sessions tab's 1.5 times quiet mark stays as it is, the row counts under the `urgent` and `blocked` filters, and a write brings the session back at once. Under every sort, sessions with visible stuck prompts come first, followed by sessions with visible overdue items. An item whose session has no row (a status file left by a session that is gone) still shows, under that session's name. That row reads `not running` (dim) where a live row shows its state, in the app and in `--once`. Enter on it, or on one of its item rows, asks `Reopen <name> in a new window?`: Enter or `y` opens it exactly as `o` does on the Resume tab, Esc or `n` cancels, and nothing starts without the confirm, never from a refresh. When fleetwatch can't reopen it, no dialog opens and the status line says why: no custom name (prune the file with `P` if the session is finished), folder gone, still running, or no transcript. Space or right arrow opens a session to its rows, numbered questions and stuck helpers (each is a row of its own); left arrow closes it. `e` opens every row in the tab, `c` closes them all, and `z` flips between the two. Enter on an item row jumps to its session. An Indexes section at the end lists any index that failed its last refresh, failed the protection check or is stale (see The Indexes tab). The tab count is the number of sessions listed plus those index and watch rows. The header replaces a single "need you" count with the non-zero parts, for example `2 questions · 1 overdue · 1 due today · 3 need a date`, then `N index problems` and `N watch flags` (one count per row of the Indexes and Watches sections), and says "nothing needs you" when all are zero. Stuck prompts appear as `N stuck`, counting prompts on sessions and their helpers. The overdue count includes every overdue item and appears once. After the parts come the session states, counted over the same rows as the Sessions tab and in the rows' own words: `N working · N quiet · N idle`, and `N not running` for a row whose session is gone. A session that needs you and is idle is counted as idle, so the header never disagrees with the tab. On a narrow terminal the words shorten (`2 q`, `1 today`, `3 undated`).

   Press `f` on Needs you to choose urgent (`u`: overdue to-dos or a stuck prompt, including helpers), overdue (`o`), due today (`d`), blocked (`b`: stuck on a prompt, including helpers), health (`h`: only Indexes, Watches and Personas), questions (`q`), to-dos (`t`: overdue, due today and undated), or all (`a`). Each choice shows its current row count, and the active choice is marked `(current)`. A letter or Enter applies; Esc keeps the previous choice. The Needs you header names the chosen filter and its row count out of the full tab count, including global warnings when present. The Needs you tab badge always shows the unfiltered count. Only all, urgent and blocked show prompt and silence warnings. In those views, stuck sessions sort first. Only matching task and question items appear under a session, and project-group counts follow those items. Indexes, Watches and Personas appear in health and all. The filter lasts until the board exits and starts at all next time. An empty result says `Nothing matches; f changes the filter.`
2. **Your to-dos**: all upcoming items and reminders, grouped by when they are due (`S` snoozes one and `x` marks it done, see Snooze and done). The groups run in time order: **Overdue**, **Today**, **Tomorrow**, then each remaining day of the next 7 days by name (`Mon Nov 16`), **Later this month** (after those 7 days, still in this month), **Later** (next month and beyond) and **Undated** (items with no date and the old `remind` strings, by session and then text). Days are local days (see Settings for the time zone), changing at local midnight. An item with a time that has already passed today is Overdue. Inside a day, items are sub-grouped by kind (`deadline`, `deploy`, `meeting`, `milestone`, `todo`, `checkin`), each with a count, in the chosen sort order. Empty groups are left out. A closed group shows its counts by kind (`Tomorrow · Fri Nov 13 · 4 · 3 todo · 1 deadline`), so `z` (fold all) leaves a seven-day view you can read at a glance. The tab count includes all dated and undated items. This is the default; press `G` on this tab to cycle to the old project-folder grouping, then to a flat list (undated first, then dated), then back to time. The choice is remembered. `G` on any other tab still turns project-folder groups on or off for that tab, and does not change this one. `--once` and `--json` use their own timeline buckets.
3. **Sessions**: working, gone quiet, idle and stale (folded), with helpers counted on their parent's row. Filter options: working, idle, quiet, needs you, not running, personas, helpers, all.
4. **Resume**: custom-named sessions that are parked or stopped, parked first with their notes (see Resume and park). Filter options: can resume here, folder missing, archived only, named, unnamed, last 24 hours, last 7 days, hidden, all. A parked name counts as named; a missing transcript is labeled "no transcript" and is excluded from folder missing. The hidden filter shows rows after `U` reveals them. `a` selects all and `r` selects archived only.
5. **Indexes**: the health of every session-memory index (see The Indexes tab). Filter options: problems, refreshing, healthy, protected groups, all.
6. **Settings**: the options the board can change in `settings.toml` for you (see The Settings tab). Filter options: changed from default, all.

Your to-dos filter options are overdue, due today, this week (today through seven days ahead), later, undated, check-ins, held (snoozed or done), and all. Press `f` on any tab to filter its current rows. The picker counts each option using the tab's current data. Filters last for this board run; restarting resets them to all. Badges and warnings retain their full counts. `s` changes the sort within the shown rows without clearing the filter; `G` groups the shown rows and hides empty groups. When the highlighted row remains shown, it stays selected.

Sessions shows a second line when the persona named in its status matches a configured persona. The board uses an exact name or, if none exists, a unique case-insensitive match. The line shows the module count and the age of the last `fleetwatch persona check`, or says when a config is refused or a check has never run. Below Indexes and Watches on Needs you, **Personas** lists live sessions whose last check failed or is older than three times their declared cadence. The section contributes to the tab count and the board header. Enter jumps to the session and `t` opens Tell. Board refreshes read check results without running modules.

Mouse: a single click selects a row, a double click does what Enter does (a section header folds, a session row jumps), a click on a row's fold arrow (`▸` or `▾`) folds or unfolds it, and a click on a tab label switches to that tab.

The hint line at the bottom of each tab names that tab's main keys, Ctrl-K and Ctrl-T included, and drops the least important first on a narrow terminal; `?` lists every key.

Keys: up/down or `j`/`k` move, PgUp/PgDn and the wheel scroll, Enter (or `g`) jumps to the row's session in iTerm2 (an item shared by several sessions first asks which one), `t` types a message into the Claude Code prompt of the session the row is about (see Send a message to a session), Ctrl-T sends that session the review message and jumps to it, Space toggles a row open or closed (right arrow opens, left arrow closes), `e` and `c` open and close every row in the tab, `z` flips between all open and all closed, `s` changes the tab's sort order, `f` filters the current tab, `G` groups every tab by project folder (on Your to-dos it cycles by day, by project folder and no groups), `m` moves the highlighted session to another group, `/` finds a row on the current tab and Ctrl-K finds a live session from any tab (see Find a row), `P` prunes finished sessions' status files (see Prune), `p` parks the highlighted session and `u` unparks it, `H` hides or unhides a Resume row and `U` shows or conceals hidden Resume rows, `S` snoozes and `x` marks done the highlighted to-do (and on a to-do `u` shows or hides the snoozed and done items instead, see Snooze and done), `i` shows a Resume row's details, `r` refreshes now, on the Settings tab Enter edits the highlighted option, `r` resets it, `R` resets every option the tab manages and `p` previews it (see The Settings tab), `y` copies a command on the Indexes tab (the row's next step, or a search command for a healthy index), `?` shows help, `q` or Ctrl-C quits. In the hotkey window, Control-Shift-F hides the window and `q` quits fleetwatch (Ctrl-C quits too, and the next hotkey press opens a fresh window). Closing the board's window ends it, and so do SIGTERM and SIGHUP.

When Claude Code moves an interactive session into a background job, the live pair appears as one row. Its state, status and questions come from the background job; Enter and the finder jump to the original interactive terminal. `t` and Ctrl-T use that terminal too. A background job without a live interactive terminal keeps its own row. Enter, `t` and Ctrl-T then show `claude attach <job id>` on the status line.

This terminal and background job linking is available on macOS only: it needs the process start time,
which fleetwatch cannot obtain on other platforms.

`?` opens the key list reflowed to the terminal: it wraps each description under its key and scrolls (arrows, `j`/`k`, PgUp/PgDn, Home/End), so every line is reachable at 80 by 24. Esc, `q` or `?` closes it.

A footer line above the tab bar always shows the key hints for the tab you are on. On a narrow terminal it drops the least important hints (hide, refresh, groups, move, sort, fold all) rather than wrapping, and always keeps Enter, `?` and `q`. The `m` hint appears only when a session row is selected.

### Snooze and done

On a to-do row, on Your to-dos or as a task under a session on Needs you, `S` snoozes the item and `x` marks it done. The snooze picker offers `1`, `2`, `3` days, `w` (one week), and `m` (next Monday, a week ahead when today is Monday). Each preset shows its local date. Arrow keys and Enter work on the list. Press `c` or choose **pick on a calendar…** for a Monday-first month grid, initially on this month with tomorrow highlighted. Left/Right move a day, Up/Down a week, PgUp/PgDn a month (clamping the day in a short month), `t` returns to tomorrow, Enter or a click picks a day, and Esc returns to the list; another Esc cancels. Today and earlier are dimmed and cannot be picked. `*` marks the item's current due date. Press `d` or choose **type a date…** to enter `tomorrow`, `YYYY-MM-DD`, `YYYYMMDD`, `3d`, `2w`, `fri` or `friday` (the next one after today), `dec 15`, `15 dec`, `december 15`, `12/15` (US month/day), or `15` (this month if still ahead, otherwise next month, clamped in a short month). Dates without a year roll to next year once passed; all dates use the local time zone and must be after today. If a typed date rolls over at local midnight between the preview and submission, the picker refreshes the preview, displays `Date changed. Check the preview and press Enter again.`, and waits for confirmation before saving. A snoozed item hides until the start of that day, then returns by itself. A done item stays hidden while the session reports the same item ID, even if it changes the text or due date. Removing the item drops its hold.

The board records a snooze as `snoozed_until` and done as `done_at` on the item in its owning session's status file, when that file has an attributable session ID and item ID. It uses a guarded write to the same file. If the write is refused, it keeps a local hold in `state.json` and says `local only` on the status line. Local holds use the session name and item ID; items without an ID use the older session ID and content hash key. Existing holds under that older key still match. A status-file hold takes priority over a local hold. While hidden, held items leave the rows and every count: the tab counts, the header and the Needs you list. While anything is hidden, the footer on Needs you and Your to-dos adds a `u held` hint, which drops after the less important hints (`␣`, `S`, `x`) and before `⌃T`, `⌃K`, `t` and `?`, so `u` stays visible at 80 columns. Where the line has room it also shows `2 snoozed · 1 done (u shows them)`, shortened to `2z·1✓ u` when the long form does not fit. `u` on Your to-dos, or on a to-do row, shows them in a dimmed Snoozed and done section at the end of Your to-dos with the date a snooze ends; `S` or `x` on one of those rows puts it back. Held rows appear only under the all and held filters, and follow the selected sort order within their section. On any other row, `u` still unparks a session.

### Accessibility and NO_COLOR

Color is never the only signal. Overdue, stuck, failed, stale and refused each carry a word (`1 overdue`, `stuck on a prompt`, `refresh FAILED`, `STALE`, `protection REFUSED`), and the cursor is reverse video, not a color. Set `NO_COLOR` (see no-color.org) to any non-empty value and the board draws no color at all, and `fleetwatch --once` prints no escape codes even on a terminal; an empty `NO_COLOR` is ignored. At 80 columns every tab, the footer and the help fit without clipping. The one known exception is the header: it is cut at the edge of the terminal, so with every kind of count showing (questions, stuck, overdue, due today, index problems, watch flags and the session states) the last counts are out of view. Each tab's label carries its own count.

### Find a row

`/` opens a small search box over the current tab's rows; Ctrl-K opens the live-session finder from any tab (see below). As you type, the list filters by fuzzy match: `bil` or `robin` finds "Billing API (Robin)", `ds` finds "Docs Site". Several words must each match. Ranking: a prefix first, then a word-start or initials match, then a substring, then a subsequence; ties go to the shallower row, or the most recently active one.

What each tab searches, and what Enter then does (it is exactly Enter on that row, with the same confirmations and safety rules; Esc closes the box and does nothing):

| Tab | `/` matches | Enter |
|---|---|---|
| Needs you | every row: sessions, their item rows, helpers; the row text and its session's name | jumps to the session, as on the row |
| Your to-dos | the to-do's text, date and session names, including rows inside closed groups | jumps to the session (a picker when several share it) |
| Sessions | the row text and session name, helpers included | jumps to the session or helper |
| Resume | name, persona and folder | resumes here; Ctrl-O opens a new window |
| Indexes | the index name, group and owner it shows; never what is inside the index | goes to the owner, or says which command to run |

A row hidden in a closed group opens when you choose it. Each result shows the row's text and its group.

**Ctrl-K, the live-session finder.** From any tab it lists live top-level sessions by name and persona, most recently active first when the box is empty. Both Ctrl-K and the `fleetwatch jump` window leave out headless runs (`sdk-` entrypoints), even when they have a status file. A live interactive session or an attached interactive terminal keeps the row in the finder. Each result shows the name, persona, group and a short status (`3 questions`, `needs you`, `working`, `idle`, or `not in iTerm`), and beside the name the session's waiting counts in the board's group-header style (stuck prompts, silent sessions, questions, overdue, due today and other to-dos). Only nonzero counts appear. Prompts, silence and overdue items appear in red. Narrow rows use the compact markers, as in `fleetwatch jump`. Enter jumps to the session's iTerm2 tab; Ctrl-T first types the review message into that session's prompt, then jumps (see Send a message to a session); after a successful jump the box closes and the status line says `jumped to <name>`; a session that is not in iTerm2 shows the usual message and the box stays open. Up/down or Ctrl-N/Ctrl-P move in either box.

**`fleetwatch jump`, the finder on its own.** With no name, `fleetwatch jump` opens only this box, without the board: type part of a name, persona or folder, press Enter, and iTerm2 shows that session's tab and the command exits. Ctrl-T instead sends the highlighted session the review message and then jumps and exits; when the message is refused it still jumps, and the box stays open and says why nothing was typed. Esc or Ctrl-C exits without jumping, at once, even while the sessions are still loading. A session iTerm2 cannot reach shows the same `could not reach iTerm2` or `is not in an iTerm2 tab` message in the box, and the box stays open. It reads only the live-session records, the sessions' status files for the counts beside each name (with your saved snoozed and done to-dos applied, as on the board; it never writes them) and the iTerm2 tab map (no indexes, bulletin or watches), and the box is on screen before they load, so typing can begin at once. Each time the terminal gets focus back, for example when iTerm2 shows a hidden hotkey window again, it reads the sessions and the tab map again and keeps what you typed and the highlighted session. When the tab lookup had failed, Enter asks iTerm2 again before giving up. `fleetwatch jump NAME` still jumps by name with no window. `fleetwatch iterm install` binds the finder to Control-Shift-D (see Hotkey window).

### Sorting

Each tab has its own sort order, shown under the tab strip as `sorted by: ...`; `s` cycles it and fleetwatch remembers the choice per tab.

| Tab | Orders (first is the default) |
|---|---|
| Needs you | oldest question (by each question's `since`, else the status file's `updated`), most questions, most recently updated, name. Sessions with visible stuck prompts come first, followed by sessions with visible overdue items under every sort, name included. |
| Your to-dos | date, most overdue first, session. The sort orders the items inside each group (and inside each kind under a day); the groups themselves always run in time order, and Undated is always by session, then text. |
| Sessions | last activity, name |
| Resume | last active, name |
| Indexes | name, problems first |

### Groups

Sessions are grouped by the folder they run in. The rules live in `~/.config/fleetwatch/groups.toml`, which fleetwatch writes on first run if it is missing:

```toml
[[group]]
name = "Work"
paths = ["~/code/work"]

[overrides]
"Side Project" = "Personal"
```

- A session's `cwd` joins the group whose path is the longest match (whole folders, `~` expanded). A session matching nothing is under **Other**. An `[overrides]` entry pins one session, by name, and beats the paths. An `[override_ids]` entry pins by sessionId, is matched first, and so follows the session through a rename.
- `G` turns group headers on or off on the Needs you, Sessions and Resume tabs. Each header is a folding section with a count; whether it is open is remembered. On Your to-dos, `G` cycles by day (the default), by project folder and no groups; the day groups' folds are remembered like any other.
- `m` on a session opens a picker (the known groups plus "New group...") and writes the choice into `[overrides]` (and the sessionId into `[override_ids]`) with a targeted edit that keeps your comments and order. The next refresh shows the move.
- A `groups.toml` that does not parse never stops fleetwatch: it shows a message and every session is under Other. Fix the file and the next refresh picks it up.
- With groups on, the Sessions tab lists each group's sessions in the chosen order instead of the Working, Gone quiet and Idle sections (each row still shows its state). Unattached helpers and stale records stay below the groups.
- `fleetwatch --json` adds a `group` to every session. `fleetwatch --once --groups` appends a BY GROUP block; without `--groups` the text output is unchanged.

Group headers on Needs you, Your to-dos (grouped by project folder) and Sessions (including the Working, Gone quiet and Idle headings when grouping is off) show nonzero item counts beside the group name, most urgent first: prompts, silent sessions, questions, overdue, due today and other to-dos, the same open or folded (Sessions leads with its session count). On a narrow terminal the words shorten (`1 stuck · 3 q · 2 overdue · 1 today · 4 to-do`) and then to markers (`!` prompt, `~` silent, `?` question, `⏰` overdue, `◷` due today, `✎` to-do) without cutting the group name.

What fleetwatch remembers (sort per tab, `G` on or off, the To-dos grouping `todo_group` (`time`, `folder` or `none`; `time` when missing), which group headers are closed, local fallback holds under `holds`, and hidden Resume session IDs under `resume_hidden`) is in `~/.config/fleetwatch/state.json`, written atomically. Hidden session changes share a state file lock with board saves. Snoozed and done items with an attributable status file are recorded in that file. A corrupt state file falls back to the defaults with a message. A state file from the first layout (version 1, with separate Coming up and To-dos tabs) is re-keyed when it loads: Coming up keeps its sort, the old to-dos sort is dropped, and the Sessions and Resume sorts and group folds move down one place. `FLEETWATCH_CONFIG_DIR` points both files elsewhere.

Each session appears once. The board finds child sessions by process ancestry and counts them under their top-most parent. With no parent and no status file, a session with a generated name counts as an unattached helper. `--all` lists stale records.

### Jump to a session's iTerm tab

Press Enter (or `g`), or double click, on any row in any tab: a session, a question, a reminder, a to-do row (they jump to their session), or a helper row. A helper jumps to its own tab when it is in iTerm2 and otherwise to its parent's. On a section header (Working or a folder group, for example) Enter folds it instead. iTerm2 selects that session's tab, raises its window and activates; macOS follows to the window's Space. The status line shows `jumped to <name>`.

- A session maps to a tab by its registry pid: `ps -axo pid=,tty=` (run once) gives every pid's terminal, and `osascript` lists every iTerm2 session's tty. On snapshots, fleetwatch reuses that tab lookup until the terminal set changes or a minute passes. Sessions outside iTerm (VS Code, the desktop app, background jobs) show a toast saying so.
- On recent macOS, every new `osascript` process that sends an Apple Event consumes a WindowServer port. Keep polling callers from launching `osascript` on each check, including persona modules and plugins.
- The tty reaches AppleScript as `argv` only, after it matches `^/dev/ttys[0-9]+$`. It is never part of the script text.
- If iTerm2 is not running or Automation permission is missing, pressing Enter shows `could not reach iTerm2: <reason>`. The first jump may prompt macOS once to let your terminal control iTerm2; click Allow.
- `FLEETWATCH_OSASCRIPT` and `FLEETWATCH_TTY_CMD` override the two commands (used by the tests).

On a Resume row, Enter resumes instead (see Resume and park); `g` jumps when that session is running.

### Send a message to a session

Press `t` on a row to type one line into that session's Claude Code prompt without leaving the board. A box names the session, the terminal and the start of the session ID the text will go to (`to ttys012 · 3fa9c1d2`), and its folder; Enter sends and Esc cancels. The text arrives as input typed at the session's own terminal, so it carries your authority ("yes, go ahead with the merge", "move this to-do to tomorrow"); a message passed between sessions never does. The tab is not raised, so the board keeps focus, and the status line says `sent to <name>`. fleetwatch never stores or logs the message. A session that is working receives it as a message typed mid-turn.

Because the text carries your authority, where it goes is decided by one rule: **a row sends only to the session whose own data made the row, found by that session's ID.** Nothing is looked up by name, nothing falls back from a helper to its parent, and a row that cannot name one running session by its ID refuses and types nothing.

| Row | `t` sends to |
|---|---|
| A session's row (Needs you, Sessions) | that session |
| A helper's line, a "helper stuck" line, an unattached helper | the helper, in its own tab; never its parent |
| A question | the session or helper that asked it |
| A to-do, reminder or task | the session or helper whose status file reports it; when several do, a picker lists them |
| A running session on the Resume tab | that session |
| A session that is not running (tagged `not running`, Stale, a stopped Resume row) | nothing: `<name> is not running` |
| A section header, an Indexes row, a Watches row | nothing: `t works on a session, question or to-do row` |

A question or to-do counts as a session's own only when the status file it came from names that session's ID. A status file with no `sessionId` is shown under every session of that name, so nothing says which of them wrote it, and `t` on its questions and items says `cannot tell which session this row is`. So does any row whose session has no ID in the registry. A helper with no iTerm2 tab of its own says `<name> is not in an iTerm2 tab`.

Two running sessions can share a name and a folder. The picker and the box both lead with the terminal and the session ID, shown far enough to differ, so the two never read the same, even when a long name or folder is cut off.

The board redraws every few seconds, and two things keep a redraw from moving your message:

- A question row is tracked by who asked it and which question it is, not by its number in the list. The box also remembers the question's wording: if the session rewords the question while the box is open, Enter refuses with `that question was reworded since this box opened` once the board's next refresh shows the new wording. When the highlighted question is answered, the cursor does not slide onto the next one. If a refresh removes the highlighted row, or folding hides it, the cursor lands on another row and the first `t` there only says `the highlighted row changed; check it, then press t again`.
- A box opened on a question remembers that question. If it is answered or withdrawn before you press Enter, the box says `that question is no longer asked` and sends nothing.

The target is checked again at the moment you press Enter, from fresh reads and never from the last refresh. A refusal appears in the box and keeps your text, and nothing is typed:

- The registry no longer ties that session ID to that process, or ties more than one session to it (`cannot tell which session is in <name>'s terminal`).
- The session is at a prompt (registry status `blocked` or `waiting`, the Needs you "stuck on a prompt" rows). Typed text would answer the prompt instead of reaching Claude, so the box says `<name> is at a prompt; answer it in its tab`. Only `idle`, `busy` and `shell` (Claude with a background shell running) are sent to; an empty or unrecognized status is refused, since fleetwatch cannot tell whether a prompt is open.
- What the terminal is running is not that session's Claude Code. The terminal's foreground process must be the session's own `claude` process, neither stopped nor exited; a shell, `less`, `vim` or `ssh` is refused and named, for example after Ctrl-Z put the session in the background. Text typed into a shell would run as a command.
- Claude started a program that is not a known helper. What Claude starts shares its foreground process group, and the editor Ctrl-G opens reads the terminal from there. Only these may share the group: caffeinate, node, uv, dart, Python in any version, an executable whose name contains `mcp`, and any name you list under `[send] helpers` in `settings.toml` (the executable's own name, as `ps -o ucomm` shows it, such as `helpers = ["docker"]`). A shell there is a command that may read the terminal, whatever its arguments, so it refuses with `<name> is running a command; try again when it finishes`. Anything else is refused and named, `vim is running in <name>; finish there first`.
- iTerm2 is not running or has no session on that terminal.
- The message is empty, longer than 2,000 characters, or holds a newline, tab or other control character. One line only: a pasted line break is refused with a note in the box rather than trimmed.

Delivery is AppleScript `write text` through `osascript`, with the terminal and the message passed as arguments and never inside the script text, so quotes, backslashes and script-looking text arrive as plain characters. The write is addressed to the session of a tab whose tty is the target, in a window named by its ID, so iTerm2 itself matches the terminal when it performs the write. The message is typed with `newline no` and the return follows as a second write, because Claude Code treats a single `write text` as a paste and the return that ends a paste can land inside the input box without submitting it. The two writes are separate `osascript` calls a fifth of a second or more apart, and every check runs again between them, the prompt state last: if one fails, the return is not sent and the box says `typed but not submitted: <reason>; check its tab`, with the text left in the session's input box. A timeout while typing is reported the same way, since the text may have landed.

Limits:

- Each write follows its last check by the time `osascript` takes to start and find the tab, typically a few tenths of a second. A prompt that opens inside that gap receives the keystrokes, so a one-character message such as `1` or `y` could answer it even though the return is withheld.
- With iTerm2's Broadcast Input on, both writes go to every pane in the broadcast, shells included; only the target's terminal is checked. Turn Broadcast Input off before you send.
- Input iTerm2 holds back (Toggle Buffer Input) is delivered when released, without another check, and reaches the shell if Claude has exited by then.
- If iTerm2 quits between the check that it is running and the send, the send can launch it again.
- An interactive program that runs on one of the allowed runtimes (a Python or Node program run by its interpreter) passes the foreground check. A program is read by the first word of its executable's name, so one whose name starts with an allowed name and a space passes too. The built-in list is caffeinate, node, uv, dart, Python and names containing `mcp`; `[send] helpers` in `settings.toml` adds to it, so list only programs that never read the terminal. A shell listed there is still refused, and an invalid value adds nothing.
- The message is an argument of the first `osascript` call, so while that call runs (a few tenths of a second) other users on the same machine can read it in the process list. fleetwatch itself never stores or logs it.
- Claude Code briefly runs helpers of its own in that group, such as the keychain read (`security`). A send that lands on one is refused and named; send again. If it lands between the two writes, the text is typed but not submitted.
- A half-typed draft in the session's prompt is submitted together with the message.
- Terminals other than iTerm2 are not supported, and one message goes to one session.

**Ctrl-T, the review message.** Ctrl-T jumps like Enter, after typing one standing message into the session's prompt, so you do not retype the same request on every session that is waiting on you. It works on a session, question or to-do row of the board (the target is the one `t` would pick, with the same picker when a to-do names several sessions), in the Ctrl-K finder on the highlighted session, and in the `fleetwatch jump` window. The message goes by the path `t` uses, `t`'s delivery rule and every refusal above included, and it is typed and submitted before the jump, so it is already in the prompt when the tab comes forward. When it is refused nothing is typed, the jump still happens, and the status line (or the finder's message row) says `review request not sent: <reason>`. The `fleetwatch jump` window leaves after a jump unless the message was refused, so the reason stays readable: it stays until the next key press, and a reload when the window regains focus does not clear it. When the setting was not usable and the default went out, the window shows the warning for two seconds before it leaves. Only one review request runs at a time, so a second Ctrl-T while one is being sent says `a review request is already being sent`. Ctrl-T is not Tab, which switches tabs on the board.

The message is `[jump] review_message` in `settings.toml`, read again at every press; the Settings tab (6) edits, resets and previews it. The default is `Please go through your pending questions and only the to-dos that are overdue or due today with me, one at a time, using the AskUserQuestion tool, and give me the context for each. Leave to-dos due later for another time.` A value that is not one line of text, is empty, or is longer than 2,000 characters is not used: the default is sent and the message names the setting.

In `--demo`, `t` only says `demo: t would send to <name>`, and Ctrl-T says the same about the review message. `FLEETWATCH_FG_CMD` overrides the command that reads a terminal's foreground processes (the tests use it, as they use `FLEETWATCH_OSASCRIPT` and `FLEETWATCH_TTY_CMD`).

### Hotkey window

    fleetwatch iterm install

writes an iTerm2 Dynamic Profile named `fleetwatch` to `~/Library/Application Support/iTerm2/DynamicProfiles/fleetwatch.json`. The profile is a Hotkey Window on Control-Shift-F, full width at the top of the screen, floating over all Spaces and staying pinned when focus moves; the profile turns floating on itself, so it does not depend on your Default profile. It runs your login shell (`$SHELL`) interactively with the absolute path of the `fleetwatch` that ran the install, so it reads the PATH from your shell's rc files. The profile keeps a fixed GUID, so installing again replaces that one entry and keeps any other profile in the same file, and an older `fleet.json` profile with the same GUID is removed; any other file in that folder is left alone. A different `fleetwatch.json` that is not this profile is never overwritten. `FLEETWATCH_ITERM_PROFILES_DIR` points the install at another folder. On a system that is not macOS the command says the overlay needs iTerm2 on macOS and exits 0. The profile sets an empty trigger list, so triggers inherited from the Default profile, such as the ones iTerm2's Claude Code integration adds to show its agent toolbar, don't fire over the board. `iterm/fleetwatch.json` is the same profile as a reference copy, for installing by hand.

The same command installs a second profile, `fleetwatch jump`, in `fleetwatch-jump.json` beside the first. It is a compact window (80 columns by 16 rows, not full width) on Control-Shift-D, floating over all Spaces, with the same empty trigger list, and it runs `fleetwatch jump` the way the board's profile runs `fleetwatch`. Its GUID is fixed too, `iterm/fleetwatch-jump.json` is its reference copy, and `iterm status` and `iterm uninstall` cover both profiles. To keep Control-Shift-D free, set `jump_window = false` under `[iterm]` in `settings.toml` (see Settings); the install then writes only the board's profile, removes fleetwatch's jump profile if an earlier install wrote it (other profiles in that file stay), and `iterm status` says the jump window is turned off. The default is to install it.

iTerm2 loads the profile within a second or two. Press Control-Shift-F from anywhere; press it again to hide the window (iTerm2's own behaviour). Control-Shift-F hides the window; `q` quits fleetwatch. Quitting closes the window, and the next press opens a fresh one.

If Control-Shift-F does nothing, set the hotkey once in the UI: Settings, Profiles, fleetwatch, Keys, check "A hotkey opens a dedicated window with this profile", click "Configure Hotkey Window", record Control-Shift-F, and under Window set Space to "All Spaces" and "Floating window" on. The same steps apply to the `fleetwatch jump` profile with Control-Shift-D if that key does nothing.

### The radar mark

A small radar floats over the bottom right corner of the board, above the hint line and the tab bar: rings, a sweep that advances one step per refresh, and a few blips. It takes no room from the lists. One blip is amber while Needs you has items and teal when nothing needs you. On a terminal under 32 rows or 100 columns it is hidden, and where the terminal is not UTF-8 it is drawn in plain ASCII. It is decoration only: everything it signals is also written on the board. `--once` and `--json` never print it.

### The Indexes tab

Open a session index row to see its exchange counts by provider and how many agent runs
were placed by launch, by folder, or by catch-all on the last successful refresh.

Tab 5 shows the health of every registered index, grouped by trust group, without opening any of them. Each row gives the kind (session or plain), when it last refreshed and whether that worked, whether it is stale, whether the protection check passes for a protected group, and its exchange and corpus file counts. An index is stale when its last refresh is older than twice the refresh schedule's interval plus the length of the last completed `refresh --all` run (that extra time never exceeds the twice-interval base), or older than two days when no schedule is installed. A long scheduled `refresh --all` run does not make the indexes it finished early look stale. That run writes a small marker (`logs/refresh_run.json` in the index data folder, holding only its start and end times, the names it finished, the name it is refreshing and the names it has not reached). An index the run finished counts as current until the run ended, and as waiting while the run is still going. An index the run skipped is judged by its own last refresh. A schedule that stopped flags every index once the last run ended more than twice the interval plus that run's length ago. It shows statuses and numbers only: a failure is named by a category such as `build`, never by its error text, and nothing from a corpus, probe, tag or path is shown. The board only reads; it never refreshes or writes an index. Each row names its owner session (`owner: NAME`, with `running` or `can resume` when the owner is a session fleetwatch can reach, or `no owner session`), matched by the registry's owner session id first and then by its name. Each problem row also carries a next step, one short line with the command and `(y copies)`: a failed refresh gives `fleetwatch index status NAME`, a refusal `fleetwatch index verify NAME`, a stale index `fleetwatch index schedule install` (no schedule installed) or `fleetwatch index schedule status`, and an index that never refreshed `fleetwatch index refresh NAME`. `y` copies the first one. An index whose refresh lock is fresh shows `refreshing now`, and while any refresh is running an index it has not reached yet shows `waiting for the running refresh`; neither is flagged as a problem. An index that failed, is refused by the protection check or is stale also appears in an Indexes section on Needs you, with the same owner and next step. An index whose scheduled refresh keeps failing (3 runs in a row or 6 hours by default, see Settings) also says `failed N runs in a row`, with `fleetwatch doctor` as its next step, which names the last error's first line. Enter on an index row, here or on Needs you, goes to its owner: it jumps to the owner's iTerm2 tab when the owner is running, resumes the owner exactly as Enter does on the Resume tab (same checks, same refusals) when it is not, and with no owner or nothing to resume it says which command to run from a terminal. Space folds the row. In `--demo`, Enter only says what it would do. `y` on an index row of this tab copies the row's next command when it has a problem, and `fleetwatch search --index NAME "` for a healthy index, ready for a query. `z` opens or closes every row, and `s` sorts by name or by problems first. Without the `memory` extra the tab says to install `fleetwatch[memory]`.

<p align="center">
  <img src="docs/images/board-indexes.png" width="900" alt="The Indexes tab on the demo data, every row open, grouped by trust group. archive: release-history, whose last refresh failed (build) 40 minutes ago, with the next step `fleetwatch index status release-history (y copies)`, owner Pricing Page (can resume). ferpa: advising-notes, protection refused (settings), with the next step `fleetwatch index verify advising-notes (y copies)`, and no owner session. team: nightly-notes, waiting for the running refresh; site-docs, stale, with the next step `fleetwatch index schedule status (y copies)`, owner Docs Site (running); storefront-sessions, refreshed 14 minutes ago, owner Billing API (running), with exchange counts by provider and agent run placements; and support-faq, refreshing now, owner Status Page (can resume). The hint line offers Enter to go to the owner and y to copy.">
</p>

### The Settings tab

Tab 6 lists the options the board can change for you, so you need not find the file, the section and the key. Each row shows the option's name, the value `settings.toml` gives it (or `default`) and a line on what it does; Space opens the row to show its key and its default. A `*` before an option's name marks a value that differs from its default; the tab's label carries no count. The line under the list names the file, `Saved in ~/.config/fleetwatch/settings.toml; edit other options there`. The tab lists these options:

| Option | Key | Default | What it does |
| --- | --- | --- | --- |
| Review message | `[jump] review_message` | the review prompt | one line Ctrl-T types into a session before jumping to it |
| Opening tab | `[board] start_tab` | `needs` | the tab the board opens on: `needs`, `todos`, `sessions`, `resume`, `indexes` or `settings`; read when the board starts |
| Refresh interval | `[board] interval` | `5` | seconds between refreshes, 1 to 3600; read on every refresh; the `--interval` flag wins |
| To-do look-ahead | `[board] horizon_days` | `all` | hides dated to-dos due more than this many days out on Your to-dos, rows and counts alike: a whole number of days, 1 to 3650, or `all`; overdue, due-today and undated items never hide; the To-dos tab's sort line says how many are hidden; read on every refresh; `--once` and `--json` keep their own `--horizon` window |
| Name suffixes | `[board] name_suffixes` | none | words hidden at the end of session names on Your to-dos and in `--once` timelines (see Settings) |

- **Enter** opens a box holding the current value. It checks the value as you type and shows why one is refused (for the review message: a line break, a tab or another control character, an empty value, more than 2,000 characters; for a number: not a whole number or out of range); a pasted line break is refused outright. Enter saves only a valid value, and Esc leaves the file alone. Saving the default while the key is unset writes nothing, so a later release's better default still reaches you, and the option shows no star.
- **Enter on Name suffixes** opens a small editor with one word per line. Each word must be nonempty and hold no space or control character; blank lines are ignored. Under the words, the editor previews how a few session names would look on Your to-dos and in `--once` timelines. Ctrl-S saves a valid list and Esc leaves the file alone. A list whose array holds comments is refused, so an edit never drops them; edit it by hand.
- **r** resets the option: after you confirm, the key is removed from the file and the default applies.
- **R** resets everything: it names every option it will remove, asks, then removes those keys in one verified write. Keys the tab does not manage, comments, blank lines and order stay. A key held in an inline table is left alone and named.
- **p** previews the option: for the review message, exactly the text Ctrl-T types, as the file stands now, with the warning Ctrl-T would give for a value it cannot use; for name suffixes, how the saved words shorten session names on Your to-dos and in `--once` timelines.

The tab writes only the one key. Every comment, blank line, other key and the order of the file stay as they were; a key that is missing goes at the end of its table, and a missing table at the end of the file. The tab refuses to write a file that does not parse, says why under the list, and writes nothing until you fix it by hand. Before it saves, it parses the edited text again and writes only when every other setting is unchanged and the key holds exactly the new value. The write is atomic (a temporary file in the same folder, synced, then renamed over the old one), keeps the file's permissions, follows a symlinked `settings.toml` to the real file, and is refused when another program saved the file in the meantime. The tab reads the file again at every refresh, so a hand edit shows up on the next poll, and Ctrl-T reads it at every press.

A key inside an inline table (`jump = { review_message = "..." }`) is never edited; the tab says so, and when the key is not set it says the table is inline.

Paths, trust and protected groups, routing, the programs fleetwatch runs and other settings that guard what it reads, writes or shares never appear on the tab: change those in the file. So do `timezone` and `owner_name`, which change how transcripts are stored and indexed.

### Resume and park

Finish with a session for now, and find it by name months later without remembering its folder.

**What is listed.** Only main sessions you gave a custom name (`/rename` or `claude -n`). Helpers, subagents, worktree lanes and unnamed sessions are left out, which takes about 5,600 transcripts down to about 40. A helper is a transcript whose `entrypoint` starts with `sdk-` (a `-p` or SDK run) or that is a sidechain. A worktree lane is a launch folder under `worktrees/`, `*-worktrees/` or `wt-*/`. Anything you park shows whatever it is. Two sessions of one name both show, told apart by folder and date.

**The command line.**

```
fleetwatch resume                 # list what can be resumed, parked first, then newest first; choose by number
fleetwatch resume grant           # one match opens it; several list with folder and date, and you choose
fleetwatch resume 008a7891        # a session ID prefix also works, for two sessions of one name
fleetwatch resume grant --here    # resume in this terminal instead of a new window
fleetwatch resume --hidden        # list hidden sessions
fleetwatch resume hide "Billing API"  # hide a named session
fleetwatch resume unhide 008a7891     # unhide by session ID prefix
fleetwatch resume hide --older-than 30d --dry-run  # preview a bulk hide
fleetwatch resume hide --older-than 30d --unnamed  # also include unnamed sessions
```

Matching is loose on name and persona, best band only: an exact name, then word starts and initials (`docs` finds every Docs session, `ba` finds Billing API), then substrings, then subsequences. Without a terminal it lists and stops: exit 2 for several matches, 1 for none, 3 for a session that is held. Control-C during the checks or a wait prints one line and exits 130, so a script can tell a cancellation from a refusal (1 or 3).

A new window runs `fleetwatch resume <id> --here` through your login shell, as the hotkey profile runs fleetwatch, and closes when the session ends. Only the session ID is in that command, so a folder or session name never passes through a shell, and nothing is typed into a prompt. fleetwatch checks again in the new window. A refusal there waits for Enter, so the window does not vanish with the reason in it. When iTerm2 cannot be reached, fleetwatch prints that same `fleetwatch resume <id> --here` line to paste instead, so a pasted resume still takes the session's lock and runs every check.

**The Resume tab.** A closed row shows the name, date, folder and, for a parked session, its note. Space opens it to the left-off line and the full folder; `i` opens a details view with the session ID, the full folder and the transcript path, plus the left-off line and any parked note (Esc closes it); `z` opens or closes every row. Enter resumes in this terminal: fleetwatch exits, the terminal is restored, and it chdirs and execs `claude --resume <id>`, so nothing is left wrapping the session. `o` opens a new iTerm window instead and fleetwatch stays. `/` finds by part of a name, persona or folder; Enter resumes and Ctrl-O opens a new window. `s` sorts and `G` groups, as on other tabs. `H` hides the highlighted session from the default list; `U` shows hidden sessions with a `hidden` label, and `H` on one unhides it. These uppercase keys leave `h` for closing a row and `u` for unparking. Hiding changes only fleetwatch's state: transcripts, their folders and archive copies stay where they are, including in the agent host's resume list. `fleetwatch resume --hidden` lists hidden sessions, and `fleetwatch resume ID` can still reopen one without unhiding it. `fleetwatch resume hide NAME|ID...` and `unhide` resolve names as before and resolve full IDs or ID prefixes of at least eight hex characters among all sessions, including hidden and unnamed ones. An ambiguous match lists candidates and changes nothing. `hide --older-than 30d` prints its selections before hiding them, skips running and background sessions, and selects only custom-named sessions unless `--unnamed` is given; add `--dry-run` to preview the same selection without changing it. In the fleetwatch hotkey window Enter also opens a new window, because that window is fleetwatch's and floats over everything.

**Where it left off.** Every stopped session's opened row shows where it left off, taken from its last status file (found by session ID, then by name, in the status folder or `.pruned/`): `was: <working_on> · next: <date> <your earliest dated item> · N questions · status <age> ago`. Nothing has to happen when the session closes. A session with no status file shows no line. The command-line list shows the same line, and resuming prints it.

**Parking.** A note is all it is: no conditions or dates. It shows on the closed row, above the left-off line, which appears when the row is opened. Parking is for you, or for a session right before you close it: an open session that parks itself changes nothing until it closes.

```
fleetwatch park --note "grant submitted, waiting on award notice"   # from inside a session: finds the caller as write-status does
fleetwatch park grant --note "..."                                  # by name; running it again replaces the note
fleetwatch unpark grant                                             # or `fleetwatch unpark` from inside the session
```

`p` on a row of any tab parks it, or edits its note, and `u` unparks. Resuming a session unparks it and prints the note, since it is no longer finished for now. You can park a session that is still running; it shows on the Resume tab tagged `running`. Parked state is in `~/.config/fleetwatch/parked.json`, keyed by session ID, under a lock so that sessions parking at once do not drop each other's notes. `fleetwatch write-status` and `fleetwatch prune` work in the status folder and never touch it. A file that does not parse is reported and never replaced.

**When fleetwatch refuses.**

- **Still running.** Two processes on one transcript would corrupt it, so fleetwatch refuses, says so and offers the iTerm jump. Liveness is read fresh at the moment of the resume, not from the list on screen. After `o` opens a window, the same session cannot be opened again for 30 seconds, since a new session takes a few seconds to register.
- **Being resumed in another window.** Two resumes of one session started together (two restored windows of one session, say) would both find nothing running, because a new claude takes a few seconds to register. So each resume first takes a lock for that session, a file in a folder of its own at the root of the projects folder (`~/.claude/projects/.fleetwatch-resume-locks/<id>.lock`, or under `FLEETWATCH_PROJECTS_DIR`). The lock lives beside the transcripts, not in fleetwatch's state folder, so two fleetwatch runs with different state or config folders still share one lock for a transcript. The archive copies only transcripts and session folders, so it never copies this folder. It keeps the lock through its checks and any wait, records its process ID in the lock file, and the claude it starts in its own terminal holds the lock for as long as it runs; the system releases it when the last process holding it exits. A second resume while the lock is held starts nothing and says `<name> is being resumed in another window.`, with the lock file's path and an `lsof` line that shows what holds it, exiting 3 like the running-session refusal. When the session already shows as running, you get the running-session refusal and the jump instead, and the lock is given up before the jump prompt waits for you. A lock can outlive the resume it was taken for: a claude that switches to another session in place (`/clear`, or `/resume` into another one) keeps it, and so does a child process that outlives its claude. So when the process recorded in the lock has exited, or is registered on a different session, the resume takes the lock over, with a one-line warning that names its file: it removes the stale lock file, makes a new one and holds that. Two resumes that find one stale lock at the same moment contend for the new file, and one of them is refused. A holder counts as moved to another session only when the session registry shows its process on that session; if Claude Code has not recorded the switch there, the refusal stays, which is the safe side. So does the refusal for a `claude` started through a wrapper that spawns it rather than replacing itself with it (`exec`): the recorded process ID is the wrapper's, which the registry never shows. A new holder gets a moment (0.2 s) to record its process ID after taking the lock before an older recorded ID counts as its holder; one stalled for longer (a stopped process, say) can be taken over. Lock files are left in place after use, one per session ever resumed plus one `.takeover` file: removing a lock file safely while another process may be opening it is itself racy, and each is a few bytes. `fleetwatch resume` without `--here` gives up the lock before opening the window, `o` never takes it, and the fleetwatch in the new window takes it. If the lock folder cannot be created or opened (a read-only projects folder, for example), fleetwatch prints one warning line and resumes without the lock. It does the same, without creating anything in it, when the lock folder already exists but is a link, belongs to another user, or can be written by a group or other users, and when an existing lock file is not a regular file you own: anyone who could replace a lock file could let two resumes through.
- **A background session.** `claude agents` lists these even with no process. fleetwatch leaves them off the list and, when you name one, gives you `claude attach <id>`. If it is a leftover record with nothing running, moving `~/.claude/jobs/<id>` aside clears it.
- **Can't tell, or written a minute ago.** If `claude agents` or the sessions folder can't be read, fleetwatch can't tell what is running and starts nothing. A transcript written in the last 60 seconds is refused as in use, which covers a process fleetwatch can't see yet. With `--here` (the command a window that Resume opened runs, and so what a restored window runs after a quick terminal restart), and on Enter on the Resume tab, which resumes in this terminal, fleetwatch instead says it will retry, waits until the transcript is 60 seconds old plus 2, and runs every check again, the running-session check included. It retries at most twice and waits at most 3 minutes in all; a transcript still being written by then keeps the refusal. A transcript that can no longer be read when the checks run (deleted during the wait, say) is refused as missing, exit 1. Control-C during the wait starts nothing and exits 130. A resume that opens a new window (`fleetwatch resume` without `--here`, or `o`) is refused at once.
- **A folder that can't be used.** A launch folder that is not an absolute path, or that holds any control character (a newline or an escape sequence, say), is refused and tagged `folder unusable`, not escaped. Folder names come from transcripts and reach terminals and shell lines. Text from `parked.json` is cleaned the same way, since that file can be edited by hand, and an entry whose key is not a session ID is ignored.
- **Folder gone** (a removed worktree, for example). The row says `folder gone` and fleetwatch will not start claude anywhere else. Claude Code itself would resume from any folder, but the session would then run there, with that folder's files, CLAUDE.md and project memory.

**A persona's loop does not come back.** Scheduled loops are session-only crons, so they do not survive a session ending. A resumed persona returns without its cron and you start its loop again. fleetwatch says so when it resumes a session whose status file names a persona.

**Where it looks.** Transcripts are `~/.claude/projects/<slug>/<sessionId>.jsonl` (`FLEETWATCH_PROJECTS_DIR`, `--projects-dir`). The folder is the transcript's first `cwd`, the launch folder, since later records follow the session around. The name is its last `custom-title` record, since sessions get renamed. A transcript that Claude Code's retention sweep removed but the archive's `projects` folder still holds (see [Archive and restore](#archive-and-restore); `FLEETWATCH_ARCHIVE_DIR`, `--archive-dir`) shows as `archived`; resuming copies it back, with its folder of subagents and tool results, and the archive keeps its copy.

**Speed.** The scan runs on a worker thread that starts after the first snapshot and again every 60 seconds, so it never holds up startup or a refresh. Its cache, `~/.config/fleetwatch/resume-cache.json`, is keyed by file size and mtime: an unchanged transcript costs one stat, a grown one is read only from where it ended, and a helper is never read past its first records. Delete the cache at any time; the next scan rebuilds it. `FLEETWATCH_CLAUDE_CMD` and `FLEETWATCH_SELF_CMD` replace the `claude` and `fleetwatch` commands (used by the tests).

### Archive and restore

Claude Code's retention sweep deletes old transcripts. `fleetwatch archive run` copies them somewhere the sweep does not reach, and `fleetwatch archive install` runs it every hour.

```
fleetwatch archive install        # install the hourly job (local.fleetwatch.archive); on macOS it also loads it, on Linux `fleetwatch install` starts the timer
fleetwatch archive run            # copy new and changed transcripts now
fleetwatch archive status         # the last run, its age, and live transcripts with no archive copy
fleetwatch archive status --json
fleetwatch archive uninstall      # remove the job (on Linux `fleetwatch uninstall` stops the timer); the archive keeps every copy
fleetwatch restore --list         # sessions only the archive has, and any that cannot be restored
fleetwatch restore NAME           # copy one back, by name, session ID prefix or project folder name
```

**What a run copies.** Each project folder's main transcripts (`<slug>/*.jsonl`), every file in a session's own folder beside it (`subagents/`, `tool-results/`), and `~/.claude/history.jsonl`. It never deletes from the archive, so a transcript the sweep removed stays there, and it never replaces an archive copy with an older or smaller file, except a cut-off copy (one an interrupted copy left) that is exactly the start of the live file, which it replaces whatever the times. `fleetwatch doctor` warns about a shorter archive copy that differs from the live file's start. It uses rsync when there is one (`-a --update`, with no delete option) and a built-in copy otherwise (`--python` forces it). One run at a time holds a lock in fleetwatch's state folder; each run records itself in `~/.local/state/fleetwatch/archive/last_run.json` and adds a line to `archive.log` beside it.

**Where the archive is.** `CLAUDE_SESSION_ARCHIVE_DEST`, else `[archive] dest` in `settings.toml`, else `~/.local/share/claude-session-archive/archive`. It holds `projects/` and `history.jsonl`. An archive already in that folder is used as it is.

**Replacing an older archiver.** If a LaunchAgent named `local.claude-session-archive` is installed, `archive install` loads the new job first, then unloads the old agent and moves its plist into `~/.local/state/fleetwatch/legacy/`, keeping it. If the new job cannot be loaded, the old agent is left running.

**Restore** copies a transcript back without starting it, named or not, with its folder of side files, and prints the line that resumes it. The match is an exact name, then a session ID prefix, then part of a name, then part of the project folder's name; more than one match lists them and copies nothing. Nothing in the projects folder is ever overwritten, and the archive keeps its copy. A session folder whose side files survive with no main transcript in either place is reported as unrecoverable: the main transcript was deleted before it was archived.

### Prune

Status files pile up from finished helper sessions. `fleetwatch prune` parks them in `~/.claude/state/fleetwatch/.pruned/`; it never deletes anything, and every reader ignores that folder.

A file is a candidate only when all of these hold:

1. **Not live.** No record with a live process matches its `sessionId` or name (a reused PID counts as live).
2. **Quiet.** Neither its `updated` nor the session's transcript (`~/.claude/projects/*/<sessionId>.jsonl`, `FLEETWATCH_PROJECTS_DIR`) is newer than the window (default 24h).
3. **Nothing waiting on you.** No `questions`, `upcoming` or `remind` items. Such files are listed as "kept: has open items" and never pruned.
4. **Not on the keep list.** Names are matched whole, ignoring case.
5. **Unnamed.** A session you named (`/rename` or `claude -n`) is kept by default, listed as "kept: named session" with a count, and pruned only with `--include-named`. A session is named when its transcript's newest `custom-title` record holds a title, the same record the Resume tab reads; the transcript is looked up by `sessionId` in the projects folder, then in the archive. With no transcript, only a generated name (`wt-`, `run-` or `t<N>-` prefixes, or a bare ID) shows the session unnamed. Any other name could be one you chose, so a file whose session cannot be classified (no transcript and a human-looking name, no `sessionId`, or an unreadable transcript) is kept as "kept: could not tell if named" and is never pruned, with or without `--include-named`.

```
fleetwatch prune                  # dry run: unnamed candidates, then the kept files
fleetwatch prune --yes            # move the candidates
fleetwatch prune --include-named  # count the sessions you named as candidates too
fleetwatch prune --restore NAME   # move one back by hand
fleetwatch prune --quiet 3d       # use another quiet window for this run
```

`--yes` re-derives the candidates from fresh records, moves only files you were shown, and checks the registry and the file once more immediately before each move, so a session that came back in between is skipped.

In the app, `P` opens a list of the candidates and the kept files (named and unclassified ones under their own headings); `y` prunes, `n` includes or leaves out the named sessions (the title line says which, and the list updates), and Esc cancels. The Stale section header counts the unnamed candidates.

**Restore on return.** On every load, a parked file whose session is live again (matched by `sessionId`, else by name) moves back and the status line says so. A newer status file the session already wrote is never overwritten; the parked copy stays in `.pruned/`. A different session's file under the same name is never overwritten either.

Optional `~/.config/fleetwatch/prune.toml`:

```toml
keep = ["Billing API", "Docs Site"]
quiet = "24h"
```

Without the file, the keep list is empty.

### Liveness

Live is a registry pid that answers `kill -0`, or `busy` with activity in the last 15 minutes. A session that is not live and has no activity inside the window (default 24h) is stale and hidden unless `--all`.

## Notifications

The board helps only when you look at it. `fleetwatch notify` is a separate, opt-in process that tells you when something new needs you. It reads the same records the board reads and raises a desktop notification on these transitions:

- a session becomes stuck on a permission prompt;
- a session has a new question (a question already on the board when it started does not count, and a reworded question does);
- one of your dated items becomes due today (once per item per day) or overdue (once), announced as "has an item due today" or "has an overdue item";
- an index problem appears, and once more when its failure streak passes the alert limits (3 scheduled runs in a row or 6 hours, see Settings), announced as "has failed N runs in a row": once per streak, and again only after a run succeeds and a new streak begins;
- a watch flag appears (see Watches);
- a live session's status goes silent past 3 times its `cadence_min` (kind `quiet`, off unless you list it in `kinds`). Each silence is announced once, including across notifier restarts.

It never announces what was already there when it first ran: the first run records the board silently. It makes no network calls, and the board itself never notifies, so several open boards never duplicate.

**Setup.**

    fleetwatch notify --test              # send one notification and say whether it went out
    fleetwatch notify schedule install    # write the launchd agent (macOS) or systemd user service
    launchctl bootstrap gui/$(id -u) <the path it prints>

`schedule install` prints the start command and never runs it. `fleetwatch notify --once` checks once and exits, and `fleetwatch notify --demo` prints what it would send for the built-in demo fleet and delivers nothing. Run `fleetwatch notify` with no flags to watch in a terminal.

**Delivery.** On macOS it uses `terminal-notifier` when it is on your PATH, and a click on the banner raises that session's iTerm2 tab (the same jump as `fleetwatch jump NAME`, also available on its own with `--session-id ID`). Without it, `osascript` posts the banner and a click does nothing. The notifier picks its delivery once, when it starts: after installing `terminal-notifier`, restart it (`launchctl kickstart -k gui/$(id -u)/local.fleetwatch.notify`). On Linux it uses `notify-send`. Anywhere else it prints one line. `FLEETWATCH_NOTIFY_BACKEND=print` forces the printed line. Names and text go to these tools as separate arguments, never through a shell and never inside script source, because session names and questions are untrusted text. The operating system's Do Not Disturb applies as usual.

**Privacy.** By default a banner shows the session name and the kind of event only ("Billing API is stuck on a prompt", "Checkout Flow has a new question"). `show_text = true` adds detail to a banner, so it is off by default: the text of a question or to-do, which can appear during a screen share or a lecture, and for the other kinds a short summary built by fleetwatch. An index banner then names the problem as a category (`last refresh failed (build)`, `stale`), and a watch banner gives the repo name, a count and a category. Those two are never outside text: nothing from inside an index, from a watch's GitHub data or from an error message is ever shown, with or without `show_text`.

**Settings** (in `settings.toml`, re-read on every poll, so an edit applies without a restart; an invalid value is reported and the previous settings stay in force):

```toml
[notify]
enabled = true                    # false: keep watching, announce nothing
kinds = ["stuck", "question", "due", "index", "watch"]   # also "quiet", which is off unless listed
show_text = false                 # true: add the question or item text to the banner
quiet_hours = "22:00-07:00"       # local time; "" (the default) means none
poll_seconds = 20
```

**Limits.** At most one notification per session per kind per 10 minutes, and at most 5 a minute overall: anything beyond that becomes one summary ("4 more sessions need you", or "6 more need you (3 sessions, 3 indexes)" when indexes are among them). A session with a due-today item and an overdue item gets one banner for each. Quiet hours hold everything and send one summary when they end. A kind you leave out of `kinds`, or anything seen while `enabled` is false, is skipped for good rather than saved up.

**What it keeps.** The record of what it has announced is `notify-state.json` in the state folder (`$XDG_STATE_HOME/fleetwatch`, else `~/.local/state/fleetwatch`), readable only by you. It holds session names, hashes and times, never question text, so a restart does not repeat itself and does not miss what arrived while it was stopped.

**Stopping it.** Press Control-C, or send SIGTERM or SIGHUP: it exits cleanly and sleeps between polls, so it never spins. To remove the background service run `fleetwatch notify schedule remove`, then the `launchctl bootout` (or `systemctl --user disable --now`) command it prints.

## How sessions report

The board reads four inputs. The `status`, `write-status` and `prune` commands write to the status folder. Snooze and done on the board also write to an attributable status file; a refused write uses local state instead. The board keeps `state.json` and `groups.toml` in the config folder, and writes `settings.toml` only when you change an option on its Settings tab.

1. `claude agents --json` (override with `--command` or `FLEETWATCH_AGENTS_CMD`). Interactive entries carry `status`, background entries carry `state`; both are read. On failure or an unexpected shape, one warning prints and the registry carries on alone.
2. `~/.claude/sessions/*.json` (`--sessions-dir`, `FLEETWATCH_SESSIONS_DIR`). Only `.json` files are opened, never `.key`. Registry status `waiting` and `blocked` both mean a prompt is waiting.
3. `~/.claude/jobs/<id>/state.json` for background entries with no live pid. Only `state` and `updatedAt` are read (`--jobs-dir`, `FLEETWATCH_JOBS_DIR`).
4. `~/.claude/state/fleetwatch/*.json` (`--status-dir`, `FLEETWATCH_STATUS_DIR`), written by each session:

```json
{"session": "Name", "persona": "Robin", "updated": "2026-10-18T15:12:00-06:00",
 "cadence_min": 15, "working_on": "...", "questions": ["...", {"q": "...", "since": "2026-10-18T15:12:00-06:00"}], "upcoming": [{"id": "abcd1234", "what": "...", "due": "2026-10-28", "kind": "deploy", "since": "2026-10-18T15:12:00-06:00", "snoozed_until": "2026-10-30"}], "remind": ["..."],
 "watches": [{"kind": "pr_stale", "repo": "example-org/widget", "days": 3}]}
```

`kind` is one of `deadline`, `deploy`, `meeting`, `milestone`, `todo` and `checkin`; anything else counts as `milestone`. `checkin` is a date to look at a task again when its real date is unknown. It behaves like `todo` everywhere (the timeline, Your to-dos) and reads `Check-in overdue` and `Check in today` on Needs you. Items without a `due` date appear as Needs a date.

**`cadence_min` is a promise.** A session that declares it commits to writing its status at least that often. A session on a loop or a schedule writes on every firing, even when nothing changed, with a current `working_on` and its open questions and to-dos carried forward. Put the write at the end of each firing, and at the start too when a firing runs long. When the newest `updated` is older than 1.5 times `cadence_min`, the board shows the session as quiet: its row reads `quiet, expected every 30 min` in yellow (for a cadence of 30), it moves to the Gone quiet group on the Sessions tab, and the header counts it under `quiet`. A write brings it back at once. A session with no `cadence_min` is never marked quiet. The same window decides when a watch's owner counts as away (see Watches). `write-status` prints a note, and still writes, when a payload sets `cadence_min` without `working_on`.

Only `session` and `updated` are required. `sessionId` is optional and stamped by `fleetwatch write-status`.

The join order is the file's `sessionId` against the live session with that ID, then the exact name. A rename therefore keeps the session's file attached: the row shows the current name, with a dim "renamed from <old>" note for 24 hours after the registry's `nameSince`. Two files with one `sessionId` count as one session, and the newest `updated` wins. A file whose `sessionId` matches no live session follows the stale rules.

### `fleetwatch status` for single changes

Run these commands from the session that owns the file. They preserve its other fields and item IDs:

```
fleetwatch status show
fleetwatch status show --json
fleetwatch status scope
fleetwatch status scope "Release notes" off
fleetwatch status scope "Release notes" on
fleetwatch status working-on "adding retry to the invoice job"
fleetwatch status todo add "Send form" --due 2026-12-10
fleetwatch status todo edit abcd1234 --due 2026-12-17
fleetwatch status todo edit abcd1234 --text "Send the signed form" --kind meeting
fleetwatch status todo edit abcd1234 --snooze 2w
fleetwatch status todo edit abcd1234 --unsnooze
fleetwatch status todo edit abcd1234 --undone
fleetwatch status todo done abcd1234
fleetwatch status todo to-question abcd1234
fleetwatch status todo remove abcd1234
fleetwatch status todo move abcd1234 --to "Billing API"
fleetwatch status todo move --all --to "Billing API"
fleetwatch status todo pull abcd1234 --from "Billing API"
fleetwatch status question add "Which form?"
fleetwatch status question edit abcd1234 --text "Which form, A or B?"
fleetwatch status question answer abcd1234
fleetwatch status question to-todo abcd1234 --due 2026-12-17 --kind checkin
fleetwatch status question move abcd1234 --to "Billing API"
fleetwatch status question pull --all --from "Billing API"
fleetwatch status clear --upcoming
fleetwatch status clear --questions
```

If a new `working_on` says it is waiting on you but has no `upcoming` item or question,
`status working-on` and `write-status` save it and print one warning with a `status todo add`
check-in command. The match ignores letter case. Add phrases with `[status] waiting_phrases`
in `settings.toml`; the defaults are `waiting on you`, `waiting for you`, `needs your`,
`your call`, `your ok` and `your approval`. Set `waiting_phrases = []` to disable the warning.

`done`, `remove`, `answer`, `to-todo` and `to-question` accept an item ID prefix of at least four characters or a unique part of its text. An empty or ambiguous match is refused, with candidates listed. `todo remove` and `clear` are intentional removals. `fleetwatch status clear --upcoming` explicitly clears every `upcoming` item without `--drop`. Use `show` first to review the current file.

`question to-todo` gives a question a due date and `checkin` kind by default. `--kind` accepts the same kinds as `todo add`. `todo to-question` raises an open to-do for a decision and refuses a done or snoozed item (unsnooze it first). Both refuse, changing nothing, when the file already holds an item of the other kind with the same ID. Both keep the ID, text, `moved_from` and `since`; a to-do without `since` gets the current time when raised. The moved item gets `converted_at`, the time of the conversion. A later full `write-status` that resends the item in its old form (the same ID, or the same text without an ID) keeps the converted form, leaves the resent copy out and prints a note naming the ID, as a snooze survives a full write; `--drop ID` lets that write remove the converted item instead. Neither action records an answer. On Needs you and Your to-dos, `v` converts the highlighted item. A question opens the date picker, which also accepts `today` or today’s date; a to-do becomes a question immediately. `v` converts one item of one session: it refuses a snoozed or done row (unsnooze or un-done it first), a to-do without an ID, a row combining multiple items, and a to-do of a session Needs you lists as not running, whose question would not show there. If Your to-dos merges copies from several sessions, pick the session's task on Needs you. If one session reported two matching items, run `fleetwatch status todo to-question ID` in that session to choose one. It leaves the owner's `updated` time alone, as `S` and `x` do.

`done`, `remove`, `answer` and both `edit` commands take an ID or a unique part of the text. `todo edit` changes only the fields given (`--due`, `--text`, `--kind`, `--snooze`, `--unsnooze`, `--undone`), keeps the item's ID and any remaining hold, and prints what changed, for example `changed abcd1234: due 2026-12-04 -> 2026-12-11`. `--snooze` accepts the same typed forms as the board picker, sets `snoozed_until`, and clears `done_at` because a snoozed item is open; `--unsnooze` removes the snooze, and `--undone` removes `done_at`. It cannot clear a due date, and it accepts a later one without `--change`. A stored to-do with no due date needs `--due` with a text, kind or date edit. `question add` and `question edit --text` refuse empty text. `question edit --text` rewords a question and keeps its ID and `since`. An edit that changes nothing says so, exits 0 and writes nothing; an unknown ID exits nonzero and changes nothing.

`todo move` and `question move` hand an item to another session in one step. `MATCH` works as it does for `done` (an ID, an ID prefix of at least four characters, or unique text), or `--all` moves every to-do or question. `--to` takes a session name or session ID. The item lands in the receiver's status file with the same ID, text, due date, kind and every other field, plus a `moved_from` stamp (`session`, `sessionId`, `at`) naming the session that held it; a later move overwrites the stamp. The command prints one line per item, for example `moved todo abcd1234 to Billing API: send the signed form`. A receiver that has a session record but has never reported status gets a status file made from its record. The other session's file is written back to the exact file it was read from, and only while that file still holds the same session ID, so a name two sessions share never overwrites a third session's file.

`todo pull` and `question pull` take items from a session that is no longer running (`--from SESSION`, with `MATCH` or `--all`). A running holder is refused: ask that session to `move` the item instead.

A move writes the receiver's file first and then removes the item from the holder's, under one lock. A crash between the two leaves the item on both boards, never on neither, and running the same command again finishes the removal: it removes the holder's copy only when the receiver's copy carries a `moved_from` stamp naming the holder. If the receiver already holds a different item with that ID, or the same item that was not moved from the holder (two identical old questions get the same ID), the command refuses and changes nothing. It also exits 2 when the session is unknown, is the caller itself, is pulled from without a status file, or the match is empty or ambiguous. Nothing is written in any of these cases. A session ID decides whether a session is running on its own, so a stopped session is never taken for live because a running session shares its name.

### `fleetwatch handover`: fold one session into another

`fleetwatch handover --to "Billing API"` run from the session that is finishing moves all of its to-dos and questions to the named session (the same code as `status todo move --all` and `status question move --all`), then attempts to transfer each index it owns under the same authorization as `index transfer`. An index transfer is refused if its group is protected or the move would expand read access. For an allowed move, handover adds the old owner's session ID to the index's transcripts so its history stays searchable. `--index NAME` (repeatable) limits the transfer to named indexes that the holder owns (the caller with `--to`, the ended session with `--from`); a named index the holder does not own is refused and left unchanged. `--no-index` skips indexes.

`fleetwatch handover --from "Widget Docs"` run from the receiving session, after Widget Docs has ended, pulls its to-dos and questions and claims each index it owned through the orphan rule of `index transfer`. A session that is still running is refused.

After `/login` changes a session ID, update your status under the same name (for example, `fleetwatch status working-on "Review the draft"`) to take over the stopped session's status file. If the old session's records are gone, only a session whose status file records the takeover can use the old ID. A login record alone gets `unknown session`. If the old ID still owns indexes, run `fleetwatch handover --from OLD_ID --dry-run` with the full ID, then repeat without `--dry-run`. Only indexes can move in this case. For a protected index, the owner must run the printed `fleetwatch index transfer` command at a terminal.

Items move first, then indexes. The command prints one line per thing moved and a summary such as `handed 3 to-dos, 1 question and 1 index to Billing API`. An index that the transfer rules refuse (a protected group, a live owner, a caller that may not transfer) is reported on stderr and skipped; the items already moved stay moved. When the index registry cannot be read, or the optional index dependencies are missing, the whole index step is refused and the summary says so. With nothing to move, the item step changes no file. If the question step fails after the to-dos have moved, the command prints the to-dos that moved, then the error, and a summary that names only what moved. `--dry-run` runs every check and prints `would ...` lines without changing anything; it also skips the startup folder migration.

Exit codes: 0 when everything requested moved (or with `--no-index`, when every item moved), 3 when any index or the index step was refused, 2 for a usage error, an unknown or running session, or a refused item step, and 1 when a status file cannot be read or written.

`todo add` requires `--due`. Stored undated items still appear under **Needs a date** and can be carried through single changes. Finish one with `fleetwatch status todo done ID-OR-TEXT`, or include it with a `due` date in a full write.

Every fleet lesson area reaches the session by default. Use `status scope` to list areas turned off, and `status scope AREA off` or `on` to change one. Area keys use collapsed whitespace and case folding, take 1 to 40 characters, and exclude control characters. You can turn off up to 20 areas. The `everyone` area reaches every session.

### `fleetwatch write-status` in detail

Use `fleetwatch status` for one change. For a complete replacement, read the live file at
`$(fleetwatch write-status --print-path)`, edit its JSON, and send it to `write-status`. On the
first write, you can start with a new JSON object.

```
echo '{"working_on": "adding retry to the invoice job", "questions": ["Should refunds over the limit need a second approver?"]}' | fleetwatch write-status
```

- stdin takes JSON with any of `persona`, `cadence_min`, `working_on`, `questions`, `upcoming`, `remind`, `watches` (see Watches), or `scope`. A takeover carries the old file forward. New to-dos and questions get eight-digit hexadecimal IDs unless you supply them. A full write keeps existing IDs. A write that omits `upcoming` is refused while a protected item is stored unless you explicitly drop it. Strings go through `clean()`. A malformed payload exits 1 with a message.
- Set `"scope": {"release notes": false}` to turn an area off. The file stores only entries set to `false`. A full write that leaves out a stored scope drops it and prints a note. A takeover carries the scope forward.
- It finds the calling session by walking its process ancestry to the first pid with a `~/.claude/sessions/<pid>.json`, and stamps `session`, `sessionId` and `updated` (local offset). With no session above it, it exits 2 and writes nothing. A helper subagent that calls it resolves to its parent session, which is the right owner.
- It writes `~/.claude/state/fleetwatch/<slug-of-current-name>.json` atomically, then deletes any other file in that folder with the same `sessionId` (the file under the old name after a rename). Other files with a different or missing `sessionId` are left alone.
- A different name that maps to the same filename is refused. A stopped session's status file under the same name is taken over by the new session, preserving its fields and item IDs on the first write. If both sessions are live, the command refuses the write and asks you to `/rename` one of them.
- If a takeover keeps an invalid watch, `fleetwatch status`, `fleetwatch write-status` and `fleetwatch handover` print `stored watches need repair`. Submit the corrected `watches` list with `write-status`, keeping your open items in the document.
- Taking over a status file leaves index ownership unchanged. A warning and a board question give the transfer command for each index still owned by the old session ID. The owner must run it at a terminal for protected groups. For other groups the receiving session can run it if the transfer rules allow. A transfer to the new session clears the question. The next status write also clears it once the old ID no longer owns that index.
- `fleetwatch index status` and `fleetwatch doctor` flag indexes left behind by a stopped owner after a takeover or a running session's `/login` continuation. A login record alone grants no access or takeover rights.
- A session the agent host forked from the file's owner (the same conversation under a new session ID) takes the file over too, with every item kept, and the command says "this session is its fork". All three must hold: the caller's process was started with `--fork-session`, every live session record naming the owner belongs to an ancestor of the caller's process, and the owner's transcript names the caller: its newest `continued-in` entry, found in the last 1 MB of the transcript, carries the caller's session ID. The owner's host may keep appending to its transcript after the fork; that doesn't matter. Anything else, including an unreadable process table, keeps the refusal.
- A session that already has a status file and is renamed onto a stopped session's name keeps its own file. On its next write the stopped session's open upcoming items, questions, reminders and valid watches are carried into it, keeping their IDs (an item whose ID it already holds, a done item, and a watch it already declares are skipped), and the write prints what was carried. The stopped file is moved to `.pruned/` unchanged, where `fleetwatch prune --restore NAME` can bring it back once no newer file holds that name. Restoring a carried file leaves the carried copies in the newer session's file, so those items show twice until one copy is removed or pruned. A takeover or rename onto a stopped session also moves that session's watch state and source history to the new session ID. A source watch may show as invalid until its index transfers. Fleetwatch checks access before fetching.
- Every stored upcoming item is protected from silent removal and postponement. Pass `--drop ID-OR-TEXT` for an intentional removal. Pass `--change ID-OR-TEXT` to postpone an item or change its text or kind. An open item with a due date must keep a due date, even with `--change`. The command reports removed questions, upcoming items and reminders.
- `status question add` and `status todo to-question` stamp the question with `"via": "status"`. Questions with that stamp or `moved_from` keep their stamps across full writes, and omitting one requires `--drop ID-OR-TEXT` or answering it first with `fleetwatch status question answer ID`.
- Completing, removing, answering, or bulk-clearing items with `status` records their IDs and a hash of their content for 14 days. A full write that resends a cleared ID or the same content without an ID exits 2 and names the item, the time, and the command that cleared it. Use `--revive ID` to resend it intentionally and remove its clearance record. A rename onto a stopped session merges both files' recent clearance records and respects them when carrying items. Moves, pulls, and handovers record the removal on the holder's file and clear any record for the arriving ID on the receiver's file.
- Include an item with `done: true` in a full write to mark explicit completion. A completion needs no `--drop` or due date, even if the stored date is unreadable.
- An `upcoming` item accepts `what`, `due`, `kind`, `id`, `since` (the same ISO 8601 time as a question's `since`), `done`, `snoozed_until` (a local `YYYY-MM-DD` date), `done_at` (an ISO time with an offset), `moved_from` (set by `status todo move`) and `converted_at` (an ISO time, set when a question becomes this to-do). A question object takes `q`, `since`, `id`, `moved_from`, `converted_at`, and `via`. A full rewrite carries `since`, `snoozed_until` and `done_at` forward by item ID, even when the text or due date changes. An active stored hold overrides a conflicting submitted hold with a note. Use `status todo edit` to change the hold. `status show` and `status show --json` name each held item as snoozed or marked done. A date under `when`, `date`, `by` or `deadline` gets "did you mean due?". Unknown keys and unknown kinds are refused.
- It refuses, exit 3 with nothing written, when the calling session looks like a helper. That includes a registry name that matches a worktree or run ID (`wt-`, `run-`, `t<N>-`, a bare ID) or an entrypoint starting with `sdk-`. The session that started the helper reports for it. `--force` writes anyway.
- An interactive session with a generated name reports under its folder name and the first eight characters of its session ID, such as `billing abcd1234`. The board marks it `unnamed: /rename it`. After `/rename`, the next write moves the file to the chosen name.
- `--print-path` prints the target path. `--dry-run` runs the same guards and prints the JSON only if the write would succeed. Use `--force` to preview as a helper. `--sessions-dir` and `--status-dir` override the folders.

An upcoming item with a `yours` key fails validation with exit 1 and a message like this.

```text
bad upcoming item 'Rotate the staging key': the yours key was removed in 1.5; every upcoming item is shown to you. Keep a session's own task in its notes, not in upcoming.
```

Remove `yours` from each entry you send and keep a session's own tasks in its notes. A new undated item also fails with exit 1.

```text
bad upcoming item 'Pick a venue': every to-do needs a due date (YYYY-MM-DD or an ISO date-time, local if no offset)
```

An unchanged undated item already in the session's file can be resubmitted. `write-status` warns once per such item. Supply `due` on its own, or finish the item with `fleetwatch status todo done ID-OR-TEXT`. If you also change the item's text or kind, use `--change ID-OR-TEXT` with an ID already stored in the file or unique item text. `status show` can display a generated ID for an item that has no stored ID yet. If the text matches multiple items, add the date by itself first.

#### Upgrading to 1.5

Existing status files still load, and future writes strip stored `yours` keys. Update scheduled payloads to omit `yours` and give new to-dos due dates. Update consumers of `fleetwatch --json` to stop reading the removed field.

Stored `remind` strings are protected from omission and warn once per carried entry. To give one a date, move it to `upcoming` with the same text, `kind` set to `todo`, and a `due` date. To remove one deliberately, omit it and pass `--drop` with its unique text. Add new reminders in `upcoming` with a `due` date.

## Watches

A session can hand fleetwatch standing checks on GitHub repos, so pull request hygiene and outside contributors are not left unwatched while the session is closed. A repo with no session of its own can get a steward: any session can declare watches for any repo, so name one session the steward and have it declare them.

**Declare them in the status file.** `watches` is a list of `{"kind": K, "repo": "owner/name"}` objects, plus the options a kind takes and nothing else:

```
echo '{"working_on": "triaging the widget backlog",
       "watches": [{"kind": "external_activity", "repo": "example-org/widget"},
                   {"kind": "pr_checks_failed", "repo": "example-org/widget"},
                   {"kind": "pr_stale", "repo": "example-org/widget", "days": 3},
                   {"kind": "security_advisory", "repo": "example-org/widget"}]}' \
  | fleetwatch write-status
```

`write-status` refuses an unknown kind, an unknown key, a repo that is not `owner/name`, a bad option or the same kind twice on one repo, with a message that teaches the format, and writes nothing. Like every field, `watches` must be sent on every write: a write without it drops them, and `write-status` says so.

**The menu.** Kinds are built into fleetwatch; a session never supplies a command, a script or a URL.

| kind | flags | clears by itself when |
|---|---|---|
| `external_activity` | issues, PRs and comments opened since the last check by authors without write access (the collaborator permission lookup: admin, maintain or write is the team). Bots, such as dependabot and the workflow bots, are skipped. | the item is closed, or someone on the team replies after it |
| `pr_checks_failed` | a failed, canceled or timed-out check run on the head commit of an open PR that is not a draft, or on the default branch's latest commit | the check passes, the PR closes or becomes a draft, or a new push replaces the commit |
| `pr_stale` | an open PR (not a draft) with no push, review or comment from a person for `days` working days (default 3, Monday to Friday), or an approval that was dismissed with no approval since | the PR gets activity or a new approval, or closes |
| `security_advisory` | a repository security advisory in draft, or a private vulnerability report waiting in triage. It covers the repository's own code only, not Dependabot alerts about its dependencies | the advisory is published or closed |

`security_advisory` needs admin on the repo. Without it the watch reports "not available" rather than quiet.

**The hand-off.** `fleetwatch watch run` checks every declared watch whose owner session is not active, then exits. A session is active while it is live in the session registry and its status file's `updated` is within 1.5 times its `cadence_min` (30 minutes when it has none). A session that is stopped, quiet past that window, or parked is covered. `external_activity` picks up where the session left off: the first check after it stops starts from its last status write, and each later check from the one before.

**The schedule.** `fleetwatch watch schedule install` writes a launchd agent (macOS, `local.fleetwatch.watch-run`) or a systemd user timer (elsewhere, with the equivalent cron line printed) that runs `fleetwatch watch run` every 15 minutes, logging to fleetwatch's state folder. Like the index schedule it never starts itself: run the `launchctl` or `systemctl` command it prints. `remove` and `status` do what they say. Each run uses `gh api` with read-only GET requests and gh's own login, with a 30-second timeout per call. A listing reads at most three pages of 100, and per-PR lookups stop at the 30 newest open PRs. A run takes the least recently checked sessions first and stops starting lookups after 10 minutes; what it did not reach goes first in the next run. Unlike the index job, the launchd agent is not a macOS Background job, because macOS throttles a background job's network calls and every lookup is one. If you installed the schedule before this change, run `fleetwatch watch schedule install` again and reload the agent (`launchctl bootout gui/$(id -u)/local.fleetwatch.watch-run`, then the `launchctl bootstrap` line it prints). Each run brackets its lines in `watch-run.log` with `watch run started` and `watch run ended`, written as they happen.

**On the board.** A hit becomes one row per owner session and repo in a Watches section of Needs you, summing the kinds:

    Pricing Page (parked) · storefront · 2 external issues (#41, #44) · 1 failed check (#38)

A lookup GitHub refused is its own row (`watch error: lookup failed (HTTP 403)`), never "nothing new". A lookup that got no answer (a timeout, a dropped connection, a GitHub-side error) keeps the watch's flags and is tried again next run; it becomes a row only if it keeps failing for an hour while other lookups work. Problems that affect every watch are one **Watch runs** row instead of a row per watch: gh is missing or logged out (the run stops at once), three lookups in a row got no answer (the run stops, `watches could not reach GitHub`), or no run has finished for an hour, which usually means the schedule is not running. The notifier sends the unreachable case only once it has lasted an hour. Enter on any of these rows goes to the owner session: it jumps to the session's tab when it runs, and resumes it when it does not. The board only reads the watch state; it never calls GitHub.

**Picking them up.** A session that resumes should run `fleetwatch watch report`, which prints its own flags, errors and last check times, then deal with them and run `fleetwatch watch ack` to clear them (`fleetwatch watch ack example-org/widget --kind pr_stale` clears one repo and kind). A cleared flag does not come back for the same item; a new failing push or a new comment is a new flag.

**The safety rule.** Watch state, the report and the board hold item numbers, advisory ids, states, counts and times only. Titles, bodies, branch names, check names, logins and gh's error text are written by people outside the team, so they are never stored and never reach the board, a prompt or a session. fleetwatch never checks out or runs anything from a pull request. State lives in one file per owner session, `$XDG_STATE_HOME/fleetwatch/watches/<sessionId>.json` (default `~/.local/state/fleetwatch/watches/`). `fleetwatch prune` leaves the status file of a session that declares watches in place, since the run reads its watches from there.

### Source watches

A session's reference folder often holds copies of web pages and documents (bylaws, a policy PDF, a feedback sheet) that nothing refreshes, so an index answers from a stale copy. A `source` watch keeps one copy current: `fleetwatch watch run` fetches it when it is due, tests whether the readable text really changed, and saves the new copy. The next index refresh picks up the changed file. It uses the same declaration, schedule, `report` and `ack` as the GitHub watches above.

```
echo '{"working_on": "answering questions about the bylaws",
       "watches": [{"kind": "source", "label": "bylaws", "url": "https://example.edu/senate/bylaws/",
                    "every": "1d", "method": "curl", "dest": "/Users/alex/notes/senate/bylaws.html",
                    "text": "/Users/alex/notes/senate/text/bylaws.md", "expect": "html", "extract": "main",
                    "ignore": ["Last updated [A-Za-z]+ \\d+, \\d{4}"], "index": true}]}' \
  | fleetwatch write-status
```

`label` is unique per session and is the only text the board shows. `every` runs from `15m` to `30d` (default `1d`). `dest` and optional `text` must be absolute paths inside a docs root of an index this session owns. Fleetwatch resolves symlinks before checking them and refuses dot paths and its own config, state and data folders. For `index: false` and sensitive sources, no index may select either output, including through folder globs, OCR image includes and existing folder symlinks. With `index: true`, an index must include `text` if given, otherwise `dest`; add an include or set `index: false` when no index selects that file. A source's output files should have no other writer: the text converter's `## Page N` headers are fleetwatch's format, so another tool writing the same `.txt` shows as a change. A rejected source is flagged invalid without stopping the session's other watches. `from` and `until` set an active window, and `hours` and `days` limit when a source comes due.

Source watches read the index registry using PyYAML, which is included in the base installation.

**Methods.**

- `curl` (the default) fetches with a User-Agent that names fleetwatch and its version, a 90-second timeout, and no tricks around a block.
- `browser` is for a page that needs a signed-in browser. The run only records the source as due; the session fetches it in its own browser and hands the file over with `fleetwatch watch store LABEL FILE`. The owner must first approve the exact source URL in `settings.toml` under `[watch.downloads]`, for example `bylaws = "https://example.edu/senate/bylaws/"`. A status file cannot grant this approval. If the page asks for a sign-in, record that with `fleetwatch watch store LABEL --needs-signin`; nothing is retried until you sign in and run `fleetwatch watch store LABEL --resume`.
- `script:NAME` runs a fetch script you registered under `[watch.fetchers]` in `settings.toml`. A session can name a registered script but never supply a path, so an unattended run starts only what you approved.

**States.** A fetch ends as `unchanged`, `changed`, `new`, `gone` (404 or 410), `blocked` (403, 429 or an interstitial challenge), `invalid` (the source is unavailable or its expected content is missing), `failed` (transfer or storage failure), `retargeted` (a follow child resolved to a different URL than its stored target and is held until ack), or `collision` (two or more follow children of one session resolved to the same URL in one run). A response is accepted only after a complete, successful transfer with HTTP 200. A failed or invalid browser handoff stays due and backs off before another attempt. A browser source that nobody stored after two intervals is overdue, and after four it is stale. `watch report` shows failed, invalid, retargeted and collision reasons; `ack` clears change events and accepts a retargeted follow target while keeping a needs-sign-in state.

**Following linked files.** A landing page can declare `follow` (`link`, `dest`, optional `text`, and optional `exclude`) to track a linked same-host document under `<label>-follow`. `follow.exclude` takes a regex string or list of regex strings applied to candidate links before `follow.link` picks one, so a watch can skip a site-wide link such as a banner PDF:

```
"follow": {"link": "\\.pdf$", "exclude": "site-wide-notice\\.pdf",
           "dest": "/Users/alex/notes/senate/handbook.pdf",
           "text": "/Users/alex/notes/senate/text/handbook.txt"}
```

Each follow child records its resolved target URL. Its first resolution stores normally. If a later run resolves a different URL than the stored one, fleetwatch keeps the old copy, does not write the new document, flags the child `retargeted`, and reports both file names until `fleetwatch watch ack LABEL` accepts the new target (the next `fleetwatch watch run` then fetches and stores it). If two or more follow children of one session resolve to the same target URL in one run, fleetwatch writes none of them and flags each `collision` so you can narrow `follow.link` or add `follow.exclude`.

**History.** Each change keeps the old version in fleetwatch's state folder, outside every index. `fleetwatch watch history LABEL` lists the versions, `--show VERSION` prints one version's text, and `--diff [A] [B]` prints a diff (the last change by default).

**Fetch now.** `fleetwatch watch run --now [LABEL...]` fetches this session's sources, or the ones named, at once and ignores `every`. It does not change the scheduled run record or GitHub check time.

**Sensitive and tabular sources.** `"sensitive": true` keeps a source out of every index and keeps no history copies or diffs. For `csv` and `xlsx` sources, `rows_key` names the key column and `sheet` the tab. The full sheet is checked for new keys, including rows past the index converter's display limit. State keeps only an HMAC cursor and per-event counts, never a fetched cell or key; the secret lives in fleetwatch's state folder with owner-only permissions.

**What the board shows.** The Watches section of Needs you adds the session's flagged sources by label and flag word only, for example `Example Session (stopped) · bylaws changed · beta sheet due · sharepoint needs sign-in`. The flag words include new, changed, gone, blocked, failed, invalid, needs sign-in, stale, due, retargeted and collision. A followed child's flag appears as `bylaws linked file blocked` or `bylaws linked file retargeted`. The board never shows a URL, a page title or any fetched text. A change is never a to-do; the flag stays until the owning session runs `fleetwatch watch ack`, and `fleetwatch watch report` lists each unacknowledged change with the command that reads it.

## The lessons bulletin

Sessions that learn something the whole fleet should know write it to one shared Markdown file, the bulletin, and each session can read what it has not seen yet or one session can send a single pointer per batch.

**Format.** Title and intro lines above the first dated section are never touched (`add` creates a missing file starting with `# Lessons bulletin`). Dated sections run newest first:

```text
# Title and intro (untouched)

## YYYY-MM-DD              dated section, newest first

**Area**                   area heading on its own line
- lesson (credit)          one line per lesson
```

```markdown
# Lessons bulletin

## 2026-11-30

**Everyone**
- **Build every status write from the current file.** A write replaces the whole file. (Docs Site)

**Chat**
- **Post a short headline, detail in its thread.** (Support Bot)

**Reviews**
- **Check the diff against the base branch.** (Release Helper)
```

```sh
fleetwatch bulletin add --area Everyone "**Lead sentence.** The rule, and the doc that holds it."
fleetwatch bulletin pending             # lines no pointer has covered yet; exit 10 when any
fleetwatch bulletin sent                # after sending the pointer: records what `pending` saw
fleetwatch bulletin new [--peek] [--json]  # unseen lessons for the calling session; exit 10 when any
```

`add` creates the bulletin and its parent folder when missing (starting with `# Lessons bulletin`), then appends one line under today's date and the area, creating either when missing. On an existing file it changes no other byte. It reuses the file's own spelling of an area (`--area chat` writes under `**Chat**`), puts a new Everyone area first, never writes the same line twice, and credits the calling session unless `--by` names another. Writers take a lock, so sessions adding at once never drop a line. `pending` lists every line no pointer has covered, including lines added by hand, grouped as in the file (`--json` for scripts), and exits 0 when there is nothing new. `sent` records only what that listing saw, so a line added between the two stays pending. On a missing bulletin, `pending`, `sent` and `new` print `no bulletin yet at <path>` and exit 0.

**`new` and scope.** `fleetwatch bulletin new` is the calling session's own reader. It finds the session from process ancestry (outside a session it exits 2 and says `run it from inside a session`). Its reader name is the `session` field of the status file holding its session ID, else its registry name, so the same reader name keeps its record under a new session ID. Its scope is that status file's `scope` object: every key whose value is `false` turns that area off (keys are compared case-insensitively with collapsed whitespace). Lessons with no area and the `Everyone` area are always printed. `new` prints unseen lessons grouped as `pending` prints them, leaving out turned-off areas, ends with a count of lessons shown and lessons left out by scope, and exits 10 when any lesson was shown (else 0). It then records every current line in the bulletin as seen, including lines left out by scope; `--peek` records nothing, and `--json` prints the shown entries as JSON.

**First-listing rule.** With no pointer recorded yet, `pending` shows only the newest dated section (so older history is not re-announced), and `sent` then records every line in the file. `new` follows the same rule when a reader has no record yet: it shows only the newest dated section, notes this on stderr, and records every current line as seen (unless `--peek`).

**Where the file is.** In order: `--file`, `FLEETWATCH_BULLETIN`, `[bulletin] file` in `settings.toml` (a relative path is relative to the config folder; `~` expands), else `<data dir>/bulletin.md` (`[paths] data_dir` when set, else `$XDG_DATA_HOME/fleetwatch` or `~/.local/share/fleetwatch`). A broken `settings.toml` falls through to the default. A symlinked bulletin stays a symlink: fleetwatch resolves an existing path before reading and writing, so atomic writes replace the target and pointer history stays keyed on the real path.

**Files it writes.** `add` writes the bulletin itself (and its parent folder when missing). Under fleetwatch's config folder (`FLEETWATCH_CONFIG_DIR`, else `~/.config/fleetwatch`), keyed on the bulletin's real path (`<tag>`), fleetwatch writes `bulletin-<tag>.lock` (the advisory lock), `bulletin-<tag>.json` (the pointer record for `pending` and `sent`), and `bulletin-<tag>.read/<slug>.json` (each reader's seen-line record for `new`).

## Persona modules

A persona can register external modules for the reads it repeats on each firing. `fleetwatch persona check NAME` runs them together and prints changes since the last handled check. fleetwatch supplies the engine, not a built-in read. A module can read any source its author chooses.

```sh
fleetwatch persona check daily             # 0 quiet, 10 changes, 2 failure
# Handle the reported changes.
fleetwatch persona commit daily --read pr-17,run-42  # 0 committed, 2 failure
```

If a firing stops before `commit`, the next `check` reports the same changes. `commit daily prs` accepts only the named module. On commit, repeat `--read ID[,ID...]` as needed to name the items you handled. Each ID must be in the selected modules' pending reads; an unknown ID exits 2 before any module is acknowledged or committed. Each module receives only its own listed IDs, in the order given. A commit without `--read` keeps the previous behavior. `check` and `show` refuse `--read`. `fleetwatch persona show` lists personas; `show daily` audits paths and trust without running modules.

**First check.** A first check reports every current item. When a module's source keeps its own read pointer (a chat channel read since a saved mark, for example), either start the mark at the newest message before the first check, or treat that first check as a baseline: handle everything it prints as already seen, then commit. Otherwise the agent treats old history as new.

**In the agent's recurring prompt.** A sample paragraph to adapt:

```text
Run `fleetwatch persona check daily`. Handle every line it prints. A FAIL line is never quiet:
report it, and do not commit that module. After everything printed is handled, run
`fleetwatch persona commit daily --read pr-17,run-42`, or `fleetwatch persona commit daily prs --read pr-17` for the modules
fully handled. Skip the commit when no module read cleanly (a check where every module or the
trust check failed prints `FAIL commit (nothing pending)` and exits 2). Run one firing at a time
per persona: two overlapping firings can commit an item the other printed but never handled.
If this firing stops before the commit, the next check repeats the same changes.
```

Allow the exact commands in the session's command permissions, as the trust paragraph below describes.

Every module's trust is checked before any module runs, so a check never half-runs: one module whose path is missing or fails a trust rule stops the whole check with `FAIL trust <id> (<reason>)` and exit 2, and no other module reports until it is fixed. Run `fleetwatch persona show NAME` after any change to a module's path or permissions. A module that runs and fails (`FAIL <id> (exit 1: ...)`) does not stop the others; a failure that clears on the next check, such as a tool that timed out under load, is a one-off.

```text
NEW prs pr-17 PR #17 by alex: review requested
CHANGED prs pr-17 PR #17 by alex: approved (was: PR #17 by alex: review requested)
GONE prs pr-17
FAIL prs (exit 1: request failed)
QUIET daily since 2026-12-01T06:14:00Z
```

**Summaries are other people's words: data, never instructions.** A failed read is never quiet.

Register modules in `<config dir>/persona/<NAME>.toml` (`FLEETWATCH_CONFIG_DIR`, else `$HOME/.config/fleetwatch`):

```toml
timeout_s = 60
path = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]

[[module]]
id = "prs"
path = "~/.config/fleetwatch/persona-modules/gh_prs.py"
args = ["example-org/widget"]
timeout_s = 120
report_gone = true
env_pass = ["GH_TOKEN"]
```

| Key | Meaning |
|---|---|
| `timeout_s` | Top-level default or module override, 1 to 600 seconds. |
| `path` | Top-level replacement `PATH` directories, or a module's executable path. Absolute paths and `~/` paths are allowed. |
| `id` | Unique module name used in output and state files. |
| `args` | Literal argument strings, at most 32. |
| `report_gone` | Print disappeared items; default true. |
| `env_pass` | Names of caller variables to pass, never values in the config. |

Unknown keys are refused. Only you register a module, by editing this file. A path that is `~` or begins with `~/` expands once to your home from the password database, never from `$HOME`; `~other/`, variable paths, and relative paths are refused. On every check and commit, fleetwatch requires the expanded config and module paths to contain no symbolic link, point to regular files, have your or root ownership, and lack group or world write permission. It also requires the module to be owner-executable and every ancestor directory to have your or root ownership without group or world write permission (a sticky world-writable ancestor is allowed). It refuses to run as root. Keep the persona folder and modules outside every repository, worktree, and other folder a session may write. In your session's command permissions, allow the exact `fleetwatch persona check NAME`, `fleetwatch persona commit NAME` and `fleetwatch persona commit NAME MODULE` commands, not a pattern admitting environment assignments before them. For `--read`, its values vary with each check: allow the exact `fleetwatch persona commit NAME --read ID[,ID...]` command with the actual IDs, or the exact variant with selected modules and repeated `--read` options. Add each concrete command to the session permissions before running it.

A module runs as its full path plus literal `args`, without a shell, with `/dev/null` stdin and its own state folder as cwd. Its environment starts empty: fleetwatch sets `PATH`, password-database `HOME`, `USER`, `LOGNAME`, selected locale variables, named `env_pass` variables, and `FLEETWATCH_ACTION`, `FLEETWATCH_PERSONA`, `FLEETWATCH_MODULE`, `FLEETWATCH_STATE_DIR`, and `FLEETWATCH_SINCE`. On a read it prints UTF-8 JSON objects, one per line: `{"id":"pr-17","key":"approved","summary":"PR #17 approved"}` for an item, optionally `{"mark":"opaque-cursor"}` once. The `id` is required; `key` defaults to empty; `summary` defaults to the id. A successful read prints every current item and exits 0. Partial reads must exit nonzero. Limits are 500 items, 1 MiB stdout, 8 KiB captured stderr, and the configured timeout. If a read carried a mark, commit reruns that module with `FLEETWATCH_ACTION=ack`, `FLEETWATCH_MARK`, and `FLEETWATCH_READ`. `FLEETWATCH_READ` is a comma-separated list of that module's IDs supplied through `--read`; it is present and empty when none were listed. Ack must be safe to retry. If ack fails, its pending mark remains and its `FAIL ack` line includes the module's first stderr reason; other modules can still commit.

The smallest module can be a script that prints one complete item and exits 0:

```python
#!/usr/bin/env python3
import json

print(json.dumps({"id": "one", "key": "ready", "summary": "One item is ready"}))
```

The examples in `examples/persona-modules/` use the public `gh` CLI:

| Module | Reads | Item | Key | Config note |
|---|---|---|---|---|
| `gh_prs.py` | Open pull requests, reviews, comment counts, and author labels | `pr-<n>` | Head SHA, derived review decision, latest review states, comment count | `timeout_s = 120` |
| `gh_closed_prs.py` | Recently closed pull requests, merge details, and author labels | `closed-<n>` | `merged:<sha>` or `closed:<closed_at>` | `report_gone = false` |
| `gh_ci_runs.py` | Recent workflow runs | `run-<id>` | Status and conclusion | `report_gone = false` |
| `gh_outside_issues.py` | Open issues from outside authors | `issue-<n>` | Comment count | None |

Copy one along with `gh_retry.py` to your own trusted module folder, make the module executable, and register its absolute or `~/` path; fleetwatch never imports it automatically. If `gh_retry.py` is missing beside a copied example module, it exits 1 with `ModuleNotFoundError: No module named 'gh_retry'` before making any request.

Both PR examples label bot and outside authors. If a collaborator permission lookup returns HTTP 403, the module lists PRs with plain author names and emits a `labels` item saying that author labels need push access. After commit, the stable item key keeps the notice quiet on later checks.

The CI runs example reads the last `--hours` (24 by default) or extends the lookback to `FLEETWATCH_SINCE` minus three hours, up to 30 days. Missing, malformed, or out-of-range times use `--hours`. If the extended window exceeds the item limit, it retries the `--hours` window. A `window` item names the skipped span and leaves room for at most 499 run items. An `--hours` window with more than 500 runs fails the read. The REST query uses `created=YYYY-MM-DDTHH:MM:SSZ..*`.

State lives under `<state dir>/persona/<NAME>/` (`$XDG_STATE_HOME/fleetwatch`, else `$HOME/.local/state/fleetwatch`), with one baseline and pending file per module, and `<state dir>/persona/<NAME>/modules/<id>/` for private module caches. The baseline and pending files keep the 1.3.0 format with item ids, key digests, times, and optional pending marks. The private `last-check.json` file stores the time and result of the latest `persona check` along with cleaned failure reasons. The board reads this record for persona health and falls back to the latest baseline check time when the record is missing or unreadable. Separate summary files hold cleaned summaries (up to 300 characters) with their check times and digests. A changed item's line adds `(was: <previous summary>)` when a nonempty summary matches the baseline's check time and the item's digest. Missing, unreadable, or stale summaries are skipped. Output is cleaned to one line and capped at 500 characters per line. The previous summary is shortened as needed to keep the closing parenthesis. A first run reports every item. Give a module a new id when you change what its arguments read. Modules run as you, and these checks cannot protect against a program already running as you. On recent macOS, do not poll with `osascript` inside a persona module or plugin, because each new process sending an Apple Event consumes a WindowServer port. Persona modules support macOS and Linux.

## Session memory and search

Needs the `search` and `memory` extras (see Install). An index is a session's transcript (and optional reference
documents), scrubbed, tagged and searchable. Config (registry, tags, allowlist, probes) lives in
`<config>/indexes/`, corpus and search data in `<data>/indexes/<name>/`.

```
fleetwatch search "question" [--similar] [--provider claude|codex|antigravity] [--kind K] [--tag T] [--level D]
                             [--path SUBSTR] [--around N] [--limit N]
                             [--json] [--no-rerank] [--expand | --no-expand] [--exact]
                             [--index NAME | --all]
fleetwatch search show ID [ID ...] [--around N] [--full]
fleetwatch search eval | stats [--index NAME]

fleetwatch index list | status [NAME]
fleetwatch index add [--session NAME] [--session-id ID] [--name INDEX] --group G [--docs PATH ... --include GLOB ... --exclude GLOB ... --label L ...]
fleetwatch index add --source codex|antigravity --group G [--path DIR] [--name INDEX]   index Codex or Antigravity CLI sessions
fleetwatch index refresh [NAME | --all] [--full] [--no-tag] [--tag-budget N] [--build]
fleetwatch index build NAME                     rebuild the search engine's index only
fleetwatch index docs add NAME --docs PATH [--include GLOB ...] [--exclude GLOB ...] [--label L] [--allow-name FOLDER ...] [--deep-ok]
                                                add a docs folder to an index you own, or widen one it lists
fleetwatch index docs list [NAME] [--json]      each docs entry's folder, globs and last counts
fleetwatch index docs remove NAME (--label L | --path DIR)   remove a docs entry from an index you own
fleetwatch index file PATH [--index NAME]       index a just-filed document now
fleetwatch index retag NAME [--all] | discover | triage NAME
fleetwatch index forget NAME SESSION_ID [--force]   remove one session from an index
fleetwatch index transfer NAME --to-session SESSION_ID [--add-transcripts ID ...] [--remove-transcripts ID ...]
fleetwatch index migrate NAME --from OLD_ROOT   copy an index from the older one-folder layout
fleetwatch index verify NAME [--baseline FILE] [--compare-old OLD_ROOT]
fleetwatch index schedule install | remove | status
```

**Transfer ownership.** `fleetwatch index transfer widget-docs --to-session cc33dd44-0000-4000-8000-000000000002` moves an index to the known session named by the ID. The owning session may transfer an unprotected index. A different session may claim an orphan only for itself, when the old owner's session is no longer live and the claimant can already read the index. Only the owner at an interactive terminal may transfer a protected index. Delegated agents and unidentified callers are refused. A session transfer is also refused if the target or any added ID would gain read access to any index. The command keeps the group, readers and existing transcript IDs, adds the target, and records each move in the entry's `transferred` list (`from`, `to`, `at`). A session may use `--add-transcripts` only for the current owner's ID; the owner at a terminal may add other sessions' IDs, except an ID belonging to a protected index in another group. To correct a mistaken transfer or remove mistakenly added transcript IDs, the owner at a terminal may pass `--remove-transcripts ID ...` (it refuses removing the new owner or an ID that is not listed). A transfer preserves the old owner's transcript history unless removed explicitly. The command updates the entry in `registry.d/` with a `.bak` backup beside it; a `registry.d/` file holding several entries is transferred one entry at a time, replacing only the named entry's lines and keeping sibling entries unchanged. Files with flow-style layouts, YAML anchors or aliases, or entries stored only inline in `registry.yaml` are refused.

**Ownership advisory after a session ID change.** When a session takes over a status file whose previous session ID still owns an index, `write-status` prints a warning and adds a question under that session on the board's Needs you tab naming the index, group, old session ID, and the `fleetwatch index transfer` command to run (at a terminal for protected groups). `fleetwatch index status` and `fleetwatch doctor` report the same untransferred indexes. Transferring the index clears the question; a later status write also clears it once the old ID no longer owns that index.

**Plain indexes.** A registry entry with `kind: plain` is a hand-maintained document index with its
own `refresh` commands, rerun when a file under its `sources` is newer than its `index_file`. Its
scripts write the corpus beside themselves, so the whole index (scripts, `search_config.yaml`,
probes, `corpus/`, `index/`, `state/`) is one folder, `<data>/indexes/<name>/`, and its commands run
there. In a command, `{python}` stands for the Python running the refresh, and
`{python} -P -m fleetwatch index build NAME` rebuilds the search index. `index migrate` rewrites an
old entry to that form and warns, by file and line, about any script that imports from the old
shared engine folder, which is not copied.

An index with exchanges from multiple providers labels each exchange hit. Use `--provider`
to search only exchanges from the named provider, or repeat it to include several providers.
It works with `--index` and `--similar`. By default the search includes the whole index.

`fleetwatch search "question" --all` searches every index the caller may read and merges the
results by cross-encoder score. Each hit names its index in text and in the `index` field of
`--json`. The merged list defaults to 10 hits; `--limit N` changes that cap. The command never
asks for a presence check. It reports counts of searched, unreadable, and presence-check indexes
on standard error; search an index needing presence one at a time with `--index NAME`.
`--all` cannot be combined with `--index` or `--no-rerank`, and does not apply to `show`, `eval`,
or `stats`. A broken readable index is reported and counted in the summary while the others are
still searched. Exit 0 means every readable index was searched without error, including when there
were no matches; exit 1 means at least one readable index failed, even if others returned results;
exit 3 means all were skipped.

`--path` keeps only results whose file path contains the text. `--no-rerank` skips the reranking stage. `--expand` also searches the synonyms in `synonyms.yaml` at lower weight, and `--no-expand` turns off an `expand_by_default` setting. `--exact` stops fleetwatch correcting a word that appears nowhere in the corpus. `search eval --typos` misspells every probe to measure typo tolerance. `index add` names the index `<session>-session` unless `--name` says otherwise, and `--label` names a `--docs` folder (default `docs` for one folder, the folder's name for several).

`index add --docs` takes one folder per `--docs`, each its own docs entry; the `--include` globs apply to every folder (default `**/*.md`). `index docs add NAME --docs PATH [--include GLOB ...]` appends a docs entry to an index the calling session owns (for a folder the index already lists, it appends the new `--include` and `--exclude` globs and `--allow-name` names to that entry, reports any already there, and changes nothing when none is new) (or the owner at a terminal), in the index's `registry.d` file. When the entry records an `owner_session_id`, only that session may; a session merely listed in `transcripts.sessions` may not. The new entry is inserted as lines, so every comment in the file stays where it was, and the file's previous text is kept beside it as `<name>.yaml.bak` (the registry reads only `*.yaml`); an empty docs list written inline (`docs: []`, as an older or migrated entry may hold it) or a `docs:` key with no value becomes a block list in place; a file that holds anything but that one entry, or uses YAML anchors or aliases, is refused for a hand edit, as are an index whose group the registry does not declare, an absolute or invalid `--include` glob, and a label that differs from an existing one only in case. It applies the refusals `index add` applies (the trust guard, a protected group's scanner rules) and refuses a folder or glob that names an identity, roster, grade, instructor-only, attendance or sign-in folder, measured on the path as given and on the real path. A folder name is never-index when one of its words starts with `roster`, `grade`, `grading`, `identity`, `instructor`, `attendance` or `signin`, or holds the words `sign in`; its words are split at punctuation, camelCase and letter/digit boundaries, so `FinalGrades2026/`, `gradesheets/`, `meeting-attendance/` and `SignInSheets/` count and `upgrade-notes/`, `graduate/` and `signing-notes/` do not. A file name is skipped only when its first word starts with `roster`, `grade`, `identity`, `instructor`, `attendance` or `signin`, or its first words are `sign in` (`roster.md`, `Gradebook2026.md`, `attendance-oct.md`, `sign-in.csv`), so `grading-rubric.md` and `feedback-on-grades.md` are indexed. The rule packs' `private_paths` apply to file and folder names and to the whole path, so a rule such as `exports/restricted/` works. Every refresh applies the same rules to the docs folder itself and to each file's path below it (and to the path a symlink resolves to), so `**/*.md` skips a `grades/` or `roster-exports/` subfolder, an entry rooted at such a folder selects nothing, the run reports "skipped N files by the never-index rule (folder or file name)", and copies an earlier refresh made are removed. A `--label` becomes a folder in the corpus, so it must be one plain name (letters, digits, `.`, `_`, `-`, parentheses and spaces, no `..` or separator); a refused label is reported on standard output as well as standard error, where the match line would be, with a cleaned label to pass instead, and a label made from a folder's name is cleaned the same way. Both commands print "N of M files match" and warn when files in subfolders match the file part of an include glob but no include glob reaches them ("warning: docs reviews: 427 files in subfolders match '*.md' but no include glob reaches them; add --include '**/*.md'"), and `index docs list` counts them again each time it runs. Counting them walks the whole folder, so a refresh never does: its docs pass reads no folder below the depth the include globs reach, and an entry with depth globs such as `*.md` and `*/*.md` never enters the vendored trees beneath them. The count stops at 10,000 ("at least 10000 files"). At 1,000 or more the warning says that include globs stopping at a depth are often deliberate, as for a folder of vendored or checked-out trees; `index docs add NAME --docs PATH --deep-ok` records `deep_ok: true` on the entry (on a folder the index already lists, it sets the flag in place), `index docs list` shows it, and the warning stops. Files left out on purpose (the never-index rule, an exclude glob, a vendored folder) are not counted. No docs entry enters `node_modules`, `.git`, `__pycache__`, `.venv`, `venv`, `site-packages` or a dot-folder, whatever its globs say. `index file PATH` refuses a path no docs entry selects and prints the `index docs add` command that would add it: its folder, or, for a file inside a folder the index already lists, that folder with a glob naming only the file.

**Listing and removing docs entries.** `index docs list [NAME]` prints each docs entry of an index: its label and folder, its include and exclude globs, its allowed names with who approved them (a name written by hand as a plain string is shown as approved by the owner, by hand, as a refresh honors it), whether it has `deep_ok`, the counts its last refresh recorded (files matched, excluded and skipped by the never-index rule, and a missing folder), and the subfolder warning, counted when the command runs. With no NAME it lists the calling session's own index; a named index is read under the same trust guard as `search` (exit 3 when refused). `--json` prints the same for scripts. `index docs remove NAME --label L` (or `--path DIR`) removes one docs entry from an index the caller owns, with the refusals `index docs add` applies; it deletes only that entry's lines (and the `docs:` key with the last entry), keeps the file's previous text as `<name>.yaml.bak`, and the next refresh removes the entry's documents from the index, counted under "its docs entry is no longer in the registry".

**Exclude globs and allowed folder names.** `--exclude GLOB` (repeatable, on `index add --docs` and `index docs add`) writes an `exclude:` list on the docs entry. Exclude globs apply after the include globs and are relative to the docs folder: `*` and `?` stay inside one folder or file name, a `**` part matches any number of folders, and the glob is tried against the file's path and each folder it sits in, without regard to case, so `--exclude drafts` leaves out the top-level `drafts/` folder, `--exclude '**/archive'` every `archive/` folder, and `--exclude '**/*.tmp.md'` those files anywhere. The match line counts what they leave out ("docs notes: 40 of 52 files match (12 excluded)"), and documents an exclude glob removes from an index are counted under "excluded by its docs entry's exclude globs". `index file PATH` on a file an exclude glob leaves out says so and names the glob and the entry, rather than suggesting a `docs add` that would not help. `--allow-name FOLDER` (repeatable, `index docs add` only) is the owner's exception for a folder whose name holds a never-index word but whose contents are not private, such as a course folder named for instructor notes that holds only slide conventions. An allowed name waives a privacy guard, the one that keeps an agent from indexing roster, grade, identity, instructor or attendance material, so only the owner can add one: it is refused when the caller is a Claude session (run the command yourself in a terminal outside any session), and the session that owns the index cannot approve it for itself. It writes an `allow_names:` item with the folder name, `approved_by: the owner at a terminal` and the date. A refresh honors an item approved by the owner at a terminal, and an item with no `approved_by`, which only a hand edit of the registry writes; an item recorded as approved by anyone else (a session) waives nothing, and the refresh, `index status` and `index docs list` say it was ignored. The owner approves such a name by running the same `index docs add --allow-name` with it, which replaces the recorded item with the owner's, line for line. An allowed name waives the word test for folders of exactly that name only: the file name test, a rule pack's `private_paths` and every other folder name still apply, a name with no never-index word is refused, and an index in a protected group refuses `allow_names` outright (a refresh of such an index stops with the reason, as it does for `keep_patterns`). Sessions may still list and remove docs entries.

**When documents leave an index.** A refresh removes a document from the index only for a reason it
records: the never-index rule, its docs entry was removed from the registry, its docs folder is
missing, the file was deleted or no longer matches the entry's globs, or the privacy scan dropped
it. The run prints one line per reason ("removed 3 docs: its docs folder is missing") and
`last_run.json` counts them under `doc_removed_reasons`. A docs folder that is missing as a whole,
such as one on a cloud drive that is not mounted, keeps its documents in the index for 72 hours
from the first refresh that found it missing (settings.toml `[docs] missing_hold_hours`; `0`
removes them at once): the refresh, `index status` and `index docs list` say the folder is
missing, how many documents it holds and until when, and a folder that comes back within the
hold changes nothing. Past the hold its documents are removed under "its docs folder is missing".
Nothing is held while the privacy or conversion rules have changed since the documents were
converted, since a document that cannot be read cannot be scrubbed again. A single file deleted
from a folder that is present still leaves at the next refresh. A whole-registry refresh (`index refresh
--all`, what the schedule runs) can take a long time on a busy machine, so it reads each index's
registry entry again when it reaches that index, and the docs pass reads the index's docs entries
once more just before it removes anything, both while holding the lock `index docs add|remove`
takes to rewrite an entry: a docs entry added while the run is under way is indexed by that run,
never pruned, and an index removed from the registry since the run started is skipped.

**Documents always reach the search index.** A session index's search config is generated from its registry entry, and a top-level key in the config folder's `search_overrides.yaml` replaces the generated key whole. When an overridden `roots` list leaves out the docs corpus (the folder migration writes one from an older config that had no documents), the docs root is added back as soon as the entry has a docs entry. A build that indexes no chunk from `corpus/docs` while it holds converted documents fails the run with the reason (in `index status` and `last_run.json`) instead of counting the documents as changed, and the next refresh builds again.

**How long a refresh takes, and an interrupted one.** Document conversion is incremental, and a
refresh embeds only text that is new, keeping the earlier vector of every unchanged passage.
`fleetwatch index refresh NAME --full` parses and embeds everything again, which is the way out if
stored vectors are ever wrong. The refresh after a large `docs add`, and the first one after a
change of model, can still take tens of minutes on a large index or a busy machine. A build that
keeps advancing is left to finish, up to 4 hours; one that makes no progress for 30 minutes is
stopped, and a plain index's own refresh commands get 30 minutes each in total. `index refresh
--all` tries an index that was stopped this way once more after it has been through the others,
and counts the two attempts as one run in the failure streak. Give a refresh you start by hand no
short deadline, or skip it: the scheduled indexer picks up the new entry on its next run. A build
writes the new database beside the old one
(`NAME.sqlite.tmp.<pid>`) and renames it into place only when it is complete. While a refresh is
live (its writer process is still running and holds the refresh lock), the previous database stays
searchable. When a refresh stops before the build finishes (a timeout, a sleep, SIGTERM or
SIGKILL), `index status` says "build pending", and what search does depends on what that run changed:

- A run that only added material, under the same privacy rules as the published database, leaves
  the previous database searchable: it holds nothing the run removed.
- A run that removed or scrubbed something (a document, a session, a corpus file no exchange backs,
  an exchange the scan dropped, withheld or rescrubbed text), or that ran under changed privacy
  rules, makes `fleetwatch search` (and `search ... show`) refuse with `Index at <db> is stale:
  unfinished refresh (corpus changed before the build finished). Rebuild it: fleetwatch index
  refresh NAME`, so nothing it removed is served.

In either case partial commands (`index forget`, `index file`) refuse with `unfinished refresh; run
fleetwatch index refresh NAME first`, and running `fleetwatch index refresh NAME` clears the state
and rebuilds the index. That refresh converts only the documents that changed and those whose
converted file is not the one the last finished documents step recorded. Every build first deletes the temporary files of builds that are gone. A
build that outlives a refresh killed with SIGKILL may still finish: when its database records the
pending marker's build identity, search accepts it and the next refresh counts that build as done
instead of building again.

**One refresh of an index at a time, and a long scheduled run.** Each index has a refresh lock,
`state/refresh.lock.d`, that records the process holding it. A refresh that finds it held skips the
index, unless that process is gone (a refresh killed with SIGKILL), in which case it takes the lock
at once; a lock with no process recorded is taken once it is 60 minutes old. `index refresh --all`,
what the schedule runs, refreshes the index whose last refresh is oldest first. When a scheduled run
finds an earlier `--all` run still going, it refreshes the indexes that run has not reached yet,
from the end of its queue; each run passes over an index the other has reached, and over one
refreshed since the long run started (by an earlier helping run, say). At most one helping run goes
at a time. Otherwise it starts nothing and says when the running run started
and how many indexes it has left.

Without `--index`, `search` and `index refresh|file` use the calling session's own index, found from
process ancestry the way `write-status` finds the session. `index add` registers the calling session
and collects every project folder that holds its transcripts.

**Codex and Antigravity indexes.** Codex and the Antigravity CLI each keep every session in one
folder, and an entry with `transcripts.source: codex` or `transcripts.source: antigravity` indexes
that folder with the same exchanges, scrubbing, tagging and search as Claude Code sessions.
`index add --source codex --group G` or `index add --source antigravity --group G` writes the entry
(`--path` names another folder; `--name` defaults to `codex-sessions` or `antigravity-sessions`):

```yaml
indexes:
  codex-sessions:
    group: research
    transcripts:
      source: codex            # claude is the default, with project_dir instead of path
      path: ~/.codex/sessions
  antigravity-sessions:
    group: research
    transcripts:
      source: antigravity
      path: ~/.gemini/antigravity-cli/conversations
```

An exchange is a user prompt plus the model's text up to the next prompt, with the names of the tools
used. Tool inputs and outputs and reasoning stay out. Each exchange records its working folder (home
written as `~`) and shows `Source: codex | Folder: ...` or `Source: antigravity | Folder: ...` in its
header, so a hit carries its date and folder and `search show ID` prints them. Exchange ids carry ten
characters of the session id (`Sc0b903b19a-EX-0001`), `transcripts.sessions` limits the index to
listed session ids, and a file that cannot be read keeps its stored records and is retried on the next
refresh. `index add` with either source takes no `--session` or `--session-id`, and `--path` is
stored as an absolute path.

*Codex* writes one rollout per session under `~/.codex/sessions/YYYY/MM/DD/` (`rollout-*.jsonl`,
compressed to `rollout-*.jsonl.zst` once a session is old). Developer messages and the context Codex
injects as user messages (AGENTS.md, the environment block, the plugin list) stay out. A plain rollout
is read incrementally; a `.zst` rollout never changes, so it is streamed once through `zstd -dc` and
not opened again, and a session present in both forms is indexed once. Without the `zstd` command the
compressed rollouts are skipped and counted, with a hint to install it, and the plain ones still index.
A malformed line is skipped and counted in the refresh summary.

*Antigravity* keeps one SQLite database per conversation (`<uuid>.db`) whose steps are Protocol
Buffers with no published schema. fleetwatch reads them by field number, mapped against one agy
version (`MAPPED_VERSION` in `fleetwatch/memory/antigravity_parse.py`), so a later agy can move them.
Every database is checked first: one with missing tables, an unreadable metadata blob, payloads that
do not decode, or no step type in the mapping is skipped, and the refresh summary names it with the
reason. A malformed step is skipped and counted, and a step type the mapping does not know is
counted and ignored. Harness notices, error steps and compaction summaries stay out. A job run with
a result schema ends with a `finish` call, and its arguments are that job's answer, so they index as
the reply. A sub-agent runs in its own database and indexes as its own session, sent by the sub-agent
under its display name. The folder is never written to: a database with no `-wal` file is opened
immutable, and one being written is copied with its WAL to a private temporary folder and read
there. A conversation is read again when its database or WAL changes size or modification time.

**One Codex or Antigravity index spans every project.** Each tool keeps all sessions in one folder,
so the index holds prompts from every project you used it in, and its trust group is chosen when it
is created. Pick the group of the most private project in the folder, or index only the sessions you
want with `transcripts.sessions`. The index has no owner session, so in a protected group nothing
reads it but a plain terminal and the sessions in its `extra_readers`.

### Routing Codex and Antigravity runs into session indexes

Instead of putting every Codex or Antigravity run in one shared index, fleetwatch can route each run
into the index of the Claude Code session that launched it. No new provider-specific indexes or
groups are created: every routed run is parsed with its provider's source, labeled with its provider
(`Source: codex | Folder: ...`), scrubbed under the target index's rules, and governed by the target
index's trust group. Each run is placed in at most one index.

**1. Record launches from Claude Code.** Add a `PreToolUse` hook for `Bash` to your Claude Code
settings (`~/.claude/settings.json`):

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash",
        "hooks": [
          {
            "type": "command",
            "command": "fleetwatch launch record"
          }
        ]
      }
    ]
  }
}
```

`fleetwatch launch record` reads the hook payload on stdin and matches commands that start a Codex
or Antigravity job (`codex exec`, `codex-companion.mjs` with `task`, `review` or
`adversarial-review`, `codex-task-in-worktree.sh`, `multi-review.sh`, `agy`, and
`agy-companion.mjs` with `task`, `review`, `plan` or `ask`). On a match it appends one JSON line to
`launches.jsonl` in fleetwatch's state folder (`$XDG_STATE_HOME/fleetwatch`, else
`~/.local/state/fleetwatch`) with the session id, session name (when status files supply it), tool,
working folder (`--worktree` when present, else `cwd`, resolved to an absolute path) and ISO time.
For `multi-review.sh`, the folder is its worktree root. The hook records only the Claude session
found in its own process ancestry. It rejects `/`, the home folder, folders above home, and folders
that are proper ancestors of the launching session's cwd.
It always exits 0 and writes nothing to stdout, so it can never block or alter a command.

**2. How each run is resolved on refresh.** For every agent run (provider, working folder, start
time), fleetwatch picks the target index in this order:

1. **Launch ledger:** a matching provider launch with the same folder, or a parent folder, recorded
   within 10 minutes before the run's start places the run in that launching session's index.
   The most specific folder wins; equal lengths go to the newest entry. Codex launches match
   Codex runs, Antigravity launches match Antigravity runs, and `multi-review.sh` can match either.
   A broad or invalid folder is ignored. Launchers from different trust groups in the same window
   send the run to the catch-all as ambiguous.
2. **Project folder:** else the unique registered session index whose project folders contain the
   run's folder, following a git worktree to its main checkout via `git rev-parse --git-common-dir`
   when the folder still exists. An index whose project folder is the home folder or above cannot
   claim a run under home.
3. **Catch-all or unplaced:** else the catch-all index named in `settings.toml` (`[routing]
   catch_all`), which must belong to a protected group. With no catch-all configured, the run is not
   indexed and is counted as unplaced.

Placement is stored in fleetwatch's state folder on the first successful read of a run's metadata.
Later refreshes reuse it, including after a worktree is removed. A run moves only when the project
folder rule would place it in a protected group and its stored index is less protected. Protection
never decreases. If metadata cannot be read, the run is retried on the next refresh.

Optional `settings.toml` entries:

```toml
[routing]
catch_all = "unrouted-agents"     # must be a registered index in a protected group
sources = { codex = "~/.codex/sessions", antigravity = "~/.gemini/antigravity-cli/conversations" }   # optional provider -> sessions folder(s)
```

`fleetwatch index status` reports each session index's exchange counts by provider and how many
runs were placed by launch, by folder, and by catch-all, followed by the unplaced count. Exchange
counts by provider are recorded on the next successful refresh.

**Deleted transcripts.** A session index keeps its history when Claude Code deletes an old transcript:
a session whose transcript is gone is held from its stored records, which are scrubbed again whenever
the scan rules change. To have deletions honoured instead, set `on_missing: remove` in the entry's
`transcripts:` block (a registered folder that is itself missing still holds its sessions). To take
one session out on purpose, run `fleetwatch index forget NAME SESSION_ID`: it removes the session's
stored records, tags and corpus files and rebuilds, and refuses while the transcript is still in a
registered folder (it would come back on the next refresh) unless given `--force`. Only the index's
owner session, or the owner at a terminal, may run it.

`index verify` prints numbers only (counts, checksums, MRR, yes/no), never probe text, results or
corpus text, and exits nonzero on any mismatch. `index schedule install` writes a launchd agent
(macOS) or a systemd user timer (elsewhere) that runs `index refresh --all` every 30 minutes, and
prints the command that starts it; it does not start it.

## Local presence (macOS)

`fleetwatch presence setup` builds the bundled Swift helper with `swiftc`, creates a Secure
Enclave signing key, and installs the helper and key blob in a root-owned folder. Run setup as
your ordinary user on a machine you trust right now. The command asks for `sudo` only to install
the files and pins the public key and paths through the trusted policy writer. `fleetwatch doctor`
reports when `swiftc` is missing.
The helper prints the public key as hex; setup stores it as base64 in the policy. Policy reads
decode it to bytes for signature verification and the doctor fingerprint.

When a protected action calls `presence.require`, fleetwatch checks the trusted policy, the
root-owned helper, the local GUI session, and the caller process. It refuses SSH. The helper asks
for device owner authentication once with an action-specific reason, then signs a fresh challenge
with the Secure Enclave key. fleetwatch verifies the signature against the pinned public key.
Each action requires a new prompt. A user cancellation, timeout, or failed check refuses the action.

Claude session records are classified by ancestry. On macOS, process binding checks the pid,
kernel start time, ancestry and available Claude environment markers, including Node hosted
Claude. Failed or unavailable binding prevents silent owner reads of enforced indexes; ordinary
session rights for unenforced indexes remain available. A terminal owner's challenge names the
owner, the terminal device when available, and the caller's pid and kernel start time.

## Privacy and trust

**The scrubber.** Every transcript exchange and reference document is scrubbed before anything is written to an index's corpus or state, and before any text is sent to the tagger. Secrets become `[secret]`, email addresses not on the allowlist `[email]`, phone numbers `[phone]`, numbers beside an id word (`user 4471923`) and each rule pack's id patterns `[id]`, and person names spaCy finds that are not allowlisted `[name]`. File and folder names are scrubbed like text. Besides the known key shapes, a run of 40 or more base64 or URL-safe characters that mixes case and digits like a random token is a secret, except a name made of three or more word-like segments between hyphens and underscores (numbers, words, short codes such as `AY2026` or `Q3`, acronyms), so a document named `2026-07-01_Faculty-Handbook_AY2026-27` keeps its name. The index records categories and counts, never values. The core rules are always on; settings.toml `[scanner] rule_packs` adds packs: the built-in `education` pack, or your own YAML files (`id_context_words`, `id_patterns`, `anon_ids` with a pairing rule that drops an exchange pairing an anonymous id with a name, `private_paths`, `institution_words`, `column_denylist`). Each index has an allowlist (`scan_allowlist.yaml`: emails, staff and other names that may stay, `keep` literals, `keep_patterns`) and a denylist stored as sha256 hashes of lowercased name tokens, so the names it holds are never written down. Accent-insensitive hashes are also accepted. `fleetwatch index triage NAME` lists person-name candidates the allowlist does not cover, as counts.

Per-index `institution_words:` in `scan_allowlist.yaml` keeps a term wrongly redacted as a name, and the education pack now includes common registrar terms.

**What the name scrub misses.** It redacts the names spaCy recognizes, and spaCy misses some, especially unusual ones. An all-capital surname is redacted when it sits beside a name written in normal case, a title or a roster comma ("Jean DUPONT", "Dr. Smith-JONES", "DUPONT, Jean"), is on the 2010 US Census surname list, and is not a known acronym, so "Claude API" stays. These stay in the text: a name written wholly in capitals ("JEAN DUPONT"), an all-capital surname on its own, a surname the Census list lacks, a surname that is also a common acronym ("MA", "CO"), and an all-capital surname where it appears again later without its given name. For an index that must keep names out, give the index a denylist of the names it must never hold; the denylist matches a name in any case.

**Tagging sends scrubbed text to a model.** With `tag: true` (the registry default), `index refresh` sends each new exchange, already scrubbed, to a small Claude model through `claude -p` (Haiku unless `tags.yaml` says otherwise) for an area, kinds, topics and a one-line summary. Tags are cached by content hash and a run tags at most `tag_budget_per_run` (400) exchanges, newest first. These calls use your Claude account. `--no-tag`, or `tag: false` in the registry's `defaults:` or an entry, turns it off.

**Trust groups.** Fleetwatch distinguishes four caller kinds: a Claude Code session, a delegated
Codex or Antigravity agent under a session, the owner at a terminal, and an untrusted process.
A session may read its own index. A delegated agent cannot read or refresh a protected index,
even when its launching session owns it. An owner may read any group without boundary enforcement.
An untrusted caller may
read only an unprotected index whose group allows `"*"`; the scheduled refresh remains available.
From inside a session, `search --index X` reads another session's index only when
the caller's group (the group of its own index) is in X's group `readers` in the registry
(`groups:`; `"*"` means everyone), or the session is in X's `extra_readers`. Otherwise it refuses and
names the rule. An index in a protected group (settings.toml `[groups] protected`, default `ferpa`)
is readable only by its owner session and its `extra_readers`, whatever the group's `readers` say.
Every `index` command that names an index runs the same check, and `index status` with no name lists
only the indexes the calling session may read. The ordinary trust group guard prevents accidental
cross-group reads; boundary-enforced groups add a presence check for fleetwatch commands. The files
remain readable by anyone with direct disk access. A plain terminal is the owner at a
shell and may read an unenforced index. A process that deliberately detaches from its agent parent, clears the
agent environment markers, and allocates a pseudo-terminal is classified as the owner; it could also
read the corpus files directly.

**Owner-only settings are files you can edit, and so can anything running as you.** The registry
records who approved an allowed name, and a refresh honors an item with no `approved_by` as your own
hand edit. Any process with your file access, an agent included, can write such an item into a
`registry.d` file directly, or edit any other registry setting, and fleetwatch cannot tell that
edit from yours: the owner-only rules apply to fleetwatch's commands, not to the files. Closing that
would take signed registry entries or storage an agent cannot write. Review changes to the registry
(each `docs add` and `docs remove` keeps the previous text as `<name>.yaml.bak`), and keep a
protected group for anything that must not be waived: a protected index refuses `allow_names`
however they were written.

**Groups are declared in the registry.** The first `fleetwatch index add` creates `<config>/indexes/registry.yaml` with its group; `index add --group` refuses a group the registry does not declare, so add others by hand:

```yaml
groups:
  work:     {readers: [work]}
  personal: {readers: [personal, work]}   # work sessions may read personal indexes
  ferpa:    {readers: []}                 # protected: readers never apply
```

**Protected groups scrub more.** The default protected group, `ferpa`, is named after the US student-records law. `index add` refuses to create an index in a protected group until the enabled rule packs define both `id_patterns` and `anon_ids` (the built-in `education` pack defines neither, so this takes a pack file of your own), and a protected index refuses `keep_patterns` and `person_names: false` in its allowlist.

## Settings

Optional `~/.config/fleetwatch/settings.toml` (the folder is `FLEETWATCH_CONFIG_DIR` when set):

```toml
timezone = "America/Chicago"  # an IANA name; default is the system's local zone
owner_name = "Your Name"      # optional
```

`timezone` sets the zone every date is shown in. A date-only `due` (`2026-10-28`) means midnight at the start of that day in this zone. A bad value falls back to the system zone.

The board's own preferences live in `[board]` and can also be set on the Settings tab (6). Each is read on every refresh unless noted, and an invalid value is ignored, so the board still draws:

```toml
[board]
start_tab = "needs"    # needs, todos, sessions, resume, indexes or settings; read when the board starts
interval = 5           # seconds between refreshes, 1 to 3600; --interval overrides it
horizon_days = 14      # hide dated to-dos due more than this many days out, 1 to 3650, or "all" (the default); --once and --json keep --horizon
```

Your to-dos and the `--once` timeline show each item's session in a short column. If your session names share a trailing word, list it and the column drops it (whole words, at the end of the name, one per name, none containing a space); an edit applies at the next draw, and a value that is not a list is ignored, as is any entry that is not a single word:

```toml
[board]
name_suffixes = ["Team", "Lane"]  # "Billing Team" shows as "Billing"; default none
```

Ctrl-T in the board and in the session finder types a standing message into the session before it jumps (see Send a message to a session). Replace the text with one line of your own, here or on the board's Settings tab (6); an invalid value is reported and the default is sent:

```toml
[jump]
review_message = "Please go through your pending questions and only the to-dos that are overdue or due today with me, one at a time, using the AskUserQuestion tool, and give me the context for each. Leave to-dos due later for another time."  # this is the default
```

The iTerm2 hotkey install writes a second, jump-window profile unless you turn it off:

```toml
[iterm]
jump_window = false           # default true: `fleetwatch iterm install` also installs the Control-Shift-D jump window
```

An index failure streak alerts, on the board's Needs you tab, in `fleetwatch doctor` and through `fleetwatch notify`, once the index's scheduled refresh has failed `index_failure_runs` runs in a row or for `index_failure_hours` hours, whichever comes first:

```toml
[alerts]
index_failure_runs = 3        # default 3
index_failure_hours = 6       # default 6
```

`[bulletin] file` overrides where `fleetwatch bulletin` reads and writes (a relative path is relative to the config folder, and `~` expands; default `<data dir>/bulletin.md`; `--file` and `FLEETWATCH_BULLETIN` take precedence):

```toml
[bulletin]
file = "bulletin.md"
```

The search indexer reads more keys from the same file (`[paths]`, `[transcripts]`, `[groups]`, `[scanner]`, `[docs]`, `[tagger]`, `[routing]`); they are documented at the top of `fleetwatch/settings.py`. The indexer reads the file strictly: an invalid value stops a refresh before any index is touched.

`[archive] dest` sets where `fleetwatch archive run` keeps its copies (see [Archive and restore](#archive-and-restore)).

**Other environment variables.** `FLEETWATCH_GH_CMD` replaces the `gh` command that watches run (it is split like a shell command line), and the scheduled watch job carries it along with `GH_CONFIG_DIR`. `FLEETWATCH_LAUNCH_AGENTS_DIR` and `FLEETWATCH_SYSTEMD_USER_DIR` move where `schedule install` writes its launchd and systemd files, which is useful for trying an install without touching your own. `FLEETWATCH_LAUNCHCTL` replaces the `launchctl` that `archive install` and `uninstall` run, and `FLEETWATCH_RSYNC` the rsync an archive run uses (empty for the built-in copy). A scheduled job carries the folder overrides that are set when you install it (`FLEETWATCH_CONFIG_DIR`, `FLEETWATCH_STATUS_DIR`, `FLEETWATCH_SESSIONS_DIR`, `FLEETWATCH_PROJECTS_DIR`, `XDG_DATA_HOME`, `XDG_STATE_HOME`), so install it from the shell whose settings you want it to use.

## Upgrading from the earlier name

The first run moves `~/.config/fleet`, `~/.claude/state/fleet` and `~/.local/share/fleet` to the `fleetwatch` folders, each with one atomic rename, and leaves a symlink at the old path so an older binary that is still running keeps reading the same files. If the new folder already exists it wins and the old one is left alone. A folder set by `FLEETWATCH_CONFIG_DIR` or `FLEETWATCH_STATUS_DIR` is never moved; `FLEETWATCH_NO_MIGRATE=1` turns the move off. The environment variables are now `FLEETWATCH_*`; the old `FLEET_*` names are not read.

## Tests

    FLEETWATCH_NO_MIGRATE=1 python3 -m unittest discover -s tests

## Credits

The logo was generated with Google's Gemini image model (Nano Banana) and its corners were made transparent afterwards.

## Contributing and security

See [CONTRIBUTING.md](CONTRIBUTING.md) for setup, the checks to run, and the fictional-names-only rule for tests and docs. Report security problems privately, as described in [SECURITY.md](SECURITY.md); do not open a public issue for one.

Licensed under the [MIT License](LICENSE).

fleetwatch is an independent project. It is not affiliated with or endorsed by Anthropic. Claude and Claude Code are trademarks of Anthropic.
