# The messy corpus

Synthetic inputs for the journey, invariant and generated tests (`tests/test_journey_*.py`,
`tests/test_invariant_*.py`, `tests/test_props_*.py`). Every name is invented and every path is
fictional or inside a test's temp HOME. Most shapes are built at test time from the templates in
this folder, so they carry the temp HOME's own paths. To add a shape, add its builder here and one
line below.

## Running

- `harness.py`: a temp HOME for every fleetwatch folder, and the real CLI run as a plain process,
  inside a live session (a detached process named `claude` with its own session record), or as the
  person at a terminal (a detached process with a pseudo-terminal). `detached.py` does the detaching.
- `board.py`: the dashboard on a temp HOME under Textual's pilot.
- `hypo.py`: the Hypothesis profiles, `default` (small, deterministic) and `dogfood` (large,
  random), chosen by `FLEETWATCH_HYPOTHESIS_PROFILE`.

## Shapes

Status files (`status_corpus.py`):

- to-dos with no ID;
- two to-dos with one ID;
- `upcoming` that is not a list: `5`, `"text"`, `[5]`;
- a `snoozed_until` in the past;
- an item with both `snoozed_until` and `done_at`;
- a naive and an offset due time;
- text with U+2028, U+2029, a bidi override (U+202E) and an emoji ZWJ sequence, and very long text;
- session names one character apart (`Build API`, `Build-API`);
- a stopped session's file, taken over by a new session ID and by a renamed session;
- a parked pair's two status files, with session IDs sharing a long prefix (`test_journey_parked_send.py`).

Transcripts (`status_corpus.py`):

- a fork whose old transcript ends with a `continued-in` entry;
- a `/login` continuation whose new transcript starts with a `session-owner` record (`via` `login`,
  `forkedFrom.sessionId` naming the old ID);
- the same record forged in a third session's transcript;
- the record placed past a bounded head;
- a truncated last line.

Index registry (`status_corpus.py`):

- a protected and an unprotected index owned by an old session ID;
- an index owned by a stopped session with no successor (it must not be flagged);
- an index name with spaces or shell metacharacters: the registry refuses it, recorded as a guard
  test (`test_invariant_index.py`).

Index data (`index_kit.py`, `index/rollouts.py`):

- a `search_config.yaml` that does not parse, one that is a list, and one that is a scalar;
- Codex rollouts with a bad timestamp, a missing timestamp, zstd compression (needs `zstd`), a
  damaged file, and an empty sessions folder.

Names for the scrubber (`index/names.py`):

- "SURNAME, Given-name" entries: plain, a lowercase or capital hyphen part, diacritics in the given
  name or the surname, in brackets, before a stop. Surnames come from the package's own surname
  data; given names from an invented syllable pool. Never a list of real people.

Sources and docs (`sources/tree.py`):

- a docs root with notes, a large fake `node_modules`, a fake `.git`, and a symlinked folder
  pointing outside the root;
- a `.txt` follow child that no include selects, and an empty `follow.exclude`.

gh (`gh/flaky_gh.py`):

- a `gh` stand-in that answers each route in turn: connection reset, i/o timeout, TLS handshake
  timeout, EOF, HTTP 502, HTTP 404, a stall, or a body, including overlapping pages that repeat a
  run ID.

Hooks (built inline in `test_journey_hooks.py`):

- a transcript that lags its Stop event;
- status writes run through `python -m fleetwatch`, `python3 -m fleetwatch` and `uvx fleetwatch`.

Board (`board/fake_iterm.py`):

- `osascript` and `ps` stand-ins that read one world file (pid to tty, which ttys are in iTerm2)
  and log every start;
- an empty HOME (a new install).
