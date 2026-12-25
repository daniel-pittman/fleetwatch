# How fleetwatch works

This page is reference for how the pieces fit together, what the privacy scrubber does to your
text, and how trust groups decide who may read which index. The [README](../README.md) covers
every command and setting.

## Architecture

fleetwatch has three layers. Each one reads less than the one above it needs to know.

<p align="center">
  <img src="images/architecture.svg" width="780" alt="Architecture diagram. Three inputs on the left: each session, which writes one small status file with fleetwatch write-status; Claude Code, which provides the session registry, claude agents --json and the transcripts; and reference folders of Markdown, PDF and Office files. The status file and the registry feed layer 1, the board, a Textual app with the tabs Needs you, Your to-dos, Sessions, Resume and Indexes, which feeds you through the hotkey overlay, where Enter jumps to a session's iTerm2 tab. Transcripts and reference folders feed layer 2, session memory, which parses, scrubs, tags and refreshes, and keeps the registry and trust groups. It sends scrubbed text to an optional tagger, a small Claude model, and passes a scrubbed corpus to layer 3, the search engine: SQLite FTS5, embeddings and a cross-encoder reranker, which answers fleetwatch search for a session or for you.">
</p>

1. **The board** reads Claude Code's own records (the session registry, `claude agents --json`,
   and the transcripts) and the status file each session writes. It decides which sessions are
   alive, which are stuck on a prompt, and what each one needs from you. A live background job
   linked to an interactive session appears as one row: the job supplies its activity and status,
   while the interactive process supplies the jump terminal. This link works on macOS only because
   the process start time needed to verify it is unavailable on other platforms. The board never changes Claude Code's
   records. What it writes is the status folder (through `write-status`, `status`, board holds and `prune`) and
   its own two files in the config folder: `state.json`, where it remembers folds, sorts, local fallback holds
   and hidden Resume session IDs,
   and `groups.toml`, when you move a session to another group.
2. **Session memory** reads transcripts and reference folders, scrubs them, and writes a corpus
   of Markdown files for the engine. It owns the index registry and the trust groups.
3. **The search engine** (`fleetwatch.search.engine`) is a plain library over SQLite FTS5,
   sentence-transformer embeddings and a cross-encoder reranker. It works on any folder of
   Markdown and knows nothing about sessions.

### How the parts connect

- **A session** writes its status with `fleetwatch write-status`. The command finds the calling
  session by walking up the process tree to the first process with a registry entry, stamps the
  name, session ID and time, and writes `~/.claude/state/fleetwatch/<name>.json`. The board joins
  the file to the live session by session ID first and by name second, so a renamed session keeps
  its file. Only named, interactive sessions report: the command refuses (exit 3) when the caller
  looks like a helper (a worktree or run id, a headless `-p` or SDK run, or a name Claude Code
  derived itself), so helpers do not leave status files or orphan questions. `--force` overrides it.
  A full write starts from the live file shown by `write-status --print-path`. The write protects
  questions stamped by `status` or moved from another session. Clearing or transferring an item
  leaves a record of its ID and content hash in the holder's file for 14 days. A full write
  that resends the ID or the same content without an ID requires `--revive ID`, which removes
  its record. A transfer removes the arriving ID's record from the receiver's file. A rename
  takeover merges recent records from both files before carrying open items.
- **Agent hooks** (optional) are small commands an agent tool runs at fixed events: `fleetwatch hook
  status-question` on Claude Code's `Stop` and `fleetwatch hook turn-context` on `UserPromptSubmit`.
  They read the event JSON on stdin, print JSON, fail open, and never load the search stack.
  At each `Stop`, `status-question` compares hashes of the open questions and to-dos with those from
  the session's previous `Stop`, so a routine status write does not count as recording an ask. With
  `[hooks] ask_judge` set, a Claude model reads the end of a reply that has no closing `?`, and a second
  call checks an ask against the session's open items before the reminder. `status-question.log` holds
  the time, session ID, project folder name and which check fired, never the text.
  `fleetwatch doctor` reads Claude Code's settings files to report whether each is wired and never
  writes them. See "What makes fleetwatch work" in the README.
  `fleetwatch hook design-review` runs in the background after a pull request is opened in a repository you
  listed: a Claude model reads the change's design, and exit code 2 hands its notes to the session.
- **Snooze and done** (`S` and `x` on a to-do) write `snoozed_until` or `done_at` on the item
  in its owning session's status file, guarded by that file's session ID. The board never writes
  a file it cannot attribute. A refused write keeps a local hold in `state.json` and reports
  `local only`. Local keys use the session name and item ID, with the older session ID and content
  hash key for items without an ID. Existing older keys still match. The status file takes priority.
  The view removes held items from every row and count and keeps them for the `u` view. A snooze
  ends on its date; a done hold ends when the item is removed or explicitly undone. The board's
  presets, Monday-first calendar and `status todo edit --snooze` use the same local date rules.
- **Convert** (`v` on Needs you or Your to-dos) moves a question to a dated to-do after the
  date picker, or raises a to-do as a question immediately. The owning status file is locked and
  checked by session ID and name, as for `x`, and the item is found there by its ID (or, for a
  question without one, its text and time) at its place in the raw list. A Needs-you task row carries
  the keys its own sessions reported, so it converts only that session's copy; a merged Your to-dos
  row, a held row, and a to-do of a session Needs you lists as not running (its question would not
  show) are refused before anything is written. The ID, text, `since` and `moved_from` travel with the item,
  which gets `converted_at`; a later full write that resends the old form keeps the converted one.
  The owner's `updated` is not touched. Upcoming items may hold the same optional ISO 8601 `since`
  as questions.
- **Tab filters** (`f`) keep one choice per tab in board memory for this run. A restart resets
  them to all. The board selects source rows before sorting and grouping, so empty groups are
  omitted and sort, fold and cursor state compose with the filter. The picker counts each option
  from the current source rows. Tab badges and warnings keep their full counts. Needs you also
  filters matching tasks, questions or prompts within each session row. Its urgent choice includes
  overdue to-dos, waiting prompts and sessions in the blocked or waiting states; its all choice
  includes Indexes, Watches and Personas.
- **The Settings tab** writes `settings.toml` only when you change an option there, and only the
  options its registry lists (`fleetwatch/settings_edit.py`); paths, trust and protected groups and
  other guard settings are never among them. It edits the one key on the file's text, so comments
  and order stay, and writes only when the edited text parses to the same settings with that key
  alone changed: a temporary file in the same folder, synced, then renamed over the old one. `R`
  removes every key the registry lists in one such write; a star marks an option whose value is
  set and differs from its default.
- **The index registry** (`<config>/indexes/registry.yaml`, plus one file per index in
  `registry.d/`) names every index, its trust group, its owner session and its transcript
  folders. `fleetwatch index add` creates an entry for the calling session.
- **An index** has configuration (tag taxonomy, probe questions, scrub allowlist) under
  `<config>/indexes/<name>/` and data (corpus, search database, state) under
  `<data>/indexes/<name>/`. `fleetwatch index refresh` parses the transcript into exchanges,
  scrubs them, optionally tags them, and rebuilds the search database when something changed.
- **The board** reads the registry and each index's state only to show the Indexes tab. It shows
  statuses and counts, including exchanges by provider and routing placements from the last
  refresh. Each row names the owner session from the registry, and Enter on it jumps to that
  session's iTerm2 tab or resumes it
  through the same path as the Resume tab. A fresh refresh lock marks an index as refreshing, and
  an index that a running refresh has not reached yet is waiting, not stale.
- **Notifications** (`fleetwatch notify`) are a separate process, not part of the board. Each poll it
  reads the same records the board reads, compares them with the keys it announced before (kept in
  `notify-state.json`, names and hashes only), and hands the delivery tool a session name and a kind
  as separate arguments. A click jumps through `fleetwatch jump`, which reuses the board's iTerm2 jump.
- **Watches** are standing GitHub checks a session declares in its status file, each one kind from
  a fixed menu on one repo. `fleetwatch watch run`, on a 15-minute launchd agent or systemd timer,
  reads every status file, skips the sessions that are active (live, with a status newer than 1.5
  times their cadence), and checks the rest through read-only `gh api` calls. It keeps one state
  file per owner session under fleetwatch's state folder, holding item numbers, states, counts and
  times, never a title, body, branch, check name or login. A run takes the least recently checked
  sessions first, stops starting lookups after 10 minutes, and stops at once when gh cannot run or
  three lookups in a row get no answer; it records the outcome in `watches/run.json`, so a problem
  that hits every watch is one row on the board. The board reads those files for its
  Watches section on Needs you and never calls GitHub; a session that resumes reads its own flags
  with `fleetwatch watch report` and clears them with `fleetwatch watch ack`.
- **A search** (`fleetwatch search`) finds the calling session's own index from process ancestry,
  checks the trust guard when you name another index, and hands the query to the engine.
  Repeatable `--provider` filters apply to both keyword and similarity retrieval. A mixed
  index labels exchange hits with their providers.
  With `--all`, it classifies the caller once, checks each index without a presence prompt,
  searches only allowed indexes, and merges hits by cross-encoder score. Results name their
  source index. The standard-error summary counts searched indexes, unreadable indexes, and
  indexes requiring a presence check; those require a separate `--index NAME` search.

The board loads the memory layers only for the `search` and `index` commands, so `fleetwatch`
and `write-status` start without importing the model libraries.

## Source watches

A `source` watch (see Source watches in the README) keeps a copy of a web page or document current without re-indexing noise.

At declaration and run time, the source's output paths are checked against index selection. A non-indexed or sensitive output is refused if any docs or plain index would select it; an indexed output is refused if no index includes it. Selection checks account for OCR options, folder globs, folder symlinks and case-insensitive file systems. Containment in the session's own folder still uses exact path spelling. An invalid source gets its own flag while the session's other sources and GitHub watches run.

- **The change test is on text, never raw bytes.** A complete HTTP 200 transfer is converted to readable text (the `extract` region of an HTML page or the indexer's converters for PDF, Word and Excel files), then normalized: volatile markup such as email obfuscation, nonces, cache-busting query strings, session ids and whitespace runs is removed, along with the source's own `ignore` patterns. HTML block boundaries remain newlines for useful diffs. A matching hash counts as unchanged only while every configured output exists. An unchanged fetch leaves the stored file's modification time alone.
- **History lives in fleetwatch's state folder,** under `sources/<session>/<label>/`, outside every index docs root and plain source. Index discovery excludes the state tree even after a registry change. A change stores the old raw file, its normalized text and a diff against the new version, plus a change log that holds times, states, hashes and sizes but never content. History is read only on request, with `fleetwatch watch history`, after the destination passes the same ownership check used for storage.
- **Index work stays on the index schedule.** On `new` or `changed`, raw and text outputs are staged and published together under the session lock. The watch marks an index refresh request, then the existing index schedule converts the changed document. A watch run never starts an index rebuild. GitHub checks run before sources with a separate budget, and no session lock is held during a network fetch.
- **Follow targets are guarded against silent replacement.** `follow.exclude` filters candidate links before `follow.link` selects one. Each follow child records its resolved target URL after the first store; a later run that resolves a different URL keeps the stored copy and flags `retargeted` until `fleetwatch watch ack` accepts the new target for the next run. When two or more follow children of one session resolve to the same target URL in one run, none are written and each is flagged `collision`.
- **The board reads state, not content.** The watch run records a label, a state, times and a flag per source; the board shows the label and the flag word and nothing else.

## What the scrubber keeps

Every transcript exchange and reference document is scrubbed before anything is written to an
index, and before any text goes to the tagger. This is a fictional message before and after:

```
Sent:    Send the vendor contract to Jordan Lee at jordan.lee@example.com or
         call 303-555-0142. The vendor login is user 4471923 and the key is
         sk-ant-api03-AbCd...(a fictional key)
Stored:  Send the vendor contract to [name] at [email] or call [phone]. The
         vendor login is user [id] and the key is [secret].
```

The index records how many of each category it replaced (here one each of `secret`, `email`,
`phone`, `numeric-id` and `person-name`), never the values.

The scrubber combines patterns with spaCy's English name recognizer. A core rule set is always
on: secrets and keys, email addresses, phone numbers, numbers beside an id word (`user 4471923`),
and person names. Rule packs add to it. The `education` pack ships with fleetwatch and knows the
id words of student systems. You can write your own packs as YAML files in your config folder and
list them in `settings.toml` under `[scanner] rule_packs`. A pack can define id patterns,
anonymous-id formats with a rule that drops any exchange pairing one with a name, private paths
to flag, and spreadsheet columns to drop on conversion.

Each index has an allowlist (`scan_allowlist.yaml`) for the addresses and names that may stay,
such as colleagues or project names that look like people, and a denylist stored as sha256 hashes
of name tokens, so the names it holds are never written to disk. `fleetwatch index triage NAME`
lists person-name candidates the allowlist does not cover, as counts.

The scrubber is good, not perfect. spaCy misses some names, and no pattern list knows every key
format. An all-capital surname is redacted when it sits beside a name in normal case, a title or
a roster comma ("Jean DUPONT", "DUPONT, Jean"), is on the 2010 US Census surname list, and is not
a known acronym. A name written wholly in capitals, an all-capital surname on its own, and a
surname that is also a common acronym stay in the text. Where names must stay out of an index,
give the index a denylist, which matches a name in any case.

## Presence and process binding

The macOS presence helper uses LocalAuthentication once, then signs a fresh challenge with the
same evaluated context and a Secure Enclave P-256 key. The challenge contains a random nonce,
action, target, session name and ID (or "owner at terminal" and its terminal device), caller pid
and kernel start time, and UTC time. The Python
verifier checks the DER signature against the public key pinned in the trusted policy. The helper
path also comes from that policy. There is no proof cache.

Session classification follows the session record and Claude ancestry on each platform. On macOS,
binding checks the pid, kernel start time, ancestry, and available environment markers. A
mismatched `CLAUDE_PID` or `CLAUDE_CODE_SESSION_ID` refuses binding. Only a bound session whose
ID matches `owner_session_id` silently reads an enforced index. When binding is unavailable,
the session retains ordinary access to unenforced indexes and needs presence for enforced reads.
Listings and dry runs never prompt; a handover prompts once for all enforced indexes it moves.

## Trust groups

`index transfer NAME --to-session SESSION_ID` changes the owner recorded in the index's
`registry.d` entry. The current owner session may transfer an unprotected index. Another
session can claim an ended owner's index only for itself, only when it can already read it.
The owner at a terminal may also transfer indexes, including protected ones; a boundary-enforced
group additionally requires presence. A session transfer
is refused if it would give the target or an added session access to any index, the transferred one included. This does not cover the former owner, who may keep read access through the `transcripts.sessions` fallback until that is changed. The old
transcript IDs stay listed and the target is added. A session may pass only the current owner's
ID to `--add-transcripts`; the owner at a terminal may add other IDs, except IDs belonging to a
protected index in a different group. Each move is recorded in the entry's `transferred` list
with names, IDs and date. A library call with `dry_run=True` checks without writing or creating
a lock file; its result is advisory.

Every index belongs to a group, such as `work`, `research` or `personal`. The registry declares
the groups and says which groups may read which. A session's own group is the group of its own
index. A session always reads its own index. When it runs `fleetwatch search --index X`, fleetwatch
checks that its group is among X's group readers, or that the session is named in X's
`extra_readers`, and otherwise refuses and names the rule.
`fleetwatch search --all` applies the same read decision separately to every index before
opening it and never prompts. An index needing a presence check is skipped.

Declare groups in `registry.yaml`. These three cover the usual cases:

```yaml
groups:
  team:     {readers: ["*"]}               # shared: every session may read it
  work:     {readers: [work]}              # private: only work sessions
  personal: {readers: [personal, work]}    # work sessions may also read personal indexes
  ferpa:    {readers: []}                  # protected: readers never apply
```

- **Shared.** `readers: ["*"]` opens a group to every session. Use it for team lessons learned,
  a methodology library or project notes.
- **Private.** A group that lists only itself is readable by sessions whose own index is in that
  group. List another group to let it in one direction only, as `personal` does above.
- **Protected.** A group named in `settings.toml` `[groups] protected` (default `ferpa`, after the
  US student-records law) is readable only by its owner session and the sessions in the index's
  `extra_readers`, whatever the group's `readers` say. The refusal reads:

  ```
  fleetwatch search: refused: index 'advising-notes-session' is in the protected group
  'ferpa', which only its owner session and the sessions in its extra_readers may read;
  group readers never apply. To allow it, the owner adds your session to extra_readers in
  that index's registry entry.
  ```

A protected group also scrubs more. `index add` refuses to create an index in a protected group
until the enabled rule packs define both `id_patterns` and `anon_ids` (the built-in `education`
pack defines neither, so this takes a pack file of your own), and a protected index refuses
`keep_patterns` and `person_names: false` in its allowlist.

Every `index` command that names an index runs the same check, and `index status` with no name
lists only the indexes the calling session may read. At a plain terminal, outside any session,
you are the owner and may read indexes outside boundary-enforced groups; those groups require presence.

The ordinary trust group guard prevents mistakes. The index files are ordinary files
that anyone who can read your disk can read. What it prevents is the realistic failure: a session
working on one project searching its way into another project's records because a search
returned them.

## Boundary policy

The optional root-owned policy file names groups that require a presence check. Its default
path is `/Library/Application Support/fleetwatch/policy.toml` on macOS or
`/etc/fleetwatch/policy.toml` elsewhere. `FLEETWATCH_POLICY_FILE` can add enforced groups or
pinned index names from another file, but cannot replace the system policy or supply grants,
the pinned key, or the helper. Tests use an in-process system-path seam. fleetwatch trusts
grants, the pinned key, and the helper only when the
policy and every parent directory are root-owned and not group- or world-writable. Enforced
group and pinned index names from an untrusted policy still restrict reads and changes.
Caller identity reads the real `~/.claude/sessions` directory; `FLEETWATCH_SESSIONS_DIR` changes
ordinary data reads but does not redirect identity decisions.

Run `fleetwatch presence enforce GROUP --dry-run` to review the diff, then run the same
command without `--dry-run` as your normal user to install it. Enforcing a group pins its current
index names; `release GROUP` unpins them, while `enforce --index NAME` pins one index. The
approved bytes enter the root installer over stdin; it publishes an adjacent root-owned temporary
file atomically and restores the old bytes if verification fails. See
[SECURITY.md](../SECURITY.md#boundary-enforced-groups) for the boundary's scope.
