"""fleetwatch's optional settings.toml, read from fleetwatch's config folder (FLEETWATCH_CONFIG_DIR, else
~/.config/fleetwatch). Every key is optional and the defaults carry nothing about any one person.

Board keys: `timezone` (an IANA name; default is the system's local zone) and `owner_name` (how
fleetwatch names you in prose; default empty). For the board a missing file is the defaults and an
unreadable or invalid value is ignored, because the board must still draw.

The search indexer reads the same file through `indexer()`, strictly: an invalid value stops
it, because a guess could scrub less than you asked for or rename every stored exchange.

    timezone = "Europe/Lisbon"        # day folders and displayed times
    owner_name = "Sam"                # sender label in transcripts: "Sam (user)"

    [board]                           # every key here is also editable on the board's Settings tab (6)
    name_suffixes = ["Team"]          # a trailing word cut from session names (display only); a list
                                      # of single words, none containing a space; default none
    start_tab = "needs"               # the tab the board opens on: needs, todos, sessions, resume,
                                      # indexes or settings; default needs; read at start
    interval = 5                      # seconds between board refreshes, 1 to 3600; default 5; the
                                      # --interval flag overrides it; read on every refresh
    horizon_days = 14                 # the board's look-ahead: Your to-dos hides dated to-dos due more
                                      # than this many days out (rows and counts), 1 to 3650, or "all";
                                      # default "all". Overdue, due-today and undated items always
                                      # show. `--once` and `--json` keep their own --horizon window

    [status]
    waiting_phrases = ["awaiting signoff"] # case-insensitive phrases in working_on; [] disables warnings

    [hooks]                            # settings for hooks wired in the agent tool
    status_question = true             # Stop: remind the agent to record its question, default true
    turn_context = true                # UserPromptSubmit: remind the agent about its status, default true
    footer_pattern = '^Footer:'        # optional regex for the start of a trailing reply footer
    ask_judge = "haiku"                # optional Claude model that status_question asks whether a reply with
                                       # no closing "?" still waits on the person, and whether any ask is
                                       # already on the board, which sends it the open items' text; up to
                                       # two short `claude -p` calls per reply, on your Claude account;
                                       # default "" (off)

    [design_review]                   # the design-review hook: a Claude model reads the design of each pull
                                      # request a session opens and hands it at most three notes; off until
                                      # a repository is listed; uses your Claude account
    model = "opus"                    # default "opus"
    pr_command = "gh pr create"       # the command that opens a pull request, default "gh pr create"
    [design_review.repos]             # your checkout of each repository = the branch its pull requests go to;
    "~/code/widget" = "main"          # its worktrees are included

    [iterm]
    jump_window = false               # skip the second hotkey profile (Control-Shift-D, `fleetwatch
                                      # jump`) that `fleetwatch iterm install` writes; default true

    [paths]
    data_dir = "~/.local/share/fleetwatch" # default $XDG_DATA_HOME/fleetwatch
    index_root = "..."                # default <data_dir>/indexes: one folder per index (corpus,
                                      # index, state), the logs, and the legacy registry location
    index_config_root = "..."         # registry.yaml, registry.d/ and each index's tags, probes,
                                      # allowlist and scripts; default <config>/indexes, or
                                      # index_root when only index_root is set (one root for both)
    projects_dir = "~/.claude/projects"
    build_python = "..."              # runs each index's search.py build; default this Python

    [transcripts]
    owner_kind = "owner"              # canonical sender kind of your own messages
    heartbeat_patterns = ["..."]      # regexes (multiline) that mark a scheduled prompt
    automated_prefixes = ["..."]      # a transcript whose first prompt starts so is skipped

    [groups]
    protected = ["ferpa"]             # groups that refuse keep_patterns and person_names: false
    guess = {"-work-" = "research"}   # project-folder fragment -> group, for `discover`

    [archive]
    dest = "~/.local/share/claude-session-archive/archive"  # where `fleetwatch archive run` copies
                                      # transcripts; CLAUDE_SESSION_ARCHIVE_DEST overrides it

    [send]
    helpers = ["docker"]              # more programs (their executable name, as ps ucomm shows it)
                                      # that may share Claude Code's foreground group when the board
                                      # sends a message; added to the built-in list; a shell is never
                                      # one. An invalid value adds nothing.

    [jump]
    review_message = "..."            # one line (at most 2000 characters) that Ctrl-T types into a
                                      # session before jumping to it; an invalid value uses the default

    [bulletin]
    file = "bulletin.md"              # where `fleetwatch bulletin` reads and writes; relative to
                                      # the config folder, ~ expands; default <data_dir>/bulletin.md

    [scanner]
    rule_packs = ["education"]        # added to the core rules; a name ending .yaml is a
                                      # pack file, relative to the config folder

    [docs]
    column_denylist = ["..."]         # replaces the composed default (core plus packs)
    missing_hold_hours = 72           # a docs folder that is missing as a whole (an unmounted
                                      # drive) keeps its documents this long after the first
                                      # refresh that found it missing; 0 removes them at once

    [tagger]
    default_guidance_file = "x.txt"   # replaces the built-in summary guidance (or
                                      # default_guidance = "text"); relative to the config folder

    [routing]
    catch_all = "unrouted-agents"     # optional index for unrouted agent runs (must be in a
                                      # protected group); with none set, unrouted runs are skipped
    sources = { codex = "~/.codex/sessions" }  # optional provider -> sessions folder(s)

Changing owner_kind, owner_name, timezone, heartbeat_patterns or automated_prefixes does not
reparse stored transcripts by itself: refresh an index with --full to apply them to it.

This module imports nothing else from fleetwatch: data.py imports LOCAL_TZ, a zone that
resolves on first use.
"""
import os
import re
import sys
import tomllib
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from datetime import datetime, timezone, tzinfo

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None


def config_dir():
    """fleetwatch's config folder: FLEETWATCH_CONFIG_DIR, else ~/.config/fleetwatch."""
    return os.environ.get("FLEETWATCH_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".config", "fleetwatch")


def settings_path():
    return os.path.join(config_dir(), "settings.toml")


# ------------------------------------------------------------------ board preferences
#
# The [board] keys the board reads on each refresh. Each has a validator that returns the reason a value
# may not be used (None when it may); the board ignores an invalid value and uses the default, and the
# Settings tab refuses to save one. The tab's order of names is views.TAB_TITLES' order.

BOARD_TABS = ("needs", "todos", "sessions", "resume", "indexes", "settings")
DEFAULT_START_TAB = "needs"
DEFAULT_BOARD_INTERVAL_S = 5
MIN_BOARD_INTERVAL_S, MAX_BOARD_INTERVAL_S = 1, 3600
ALL_DAYS = "all"
MIN_LOOK_AHEAD_DAYS, MAX_LOOK_AHEAD_DAYS = 1, 3650


def _whole_number(value, low, high, unit):
    if isinstance(value, bool) or not isinstance(value, int):
        return "is not a whole number"
    if not low <= value <= high:
        return "must be %d to %d %s" % (low, high, unit)
    return None


def check_start_tab(value):
    """None when value names a tab (any letter case), else the reason it does not."""
    if not isinstance(value, str) or value.strip().casefold() not in BOARD_TABS:
        return "must be one of %s" % ", ".join(BOARD_TABS)
    return None


def check_interval(value):
    return _whole_number(value, MIN_BOARD_INTERVAL_S, MAX_BOARD_INTERVAL_S, "seconds")


def check_look_ahead(value):
    """None when value is "all" (any letter case) or a whole number of days in range, else the reason."""
    if isinstance(value, str) and value.strip().casefold() == ALL_DAYS:
        return None
    if isinstance(value, int) and not isinstance(value, bool) and \
            MIN_LOOK_AHEAD_DAYS <= value <= MAX_LOOK_AHEAD_DAYS:
        return None
    return "must be a whole number of days, %d to %d, or %s" % (MIN_LOOK_AHEAD_DAYS, MAX_LOOK_AHEAD_DAYS, ALL_DAYS)


def check_suffix_word(word):
    """None when word may be a name suffix, else the reason: one nonempty word, no space or control
    character inside it."""
    if not isinstance(word, str) or not word.strip():
        return "a word cannot be empty"
    if any(c.isspace() or unicodedata.category(c) == "Cc" for c in word.strip()):
        return "%r holds a space or control character; one word per line" % word.strip()
    return None


def check_name_suffixes(words):
    """None when every entry may be a suffix word, else the first reason."""
    if not isinstance(words, list):
        return "is not a list"
    if not all_text(words):
        return "list entries must be text"
    return next((reason for reason in map(check_suffix_word, words) if reason), None)


def all_text(words):
    return all(isinstance(word, str) for word in words)


def _board(raw):
    raw = load() if raw is None else raw
    board = raw.get("board")
    return board if isinstance(board, dict) else {}


def name_suffixes(raw=None):
    """The words `[board] name_suffixes` cuts from session names: the entries that may be words, else
    none. An entry that is not a word (a number, a blank) is dropped and the rest still apply; the
    Settings tab's validator reports the list as invalid so the bad entry is visible there."""
    words = _board(raw).get("name_suffixes")
    if not isinstance(words, list):
        return []
    return [w.strip() for w in words if check_suffix_word(w) is None]


def start_tab(raw=None):
    """The index of the tab the board opens on: `[board] start_tab`, else Needs you (0)."""
    value = _board(raw).get("start_tab")
    if check_start_tab(value) is not None:
        value = DEFAULT_START_TAB
    return BOARD_TABS.index(value.strip().casefold())


def board_interval(raw=None):
    """Seconds between refreshes: `[board] interval`, else 5.0."""
    value = _board(raw).get("interval")
    return float(DEFAULT_BOARD_INTERVAL_S if check_interval(value) else value)


def look_ahead_days(raw=None):
    """How many days out a dated to-do may be due and still show on the board: `[board] horizon_days`;
    None, which shows every to-do, when it is unset, "all" or not valid."""
    value = _board(raw).get("horizon_days")
    return None if check_look_ahead(value) or isinstance(value, str) else value


def tilde(path):
    """A path as messages show it, with the home folder written ~."""
    home = os.path.expanduser("~")
    text = str(path)
    if home in ("", "/") or not (text == home or text.startswith(home + os.sep)):
        return text
    return "~" + text[len(home):]


def load(path=None):
    """The parsed settings.toml as a dict; {} when it is missing or not valid TOML."""
    return load_with_error(path)[0]


def load_with_error(path=None):
    """Return the settings and any read error. A missing file is an empty configuration."""
    try:
        with open(path or settings_path(), "rb") as fh:
            raw = tomllib.load(fh)
    except FileNotFoundError:
        return {}, None
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        return {}, exc
    return raw, None


def _zone(name):
    if ZoneInfo is None or not isinstance(name, str) or not name.strip():
        return None
    try:
        return ZoneInfo(name.strip())
    except Exception:
        return None


def system_tz():
    """The machine's local zone with its DST rules when they can be found, else its current UTC offset."""
    zone = _zone(os.environ.get("TZ", "").lstrip(":"))
    if zone is None:
        try:
            target = os.path.realpath("/etc/localtime")
            if "zoneinfo/" in target:
                zone = _zone(target.split("zoneinfo/", 1)[1])
        except OSError:
            zone = None
    return zone or datetime.now().astimezone().tzinfo or timezone.utc


def local_tz(raw=None):
    """The zone dates are shown and date-only `due` values are read in: settings.toml `timezone`, else the system's."""
    raw = load() if raw is None else raw
    return _zone(raw.get("timezone")) or system_tz()


def owner_name(raw=None):
    """The owner's name from settings.toml, or "" when none is set."""
    raw = load() if raw is None else raw
    name = raw.get("owner_name")
    return name.strip() if isinstance(name, str) else ""


def send_helpers(raw=None):
    """The `[send] helpers` names from settings.toml as a frozenset; empty when unset or invalid,
    because an unreadable list must never let more programs share the terminal."""
    raw = load() if raw is None else raw
    table = raw.get("send")
    names = table.get("helpers") if isinstance(table, dict) else None
    if not isinstance(names, list) or not all(isinstance(x, str) and x.strip() for x in names):
        return frozenset()
    return frozenset(x.strip() for x in names)


class LazyZone(tzinfo):
    """The local zone, read from settings.toml on first use rather than at import, so the
    folder migration and --demo's settings run before the zone is chosen. It stands in for
    the zone everywhere a tzinfo goes; the first call fixes it for the process."""

    def __init__(self, resolve=None):
        self._resolve = resolve or local_tz
        self._zone = None

    def zone(self):
        if self._zone is None:
            self._zone = self._resolve()
        return self._zone

    def utcoffset(self, dt):
        return self.zone().utcoffset(dt if dt is None else dt.replace(tzinfo=self.zone()))

    def dst(self, dt):
        return self.zone().dst(dt if dt is None else dt.replace(tzinfo=self.zone()))

    def tzname(self, dt):
        return self.zone().tzname(dt if dt is None else dt.replace(tzinfo=self.zone()))

    def fromutc(self, dt):
        # A zoneinfo zone refuses a datetime whose tzinfo is another object, so convert
        # under the real zone and hand back a datetime that carries this one.
        return self.zone().fromutc(dt.replace(tzinfo=self.zone())).replace(tzinfo=self)

    def __repr__(self):
        return "LazyZone(%r)" % (self._zone if self._zone is not None else "unresolved")


LOCAL_TZ: tzinfo = LazyZone()


# ------------------------------------------------------------------ indexer settings

class SettingsError(ValueError):
    """settings.toml holds something the indexer cannot use; the message names the key."""


# Claude Code's own scheduled prompts carry a scheduledTaskId the parser checks first; these
# catch a heartbeat prompt that arrives as ordinary text.
DEFAULT_HEARTBEAT_PATTERNS = ("HEARTBEAT", "^Heartbeat:")
# One-shot runs that are not a conversation: the security-review action and readiness probes.
DEFAULT_AUTOMATED_PREFIXES = ("Review this change for security vulnerabilities", "Reply with only")
DEFAULT_RULE_PACKS = ("education",)
DEFAULT_PROTECTED_GROUPS = ("ferpa",)
DEFAULT_WAITING_PHRASES = ("waiting on you", "waiting for you", "needs your", "your call",
                           "your ok", "your approval")


def waiting_phrases(raw=None, *, err=None):
    """Configured status wait phrases, extending the defaults; [] disables matching."""
    raw = load() if raw is None else raw
    table = raw.get("status")
    if not isinstance(table, dict) or "waiting_phrases" not in table:
        return DEFAULT_WAITING_PHRASES
    value = table["waiting_phrases"]
    if value == []:
        return ()
    if not isinstance(value, list) or not all(isinstance(p, str) and p.strip() for p in value):
        print("fleetwatch: warning: status.waiting_phrases must be a list of nonempty strings, "
              "using the defaults", file=err if err is not None else sys.stderr)
        return DEFAULT_WAITING_PHRASES
    return DEFAULT_WAITING_PHRASES + tuple(p.strip() for p in value)


def untracked_wait(doc, raw=None, *, err=None):
    """Whether a status says it waits on the person but records no question and no open to-do."""
    import time
    from . import data, holds

    working = doc.get("working_on")
    if not isinstance(working, str) or not any(
            re.search(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", working, re.IGNORECASE)
            for phrase in waiting_phrases(raw, err=err)):
        return False
    if data.items_of(doc.get("questions")):
        return False
    return next(holds.open_todos(doc, time.time()), None) is None


def is_protected(group, protected):
    """True when `group` is one of the protected groups (settings.toml [groups] protected),
    compared without case or surrounding space so a respelt group name is still protected.
    Every protected-group check goes through this, so the read guard and the scan rules
    never disagree about a group."""
    key = str(group or "").strip().casefold()
    return any(key == str(g).strip().casefold() for g in protected)
DEFAULT_OWNER_KIND = "owner"
DEFAULT_MISSING_HOLD_HOURS = 72
# The other canonical sender kinds; the owner's kind may not take one of these names.
RESERVED_KINDS = frozenset(("heartbeat", "subagent", "peer-session", "other", "interrupt"))
KIND_RE = re.compile(r"[a-z][a-z0-9_-]*")


def load_strict(path=None):
    """The parsed settings.toml; {} when the file does not exist. Raises SettingsError when
    it exists but is not valid TOML."""
    path = path or settings_path()
    try:
        with open(path, "rb") as fh:
            return tomllib.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise SettingsError("%s: %s" % (path, e))


def hook_settings():
    """Read the [hooks] table. A read or parse error leaves the agent turn alone."""
    table = load_strict().get("hooks", {})
    if not isinstance(table, dict):
        raise SettingsError("hooks must be a table")
    return table


def hook_enabled(table, name):
    """A wired hook is enabled by default. The value must be a TOML boolean."""
    enabled = table.get(name, True)
    if not isinstance(enabled, bool):
        raise SettingsError("hooks.%s must be a boolean" % name)
    return enabled


def ask_judge(table):
    """The Claude model that decides whether a reply waits on the person, or None when it is off."""
    model = table.get("ask_judge", "")
    if not isinstance(model, str) or model.strip().startswith("-"):
        raise SettingsError("hooks.ask_judge must be a Claude model name")
    return model.strip() or None


DEFAULT_PR_COMMAND = "gh pr create"


def design_review():
    """[design_review] as {"model", "pr_command", "repos"}; repos maps an expanded path to its base branch, {} is off."""
    table = load_strict().get("design_review", {})
    if not isinstance(table, dict):
        raise SettingsError("design_review must be a table")
    out = {}
    for key, default in (("model", "opus"), ("pr_command", DEFAULT_PR_COMMAND)):
        value = table.get(key, default)
        if not isinstance(value, str) or not value.strip() or value.strip().startswith("-"):
            raise SettingsError("design_review.%s must be a non-empty string that does not start with -" % key)
        out[key] = value.strip()
    repos = table.get("repos", {})
    if not isinstance(repos, dict) or not all(isinstance(b, str) and b and not b.startswith("-") for b in repos.values()):
        raise SettingsError('design_review.repos must map each repository\'s path to its base branch, "~/code/widget" = "main"')
    out["repos"] = {os.path.expanduser(path): base for path, base in repos.items()}
    return out


def state_dir():
    """fleetwatch's log folder: $XDG_STATE_HOME/fleetwatch, else ~/.local/state/fleetwatch."""
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "fleetwatch")


def archive_root(raw=None):
    """The transcript archive's folder (it holds projects/ and history.jsonl): CLAUDE_SESSION_ARCHIVE_DEST,
    else settings.toml `[archive] dest`, else ~/.local/share/claude-session-archive/archive. The default
    is where the archiver fleetwatch replaced kept its copies, so an existing archive is used in place."""
    env = os.environ.get("CLAUDE_SESSION_ARCHIVE_DEST")
    if env:
        return os.path.expanduser(env)
    raw = load() if raw is None else raw
    table = raw.get("archive")
    dest = table.get("dest") if isinstance(table, dict) else None
    if isinstance(dest, str) and dest.strip():
        return os.path.expanduser(dest.strip())
    return os.path.join(os.path.expanduser("~"), ".local", "share", "claude-session-archive", "archive")


def data_dir():
    """fleetwatch's data folder: $XDG_DATA_HOME/fleetwatch, else ~/.local/share/fleetwatch."""
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "fleetwatch")


@dataclass(frozen=True)
class IndexerSettings:
    tz: tzinfo
    owner_name: str                 # "" when unset; transcripts then say "User"
    owner_kind: str
    data_dir: Path
    index_root: Path
    projects_dir: Path
    build_python: str
    heartbeat_patterns: tuple
    automated_prefixes: tuple
    protected_groups: frozenset
    group_guess: tuple              # ((fragment, group), ...) in file order
    rule_packs: tuple               # built-in names, or absolute paths of pack files
    column_denylist: tuple = None   # None: compose from the packs
    default_guidance: str = None    # None: the tagger's built-in guidance
    config_root: Path = None        # where registry.yaml, registry.d and per-index config live;
                                    # None: same as index_root
    catch_all_index: str = None     # optional index name for unrouted agent runs (protected group)
    routing_sources: tuple = None   # None: provider defaults; else ((provider, (Path, ...)), ...)
    docs_missing_hold_hours: float = 72.0   # [docs] missing_hold_hours

    @property
    def owner_display(self):
        return self.owner_name or "User"

    def source_dirs(self, provider, default_path=None):
        """Session directories to scan for agent `provider`."""
        if self.routing_sources is not None:
            by_name = dict(self.routing_sources)
            if provider in by_name:
                return list(by_name[provider])
        if default_path:
            return [Path(os.path.expanduser(default_path))]
        return []


def _table(raw, key):
    v = raw.get(key, {})
    if not isinstance(v, dict):
        raise SettingsError("settings.toml: [%s] must be a table" % key)
    return v


def _str(t, key, where, default=None):
    v = t.get(key, default)
    if v is not None and not (isinstance(v, str) and v.strip()):
        raise SettingsError("settings.toml: %s%s must be a non-empty string" % (where, key))
    return v.strip() if isinstance(v, str) else v


def _strs(t, key, where, default):
    v = t.get(key)
    if v is None:
        return tuple(default)
    if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v):
        raise SettingsError("settings.toml: %s%s must be a list of non-empty strings" % (where, key))
    return tuple(v)


def _path(v, base=None):
    p = Path(os.path.expanduser(v))
    return p if p.is_absolute() or base is None else Path(base) / p


def indexer(raw=None, cfg_dir=None):
    """The indexer's settings, resolved and checked. `raw` is a parsed settings dict (default:
    settings.toml read strictly); relative file names resolve against `cfg_dir` (default: the
    config folder)."""
    cfg_dir = Path(cfg_dir or config_dir())
    raw = load_strict(cfg_dir / "settings.toml") if raw is None else raw
    if "timezone" in raw:
        tz = _zone(raw["timezone"])
        if tz is None:
            raise SettingsError("settings.toml: timezone %r is not a known IANA zone" % (raw["timezone"],))
    else:
        tz = system_tz()
    name = raw.get("owner_name", "")
    if not isinstance(name, str):
        raise SettingsError("settings.toml: owner_name must be a string")

    paths = _table(raw, "paths")
    ddir = _path(_str(paths, "data_dir", "paths.") or data_dir())
    root = _path(_str(paths, "index_root", "paths.") or str(ddir / "indexes"))
    projects = _path(_str(paths, "projects_dir", "paths.")
                     or os.environ.get("FLEETWATCH_PROJECTS_DIR") or "~/.claude/projects")
    cfg_root = _str(paths, "index_config_root", "paths.")
    if cfg_root:
        cfg_root = _path(cfg_root)
    elif "index_root" not in paths:
        cfg_root = cfg_dir / "indexes"
    else:
        cfg_root = root
    build_py = os.path.expanduser(_str(paths, "build_python", "paths.") or sys.executable)

    tr = _table(raw, "transcripts")
    kind = _str(tr, "owner_kind", "transcripts.", DEFAULT_OWNER_KIND)
    if not KIND_RE.fullmatch(kind) or kind in RESERVED_KINDS:
        raise SettingsError("settings.toml: transcripts.owner_kind %r must be lowercase letters, "
                            "digits, - or _, and not one of %s" % (kind, ", ".join(sorted(RESERVED_KINDS))))
    beats = _strs(tr, "heartbeat_patterns", "transcripts.", DEFAULT_HEARTBEAT_PATTERNS)
    for b in beats:
        try:
            re.compile(b)
        except re.error as e:
            raise SettingsError("settings.toml: transcripts.heartbeat_patterns %r: %s" % (b, e))
    prefixes = _strs(tr, "automated_prefixes", "transcripts.", DEFAULT_AUTOMATED_PREFIXES)

    gr = _table(raw, "groups")
    protected = frozenset(_strs(gr, "protected", "groups.", DEFAULT_PROTECTED_GROUPS))
    guess = gr.get("guess", {})
    if not isinstance(guess, dict) or not all(isinstance(v, str) for v in guess.values()):
        raise SettingsError("settings.toml: groups.guess must map folder fragments to group names")

    sc = _table(raw, "scanner")
    packs = []
    for p in _strs(sc, "rule_packs", "scanner.", DEFAULT_RULE_PACKS):
        packs.append(str(_path(p, cfg_dir)) if p.endswith((".yaml", ".yml")) else p)

    docs = _table(raw, "docs")
    cols = docs.get("column_denylist")
    if cols is not None:
        cols = _strs(docs, "column_denylist", "docs.", ())
    hold = docs.get("missing_hold_hours", DEFAULT_MISSING_HOLD_HOURS)
    if isinstance(hold, bool) or not isinstance(hold, (int, float)) or hold != hold \
            or hold < 0 or hold == float("inf"):
        raise SettingsError("settings.toml: docs.missing_hold_hours must be a number of hours, 0 or more")

    tg = _table(raw, "tagger")
    guidance = _str(tg, "default_guidance", "tagger.")
    gfile = _str(tg, "default_guidance_file", "tagger.")
    if guidance and gfile:
        raise SettingsError("settings.toml: set tagger.default_guidance or default_guidance_file, not both")
    if gfile:
        try:
            guidance = _path(gfile, cfg_dir).read_text(encoding="utf-8")
        except OSError as e:
            raise SettingsError("settings.toml: tagger.default_guidance_file: %s" % e)

    rt = _table(raw, "routing")
    unknown_rt = sorted(set(rt) - {"catch_all", "sources"})
    if unknown_rt:
        raise SettingsError("settings.toml: routing.%s is not a setting" % unknown_rt[0])
    catch_all = _str(rt, "catch_all", "routing.")
    rsources = None
    if "sources" in rt:
        src_tbl = rt["sources"]
        if not isinstance(src_tbl, dict):
            raise SettingsError("settings.toml: routing.sources must be a table mapping provider names to path(s)")
        parsed = []
        for prov, val in sorted(src_tbl.items()):
            if not isinstance(prov, str) or not prov.strip():
                raise SettingsError("settings.toml: routing.sources provider name must be a non-empty string")
            if isinstance(val, str):
                if not val.strip():
                    raise SettingsError("settings.toml: routing.sources.%s must be a non-empty path" % prov)
                parsed.append((prov.strip(), (_path(val.strip()),)))
            elif isinstance(val, list) and all(isinstance(x, str) and x.strip() for x in val):
                parsed.append((prov.strip(), tuple(_path(x.strip()) for x in val)))
            else:
                raise SettingsError("settings.toml: routing.sources.%s must be a path or list of paths" % prov)
        rsources = tuple(parsed)

    return IndexerSettings(
        tz=tz, owner_name=name.strip(), owner_kind=kind, data_dir=ddir, index_root=root,
        projects_dir=projects, build_python=build_py, heartbeat_patterns=beats,
        automated_prefixes=prefixes, protected_groups=protected, group_guess=tuple(guess.items()),
        rule_packs=tuple(packs), column_denylist=cols, default_guidance=guidance,
        config_root=cfg_root, catch_all_index=catch_all, routing_sources=rsources,
        docs_missing_hold_hours=float(hold))
