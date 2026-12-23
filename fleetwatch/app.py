"""fleetwatch live view: a Textual app with tabs along the bottom and folding sections."""
import asyncio
import calendar
import glob
import os
import sys
import textwrap
import threading
import time
from datetime import date, datetime, timedelta

from rich.cells import cell_len
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.geometry import Size
from textual.screen import ModalScreen
from textual.scroll_view import ScrollView
from textual.strip import Strip
from textual.widgets import ContentSwitcher, Input, OptionList, Static, TextArea
from textual.widgets.option_list import Option

from . import __version__
from . import (config, data, find, hangup, holds, index_health, iterm, park, persona, prune, radar, resume,
               send, settings, settings_edit, status, views, watches, write_status)

STATUS_SECONDS = 10.0
RESCAN_SECONDS = 60.0
# Below this size the radar is hidden: it floats over the bottom-right corner of the lists, so it only
# appears where the rows to its left are not crowded.
RADAR_MIN_ROWS, RADAR_MIN_COLS = 32, 100
RADAR_BOTTOM_GAP = 2      # the hint line and the tab bar sit below the mark and its version line
TAB_OPEN_RESCAN_SECONDS = 15.0
# A window just opened takes a few seconds to show up as a live session. Until it can, this is what
# stops a second press from putting two processes on one transcript.
REOPEN_GUARD_SECONDS = 30.0
FIND_NOUNS = ("a row on Needs you", "a to-do", "a session", "a session to resume", "an index", "a setting")
FIND_ROW_ROOM = 60                        # the find box's row width less its separators
CURSOR = "reverse"
OPEN, SHUT = "▾", "▸"

# (keys, what they do). The board wraps each description under its own column, so every line fits the
# terminal, and the help screen scrolls for the rest.
HELP_KEYS = [
    ("1 to 6, Tab, Shift-Tab", "switch tabs (or click one)"),
    ("up/down, j/k", "move the cursor; PgUp/PgDn and the wheel scroll"),
    ("Enter, g", "jump to the row's session in iTerm2 (helpers: their own tab, else the parent's); on a "
                 "section header, fold it; on a row tagged 'not running', offer to reopen it"),
    ("t", "tell: type one line into the Claude Code prompt of the session the row is about, in its iTerm2 "
          "tab, without leaving the board; refused when the row cannot name one running session, or that "
          "session is at a prompt or its tab is not running Claude Code alone"),
    ("Ctrl-T", "jump like Enter, after typing the review message (settings.toml [jump] review_message) into "
               "the session's prompt by the same path and refusals as t; a refusal still jumps and says why; "
               "also in the Ctrl-K finder"),
    ("click", "select the row; click a tab to switch to it; click the ▸ or ▾ arrow to fold"),
    ("double click", "jump like Enter"),
    ("/", "find a row on this tab by part of its text; Enter does what Enter does on that row"),
    ("Ctrl-K", "find a live session from any tab, Enter jumps, Ctrl-T asks it to review, then jumps"),
    ("Space", "open or close the row (▸ closed, ▾ open)"),
    ("right arrow, left arrow", "open, close"),
    ("z", "fold all: open every row and group in this tab, or close them all"),
    ("e / c", "open all / close all rows in this tab"),
    ("y", "on the Indexes tab (5): copy the highlighted index's next command, or a search command for a "
          "healthy one"),
    ("s", "change the sort order of this tab (remembered)"),
    ("f", "filter the current tab; a picker shows every option and its current row count. "
          "Needs you: u urgent, o overdue, d due today, b blocked (stuck on a prompt), h health, "
          "q questions, t to-dos, a all"),
    ("G", "group every tab by project folder, or ungroup; on To-dos, cycle by day, by project folder and "
          "no groups"),
    ("m", "move the highlighted session to another group"),
    ("S", "snooze the highlighted to-do: 1/2/3 days, w one week, m next Monday, c calendar, d type "
          "a date; it comes back by itself; writes to its status file when the item has an owner"),
    ("x", "mark the highlighted to-do done; it stays hidden until cleared; writes to its status file "
          "when the item has an owner"),
    ("v", "convert the highlighted question to a dated to-do with the date picker, or raise a to-do "
          "as a question; writes to its owning status file"),
    ("u", "on To-dos or a to-do row: show or hide the snoozed and done items (S or x on one puts it back); "
          "elsewhere, unpark the highlighted session"),
    ("P", "prune unnamed finished sessions' status files (y moves them, n adds the named ones, Esc cancels)"),
    ("p", "park the highlighted session with a note; on the Settings tab (6), preview"),
    ("i", "on the Resume tab: details of the row (session ID, full folder, transcript)"),
    ("r", "refresh now; on the Settings tab (6), reset the highlighted option to its default"),
    ("R", "on the Settings tab (6): reset every option the tab manages, after naming them and asking"),
    ("?", "show or hide this help"),
    ("q, Ctrl-C", "quit"),
]
HELP_NOTES = [
    "The Indexes tab (5) shows each index's health and its owner session: status and counts only, never what "
    "is in it. Enter on an index row jumps to its owner's iTerm tab, or resumes the owner when it is not "
    "running; with no owner it says which command to run. Space folds the row.",
    "A Watches section on Needs you lists what a stopped session's watches found on GitHub: counts and issue "
    "or PR numbers only, and which watched sources changed or are due, by label only. Enter goes to the owner "
    "session, which reads them with `fleetwatch watch report`.",
    "Snoozed and done to-dos are written to the owner's status file when it can be identified; "
    "otherwise they are held locally.",
    "Snooze calendar: Monday first; arrow keys move one day or week, PgUp/PgDn move a month, t returns "
    "to tomorrow, Enter picks, Esc returns to the list, and a click picks a day. Today and earlier are "
    "dimmed and cannot be picked. * marks the item's due date. Press d to type a date. Try tomorrow, "
    "today (due dates only), YYYY-MM-DD, YYYYMMDD, 3d, 2w, fri or friday, dec 15 "
    "or 15 dec, 12/15 (US month/day), or 15 (this or next month; clamps in short months).",
    "Group headers show nonzero counts of what needs you: prompts, silent sessions, questions, overdue, "
    "due today and other to-dos. In a narrow terminal those shorten to ! prompt, ~ silent, "
    "? question, ⏰ overdue, ◷ due today and ✎ to-do.",
    "Sessions shows the last persona check. The Personas section on Needs you flags live sessions whose "
    "last check failed or is older than three times their cadence. Enter jumps to the session and t opens Tell.",
]
HELP_RESUME = [
    ("Enter", "resume here: fleetwatch exits and this terminal becomes the session"),
    ("o", "resume in a new iTerm window (Ctrl-O in the find box)"),
    ("/", "find by part of a name or folder; Enter resumes"),
    ("i", "details: session ID, full folder, transcript"),
    ("H", "hide or unhide the highlighted session"),
    ("U", "show or hide hidden sessions"),
]
HELP_SETTINGS = [
    ("Enter", "edit the highlighted option in a box that checks the value as you type and never saves an "
              "invalid one; a list (name suffixes) takes one word per line, Ctrl-S saves and Esc cancels"),
    ("r", "reset: remove the option from settings.toml so its default applies (asks first)"),
    ("R", "reset all: remove every option the tab manages after naming them (asks first); other lines of "
          "settings.toml, comments and order stay as they are"),
    ("p", "preview: what the option does now; Ctrl-T types exactly the review message, and name suffixes "
          "show how names look on Your to-dos and in --once timelines"),
    ("*", "beside an option whose value differs from its default"),
]
HELP_HOTKEY = [("Ctrl-Shift-F", "hides this window; q quits fleetwatch; a resume always opens a new window")]
HELP_COLUMN = 26
HELP_CLOSE = "Esc, q or ? closes this help. Up, down, PgUp, PgDn, Home and End scroll."


def help_lines(width):
    """The help as plain lines no wider than `width`: each key's description wraps under its own column."""
    col = min(HELP_COLUMN, max(width // 3, 8))
    room = max(width - col - 2, 12)

    def entries(rows):
        out = []
        for keys, what in rows:
            parts = textwrap.wrap(what, room) or [""]
            lead = ("  " + keys).ljust(col + 2) if len(keys) <= col - 1 else "  " + keys + "\n" + " " * (col + 2)
            first = lead.split("\n")
            if len(first) == 2:
                out.append(first[0])
                lead = first[1]
            out.append(lead + parts[0])
            out += [" " * (col + 2) + p for p in parts[1:]]
        return out

    lines = ["fleetwatch %s keys" % __version__, ""] + entries(HELP_KEYS) + [""]
    for note in HELP_NOTES:
        lines += textwrap.wrap(note, width) + [""]
    lines += ["On the Resume tab (4):"] + entries(HELP_RESUME) + [""]
    lines += ["On the Settings tab (6):"] + entries(HELP_SETTINGS)
    lines += ["", "In the fleetwatch hotkey window:"]
    lines += entries(HELP_HOTKEY) + [""] + textwrap.wrap(HELP_CLOSE, width)
    return lines


HELP_LINES = help_lines(120)


def version_label(width):
    """'v1.8.1' centered in `width` cells so it sits under the middle of the mark; with an odd
    spare cell the extra space goes on the left, matching the mark's center column. A version too
    long to fit is cut from the left."""
    label = "v" + __version__
    if len(label) > width:
        return "…" + label[-(width - 1):]
    left = (width - len(label) + 1) // 2
    return (" " * left + label).ljust(width)


TODO_GROUP_NOTE = {
    "time": "  ·  grouped by day (G: project folder, then none)",
    "folder": "  ·  grouped by project folder (G: no groups, then by day)",
    "none": "",
}
# ⌃K finds a live session from any tab and ⌃T asks the row's session to review, then jumps. Past this list
# the hint line says `?`, and the help names every key.
HINTS = [("⏎", "jump"), ("⌃K", "find"), ("⌃T", "review"), ("t", "tell"), ("/", "find"), ("␣", "fold"),
         ("z", "fold all"), ("s", "sort"), ("f", "filter"), ("G", "groups"), ("m", "move"),
         ("r", "refresh"), ("?", "help"), ("q", "quit"), ("⌃⇧F", "hide")]
CORE_HINTS = ("⏎", "␣", "?", "q")
DROP_ORDER = ("⌃⇧F", "r", "G", "z", "s", "m", "⌃T", "⌃K", "f", "t")
# Needs you and Your to-dos carry items that can be converted with v.
TODO_HINTS = HINTS[:4] + [("S", "snooze"), ("x", "done"), ("v", "convert")] + HINTS[4:]
TODO_DROP = ("⌃⇧F", "r", "G", "m", "z", "s", "␣", "v", "S", "x", "⌃T", "⌃K", "t")
NEEDS_HINTS = [(key, "filter Needs" if key == "f" else label) for key, label in TODO_HINTS]
NEEDS_DROP = TODO_DROP + ("f",)
# While something is held, `u` (show held items) joins the hints so the key stays visible when the held
# note does not fit. It drops after the secondary hints (Space, S, x) and before ⌃T, ⌃K, t and `?`.
TODO_HINTS_HELD = TODO_HINTS[:7] + [("u", "held")] + TODO_HINTS[7:]
TODO_DROP_HELD = ("⌃⇧F", "r", "G", "m", "z", "s", "␣", "v", "S", "x", "u", "⌃T", "⌃K", "t")
NEEDS_HINTS_HELD = TODO_HINTS_HELD
NEEDS_DROP_HELD = TODO_DROP_HELD + ("f",)
RESUME_HINTS = [("⏎", "resume here"), ("o", "new window"), ("/", "find"), ("⌃K", "find"), ("f", "filter"),
                ("p", "park"), ("u", "unpark"), ("H", "hide"), ("U", "hidden"),
                ("i", "details"), ("␣", "fold"), ("z", "fold all"), ("s", "sort"), ("?", "help"), ("q", "quit"),
                ("⌃⇧F", "hide")]
HOTKEY_RESUME_HINTS = [("⏎", "new window")] + RESUME_HINTS[2:]
RESUME_DROP = ("⌃⇧F", "s", "z", "␣", "u", "i", "p", "H", "U", "⌃K", "o")
INDEX_HINTS = [("⏎", "go to owner"), ("y", "copy"), ("⌃K", "find"), ("f", "filter"), ("␣", "details"), ("z", "fold all"),
               ("s", "sort"), ("?", "help"), ("q", "quit"), ("⌃⇧F", "hide")]
INDEX_DROP = ("⌃⇧F", "s", "z", "␣", "⌃K", "y")
SETTINGS_HINTS = [("⏎", "edit"), ("r", "reset"), ("R", "reset all"), ("p", "preview"), ("⌃K", "find"), ("f", "filter"), ("?", "help"),
                  ("q", "quit"), ("⌃⇧F", "hide")]
SETTINGS_DROP = ("⌃⇧F", "⌃K", "R", "p")


def footer_text(width, show_move, hints=HINTS, drop_order=DROP_ORDER):
    """The key-hint line: whole hints only, least important dropped first, never wrapped."""
    keep = [h for h in hints if h[0] != "m" or show_move]
    drop = [k for k in drop_order]

    def render(hints):
        return "  ".join("%s %s" % h for h in hints)
    while cell_len(render(keep)) > width and drop:
        gone = drop.pop(0)
        keep = [h for h in keep if h[0] != gone]
    return Text(render(keep), style="dim", no_wrap=True, overflow="ellipsis")


class Snapshot:
    """One collection: the view, counts, header, groups and the data the jump needs."""

    def __init__(self, sections, stale, now, warnings, horizon, jump=None, groups=None, cfg_warning=None,
                 prune_plan=None, held=None, indexes=None, watch_rows=None, persona_health=None, look_ahead=None):
        self.now = now
        self.watches = list(watch_rows or [])
        self.persona_health = persona_health or {}
        self.indexes = indexes if indexes is not None else index_health.Result()
        self.held = held or {}
        self.prune_plan = prune_plan or prune.Plan({}, now, config.default_prune())
        self.stale = stale
        self.sections, self.horizon, self.look_ahead = sections, horizon, look_ahead
        self.base_warnings = list(warnings)
        self.jump = jump or {"ttys": {}, "iterm": None, "err": "not read"}
        self.groups = groups if groups is not None else config.Groups()
        self.cfg_warning = cfg_warning
        self.derive(None)

    def derive(self, holds):
        """Build the view, counts, header and lookups, hiding what `holds` (holds.Holds) snoozed or marked
        done. The board calls this again whenever a hold changes, so every number follows the rows."""
        now, stale = self.now, self.stale
        self.holds = holds
        self.view = data.build_view(self.sections, now, self.horizon, stale, holds, self.look_ahead)
        self.persona_flags = []
        for x in self.view["rows"]:
            check = views.session_persona(x["r"], self.persona_health, now)
            x["persona_health"] = check
            if (x["r"]["live"] and check
                    and (check["problem"] or check["bad_record"] or check["failed"]
                         or check["late_cadence"] is not None)):
                self.persona_flags.append(x)
        self.counts = views.tab_counts(self.view, stale)
        self.warnings = self.base_warnings + self.view["up_warnings"]
        # By name for what only has a name (Ctrl-K's list, the session picker, a record with no ID);
        # by session ID for a board row, since two sessions can share a name.
        self.records, self.helpers, self.by_sid, self.helpers_by_sid = {}, {}, {}, {}
        self.gone = {x["name"]: x["r"] for x in self.view["for_you"] if x.get("gone")}
        self.gone_by_sid = {x["r"]["sessionId"]: x["r"] for x in self.view["for_you"]
                            if x.get("gone") and x["r"].get("sessionId")}
        for x in self.view["rows"]:
            self.records.setdefault(x["name"], x["r"])
            if x["r"].get("sessionId"):
                self.by_sid[x["r"]["sessionId"]] = x["r"]
            for c in x["r"]["children"]:
                self.helpers.setdefault(data.clean(c["name"]), c)
                if c.get("sessionId"):
                    self.helpers_by_sid[c["sessionId"]] = c
        for r in list(self.view["orphans"]) + list(stale):
            self.helpers.setdefault(data.clean(r["name"]), r)
            if r.get("sessionId"):
                self.helpers_by_sid.setdefault(r["sessionId"], r)
        # Every record the board was built from, by its own session ID: sessions, helpers, running or not.
        # A send finds its target here and nowhere else (send_target). The maps above are for jumping: by
        # name the first of two wins, and a helper falls back to its parent.
        self.send_records = {}
        for rows in list(self.sections.values()) + [stale]:
            for row in rows:
                for r in (row, row.get("terminal_record")):
                    if r is None:
                        continue
                    found = self.send_records.setdefault(r.get("sessionId"), [])
                    if not any(r is x for x in found):
                        found.append(r)
        self.grouping = views.Grouping(
            {x["name"]: self.groups.of(x["name"], x["r"]["cwd"], x["r"]["sessionId"]) for x in self.view["rows"]},
            self.groups.names(), fallback=lambda name: self.groups.of(
                name, (self.gone.get(name) or {}).get("cwd"), (self.gone.get(name) or {}).get("sessionId")))
        bad = len(index_health.problem_rows(self.indexes.rows, now))
        header_args = dict(index_problems=bad, watch_flags=len(self.watches), persona_flags=len(self.persona_flags),
                           persona_failed=any(check["problem"] or check["bad_record"] or check["failed"]
                                              for check in (x["persona_health"] for x in self.persona_flags)))
        self.header = views.header_text(self.view, self.counts, now, self.warnings, **header_args)
        self.header_mid = views.header_text(self.view, self.counts, now, self.warnings, stamp=False, **header_args)
        self.header_short = views.header_text(self.view, self.counts, now, self.warnings, short=True, **header_args)

    def _tty(self, rec, name):
        """(tty, None) when the record has an iTerm2 tab, else (None, reason)."""
        return data.terminal_target(rec, self.jump, name)

    def held_target(self, sid, name):
        """(tty, None) for a running session on the Resume tab, by ID since names can repeat."""
        return self._tty(self.held.get(sid), name)

    def record_for(self, sid, name):
        """The record of a row's own session: by its session ID when the row has one, never then by
        name, which another session can share; by name only for a row with no ID."""
        if sid:
            return self.by_sid.get(sid) or self.gone_by_sid.get(sid)
        return self.records.get(name) or self.gone.get(name)

    def send_target(self, sid, name, running=True):
        """(tty, None, record) for the one running session whose own ID is `sid`, else (None, reason, None).

        `t` types where this points, so it is not target(): it goes by one session ID and nothing else.
        There is no lookup by name, so a session that is not running refuses even when a running one has
        its name; no parent, so a helper resolves to its own tab or refuses; and no ID means no target.
        `name` and `running` are what the row said (views.Node.tell): the name words a refusal, and a row
        drawn as not running refuses whatever the records say."""
        name = name or "an unnamed session"
        if not running:
            return None, "%s is not running" % name, None
        if not isinstance(sid, str) or not sid:
            return None, "cannot tell which session this row is", None
        found = self.send_records.get(sid, [])
        if not found:
            return None, "%s is not running" % name, None
        if len(found) != 1:
            return None, "cannot tell which session this row is", None
        rec = found[0]
        shown = data.clean(rec["name"]) or "an unnamed session"
        tty, reason = self._tty(rec, shown)
        return (tty, None, rec) if tty is not None else (None, reason, None)

    def send_choices(self, node):
        """What `t` on a row would do, from the row's `tell` alone: one {"sid", "name", "tty", "rec",
        "reason"} per session its data names. tty and rec are None when that session cannot be typed
        into, and reason says why. An empty list is a row about no session."""
        out = []
        for sid, name, running in dict.fromkeys(node.tell):
            tty, reason, rec = self.send_target(sid, name, running)
            shown = data.clean(rec["name"]) if rec is not None else name
            out.append({"sid": sid, "name": shown or "an unnamed session", "tty": tty, "rec": rec, "reason": reason})
        return out

    def question_text(self, question):
        """The wording a running session's row lists for that question (a views.Node.question), else None."""
        for x in self.view["rows"]:
            if question in x["q_keys"]:
                return x["qs"][x["q_keys"].index(question)][0]
        return None

    def asks(self, question):
        """True while a running session's row still lists that question (a views.Node.question)."""
        return self.question_text(question) is not None

    def target(self, session, helper=None, sid=None, helper_sid=None):
        """(tty, None, name raised) or (None, reason, None). A helper's own tab comes first,
        then its parent session's. A row passes the session IDs it carries, and those decide."""
        if helper:
            rec = self.helpers_by_sid.get(helper_sid) if helper_sid else self.helpers.get(helper)
            tty, reason = self._tty(rec, helper)
            if tty is not None:
                return tty, None, helper
            if not session:
                return None, reason, None
        rec = self.by_sid.get(sid) if sid else self.records.get(session)
        tty, reason = self._tty(rec, session)
        return (tty, None, session) if tty is not None else (None, reason, None)


def find_entries(snap):
    """The live top-level sessions as the finder lists them; [] before the first snapshot."""
    if snap is None:
        return []
    out = []
    counts = views.session_counts(snap.view, snap.now)
    for x in snap.view["rows"]:
        if data.is_headless(x["r"].get("entrypoint")) and not x["r"].get("terminal_pid"):
            continue
        name = x["name"]
        tty, reason, _ = snap.target(name, sid=x["r"].get("sessionId"))
        if tty is None:
            status = "not in iTerm"
        elif x["qs"]:
            status = "%d question%s" % (len(x["qs"]), "" if len(x["qs"]) == 1 else "s")
        elif x["stuck"] is not None or x["helper_stuck"]:
            status = "needs you"
        elif x["working"]:
            status = "working"
        else:
            status = "idle"
        out.append({"name": name, "persona": x["persona"], "group": snap.grouping.of(name),
                    "status": status, "updated": x["updated"], "sid": x["r"].get("sessionId"),
                    "counts": views.count_forms(counts[data.ident(x["r"])])})
    return out


def review_send(snap, paths, sid, name, tty, expected_state=None):
    """Type the review message into the prompt of the session whose ID is `sid`, by the path `t` uses
    (Snapshot.send_target, then send.deliver, which refuses what `t` refuses). Blocks: run it off the
    event loop. Returns (sent, note, warning): the note is what the person should be told about the send,
    and the warning (None when there is none) is the part of it that says the setting was not used."""
    text, warning = send.review_message()
    target, reason, rec = snap.send_target(sid, name)
    if target != tty:
        reason = reason or "%s is no longer on that terminal" % name
        sent, why = False, reason
    else:
        options = {"expected_state": expected_state} if expected_state is not None else {}
        if rec.get("terminal_pid") is not None:
            options.update(terminal_pid=rec["terminal_pid"], job_id=rec["job_id"])
        sent, why = send.deliver(data.clean(rec["name"]) or name, rec["pid"], sid, tty, text, paths, **options)
    note = "review request sent" if sent else "review request not sent: %s" % why
    return sent, note + ("; %s" % warning if warning else ""), warning


def unreachable(reason):
    return "could not reach iTerm2: %s" % reason


def gather(paths, window_s, horizon):
    """Collect everything one refresh needs; runs in a worker thread."""
    sections, stale, now, warnings, records = data.collect_full(window_s, True, paths)
    groups, cfg_warning = config.load_groups()
    prune_settings, prune_warning = config.load_prune()
    warnings += [prune_warning] if prune_warning else []
    plan = prune.make_plan(paths, now, records, prune_settings)
    return Snapshot(sections, stale, now, warnings, horizon, iterm.jump_context(use_cache=True), groups, cfg_warning, plan,
                    resume.held_map(records), index_health.load(), watches.board_rows(now), persona.board_health(now),
                    look_ahead=settings.look_ahead_days())


class FoldList(ScrollView, can_focus=True):
    """A scrolling list of folding nodes with a cursor. State is keyed by node key, not by row."""

    DEFAULT_CSS = """
    FoldList { scrollbar-gutter: stable; scrollbar-size-vertical: 1; height: 1fr; }
    """

    def __init__(self, empty, **kw):
        super().__init__(**kw)
        self.empty = empty
        self.nodes = []
        self.overrides = {}        # key -> bool, the user's own open/closed choices
        self.cursor = None         # key of the highlighted node
        # True from the moment the list itself moves the cursor, because the highlighted row went away in
        # a refresh or was folded out of sight, until the user moves it: the row now highlighted is not
        # one the user picked.
        self.displaced = False
        self.loaded = False
        self._order = []           # visible cursor keys, top to bottom
        self._by_key = {}
        self._spans = {}           # key -> (first line, last line)
        self._glyph_x = {}
        self._strips = []
        self._width = 0
        self.on_fold = None        # called after the user opens or closes something
        self.on_move = None        # called whenever the cursor or the rows change

    # ---- model

    def is_open(self, node):
        return self.overrides.get(node.key, node.start_open) if node.expandable else False

    def set_nodes(self, nodes):
        old_order, old_cursor = list(self._order), self.cursor
        anchor = None
        if old_cursor in self._spans:
            anchor = self._spans[old_cursor][0] - int(self.scroll_y)
        self.nodes, self.loaded = nodes, True
        self._layout()
        if old_cursor not in self._by_key:
            self.cursor = self._neighbour(old_order, old_cursor)
            self._layout()
            anchor = None
        if anchor is not None and self.cursor in self._spans:
            self.scroll_to(y=max(self._spans[self.cursor][0] - anchor, 0), animate=False, immediate=True)
        self._repaint()

    def _neighbour(self, old_order, old_cursor):
        if old_cursor in old_order:
            i = old_order.index(old_cursor)
            for k in old_order[i + 1:] + old_order[:i][::-1]:
                if k in self._by_key:
                    return k
        return self._order[0] if self._order else None

    def _layout(self):
        """Flatten the open nodes into lines at the current width."""
        width = max(self._width, 20)
        console = self.app.console
        self._order, self._by_key, self._spans, lines = [], {}, {}, []
        self._glyph_x = {}          # line index -> column of its fold arrow

        def wrap(label, text, indent, hang=0):
            pad = Text(" " * indent) + label
            room = max(width - pad.cell_len - hang, 8)
            out = []
            for i, part in enumerate(text.wrap(console, room, overflow="fold")):
                lead = pad if i == 0 else Text(" " * (pad.cell_len + hang))
                out.append(lead + part)
            return out or [pad]

        def walk(node, depth):
            self._by_key[node.key] = node
            glyph = (OPEN if self.is_open(node) else SHUT) if node.expandable else " "
            first = len(lines)
            if not self.is_open(node) and node.head_shut is not None:
                head = node.head_shut
            elif node.head_forms:
                room = width - depth * 2 - 2 - node.hang
                head = next((f for f in node.head_forms if f.cell_len <= room), node.head_forms[-1])
            else:
                head = node.head
            if node.expandable:
                self._glyph_x[len(lines)] = depth * 2
            for ln in wrap(Text(glyph + " "), head, depth * 2, node.hang):
                lines.append((node.key, ln))
            self._order.append(node.key)
            if self.is_open(node):
                for label, text in node.body:
                    for ln in wrap(label, text, depth * 2 + 2):
                        lines.append((None, ln))
                for child in node.children:
                    walk(child, depth + 1)
            self._spans[node.key] = (first, first + sum(
                1 for k, _ in lines[first:] if k == node.key) - 1)

        for node in self.nodes:
            walk(node, 0)
        if not lines:
            lines.append((None, Text(self.empty if self.loaded else "Loading…", style="dim")))
        if self.cursor not in self._by_key:
            self.displaced = self.cursor is not None
            self.cursor = self._order[0] if self._order else None
        self._lines = lines
        self.virtual_size = Size(width, len(lines))

    def _repaint(self):
        strips = []
        width = max(self._width, 20)
        for key, line in self._lines:
            segs = list(line.render(self.app.console))
            strip = Strip(segs).adjust_cell_length(width)
            if key is not None and key == self.cursor:
                strip = strip.apply_style(self.app.console.get_style(CURSOR))
            strips.append(strip)
        self._strips = strips
        self.refresh()
        if self.on_move:
            self.on_move()

    def render_line(self, y):
        i = int(self.scroll_offset.y) + y
        if 0 <= i < len(self._strips):
            return self._strips[i].crop(int(self.scroll_offset.x), int(self.scroll_offset.x) + self.size.width)
        return Strip.blank(self.size.width)

    def on_resize(self, event):
        width = self.scrollable_content_region.width or event.size.width
        if width != self._width:
            self._width = width
            if self.loaded:
                self._layout()
                self._repaint()

    # ---- cursor and folding

    def _reveal(self):
        if self.cursor not in self._spans:
            return
        a, b = self._spans[self.cursor]
        top, height = int(self.scroll_y), max(self.size.height, 1)
        if a < top:
            self.scroll_to(y=a, animate=False, immediate=True)
        elif b >= top + height:
            self.scroll_to(y=b - height + 1, animate=False, immediate=True)

    def move_to(self, key):
        """Reveal a folded row before selecting it so actions target the requested row."""
        if key is None:
            return False

        def path(nodes, trail):
            for node in nodes:
                if node.key == key:
                    return trail
                found = path(node.children, trail + [node.key])
                if found is not None:
                    return found
            return None

        if key not in self._by_key:
            trail = path(self.nodes, [])
            if trail is None:
                return False
            for parent in trail:
                self.set_open(parent, True)
        self.cursor, self.displaced = key, False
        self._layout()
        self._repaint()
        self._reveal()
        return True

    def move(self, delta):
        if not self._order:
            return
        i = self._order.index(self.cursor) if self.cursor in self._order else 0
        self.move_to(self._order[max(0, min(len(self._order) - 1, i + delta))])

    def page(self, direction):
        if not self._order:
            return
        height = max(self.size.height - 1, 1)
        top = max(0, int(self.scroll_y) + direction * height)
        self.scroll_to(y=top, animate=False, immediate=True)
        keys = [k for k in self._order if self._spans[k][0] >= top] or self._order[-1:]
        self.displaced = False
        self.cursor = keys[0] if direction > 0 else (
            [k for k in self._order if self._spans[k][0] <= top + height][-1:] or keys)[-1]
        self._layout()
        self._repaint()

    def set_open(self, key, value):
        node = self._by_key.get(key)
        if node is not None and node.expandable:
            self.overrides[key] = value
            self._layout()
            self._repaint()
            self._reveal()
            if self.on_fold:
                self.on_fold()

    def set_all(self, value):
        def walk(nodes):
            for n in nodes:
                if n.expandable:
                    self.overrides[n.key] = value
                walk(n.children)
        walk(self.nodes)
        self._layout()
        self._repaint()
        self._reveal()
        if self.on_fold:
            self.on_fold()

    def toggle_all(self):
        """Open everything, or close everything once nothing is left closed."""
        def closed(nodes):
            return any((n.expandable and not self.is_open(n)) or closed(n.children) for n in nodes)
        self.set_all(closed(self.nodes))

    def toggle(self):
        node = self._by_key.get(self.cursor)
        if node is not None and node.expandable:
            self.set_open(self.cursor, not self.is_open(node))

    def current(self):
        return self._by_key.get(self.cursor)

    # A focused ScrollView binds the arrows, PgUp/PgDn, Home and End to scrolling and, once the rows
    # overflow the pane, handles them before the app's bindings run. Route them to the cursor so the
    # view only scrolls to keep the cursor visible.
    def action_scroll_up(self):
        self.move(-1)

    def action_scroll_down(self):
        self.move(1)

    def action_page_up(self):
        self.page(-1)

    def action_page_down(self):
        self.page(1)

    def action_scroll_home(self):
        self.move_to(self._order[0] if self._order else None)

    def action_scroll_end(self):
        self.move_to(self._order[-1] if self._order else None)

    def on_click(self, event: events.Click):
        """A click selects the row; a click on its fold arrow folds it; a double click does what Enter does
        (a section header folds, a session row jumps)."""
        i = int(self.scroll_offset.y) + event.y
        if not 0 <= i < len(self._lines):
            return
        key = self._lines[i][0]
        if key is None:
            return
        self.move_to(key)
        gx = self._glyph_x.get(i)
        if gx is not None and gx <= event.x + int(self.scroll_offset.x) <= gx + 1:
            self.toggle()
        elif event.chain >= 2:
            self.app.action_enter()

    def visible_text(self):
        """Plain text of every line, for tests and captures."""
        return "\n".join(line.plain.rstrip() for _, line in self._lines)


class TabBar(Static):
    DEFAULT_CSS = "TabBar { height: 1; }"

    def __init__(self, **kw):
        super().__init__(**kw)
        self.counts = [0] * len(views.TAB_TITLES)
        self.compact = False
        self.plain = ""
        self.active = 0
        self._spans = []

    def update_tabs(self, counts, active, width=None):
        self.active, self.counts = active, list(counts)
        width = (width or self.size.width or 80) - 2
        for titles, self.compact in ((views.TAB_TITLES, False), (views.SHORT_TITLES, False),
                                     (views.SHORT_TITLES, True), (views.SHORTER_TITLES, True),
                                     (views.TINY_TITLES, True)):
            for gap in (4, 2):
                if self._fits(titles, gap, width):
                    return self._paint(titles, gap)
        self._paint(views.TINY_TITLES, 2)

    def _label(self, titles, i):
        if self.counts[i] is None:          # a tab with nothing to count, such as Settings
            return "%d %s" % (i + 1, titles[i])
        return ("%d %s %d" if self.compact else "%d %s · %d") % (i + 1, titles[i], self.counts[i])

    def _fits(self, titles, gap, width):
        return sum(len(self._label(titles, i)) + gap for i in range(len(titles))) + 2 <= width

    def _paint(self, titles, gap):
        text = Text(no_wrap=True, overflow="ellipsis")
        self._spans = []
        pad = " " * (gap // 2 - 1)
        for i in range(len(titles)):
            label = self._label(titles, i)
            start = text.cell_len
            if i == self.active:
                text.append("[%s%s%s]" % (pad, label, pad), style="bold reverse")
            else:
                text.append(" %s%s%s " % (pad, label, pad), style="dim" if self.counts[i] == 0 else "")
            self._spans.append((start, text.cell_len))
        self.plain = text.plain
        self.update(text)

    def on_resize(self, event):
        self.update_tabs(self.counts, self.active, event.size.width)

    def on_click(self, event: events.Click):
        for i, (a, b) in enumerate(self._spans):
            if a <= event.x < b:
                self.app.show_tab(i)
                return


class HelpScreen(ModalScreen):
    """The key list, wrapped to the terminal and scrollable, so every line is reachable at 80x24."""

    DEFAULT_CSS = """
    HelpScreen { align: center middle; }
    HelpScreen #helpbox { width: 100%; max-width: 110; height: 100%; padding: 0 1; }
    HelpScreen #helptext { width: 100%; }
    """
    BINDINGS = [
        Binding("escape,q,question_mark", "close", show=False),
        Binding("down,j", "scroll(1)", show=False),
        Binding("up,k", "scroll(-1)", show=False),
        Binding("pagedown,space", "page(1)", show=False),
        Binding("pageup", "page(-1)", show=False),
        Binding("home", "edge(0)", show=False),
        Binding("end", "edge(1)", show=False),
    ]

    def __init__(self):
        super().__init__()
        self.lines = []

    def compose(self):
        with VerticalScroll(id="helpbox"):
            yield Static("", id="helptext")

    def on_mount(self):
        self.query_one("#helpbox").focus()
        self.fill()

    def on_resize(self, event):
        self.fill()

    def fill(self):
        width = max(self.size.width - 4, 20)
        self.lines = help_lines(min(width, 106))
        self.query_one("#helptext", Static).update(Text("\n".join(self.lines), no_wrap=True))

    def action_close(self):
        self.dismiss()

    def action_scroll(self, d):
        self.query_one("#helpbox").scroll_relative(y=d, animate=False)

    def action_page(self, d):
        box = self.query_one("#helpbox")
        box.scroll_relative(y=d * max(box.size.height - 1, 1), animate=False)

    def action_edge(self, which):
        box = self.query_one("#helpbox")
        box.scroll_to(y=box.max_scroll_y if which else 0, animate=False)

    def on_click(self, event):
        self.dismiss()


class DetailScreen(ModalScreen):
    """The lines a Resume row leaves out: session ID, full folder, transcript path."""

    DEFAULT_CSS = """
    DetailScreen { align: center middle; }
    DetailScreen #detail { width: 100%; max-width: 110; height: auto; max-height: 100%;
                           border: round $primary; padding: 0 1; background: $surface; }
    """
    BINDINGS = [Binding("escape,q,i,enter,space", "close", show=False)]

    def __init__(self, text):
        super().__init__()
        self.text = text

    def compose(self):
        with Vertical(id="detail"):
            yield Static(self.text, id="detailtext")
            yield Static(Text("Esc closes", style="dim"))

    def action_close(self):
        self.dismiss()


class CalendarDays(Static):
    """The month's Monday-first weeks, with four cells per day for click targeting."""

    can_focus = True

    def show_month(self, month, first, selected, due):
        weeks = calendar.Calendar(firstweekday=0).monthdatescalendar(month.year, month.month)
        self.days = []
        lines = Text()
        for week in weeks:
            cells = []
            for day in week:
                in_month = day.month == month.month
                cells.append(day if in_month else None)
                label = ("%2d%s " % (day.day, "*" if day == due else " ")) if in_month else "    "
                style = "reverse" if day == selected else "dim" if day < first else ""
                lines.append(label, style=style)
            self.days.append(cells)
            lines.append("\n")
        self.update(lines)

    def on_click(self, event):
        row, col = event.y, event.x // 4
        if 0 <= row < len(self.days) and 0 <= col < 7:
            self.screen.calendar_pick(self.days[row][col])


class SnoozeScreen(ModalScreen):
    """Pick a future local day; dismiss with its start epoch, or None."""

    DEFAULT_CSS = """
    SnoozeScreen { align: center middle; }
    SnoozeScreen #picker { width: 60; max-width: 95%; height: auto; max-height: 100%;
                           border: round $primary; padding: 0 1; background: $surface; }
    SnoozeScreen OptionList { height: auto; max-height: 9; border: none; padding: 0; }
    SnoozeScreen #calendar, SnoozeScreen #typed { height: auto; }
    SnoozeScreen #month, SnoozeScreen #weekdays, SnoozeScreen #days { width: 28; }
    SnoozeScreen #days { height: 6; }
    """
    BINDINGS = [Binding("escape", "cancel", show=False)]

    def __init__(self, what, now, due=None, clock=None, title="Snooze", allow_today=False):
        super().__init__()
        self.what, self.now, self.due = what, now, due
        self.title, self.allow_today = title, allow_today
        self.clock = clock or time.time
        self.today = datetime.fromtimestamp(now, holds.LOCAL_TZ).date()
        self.selected = self.earliest()
        self.month = self.selected.replace(day=1)
        self.mode = "list"
        self.options = self._options()
        self.preview_day = None

    def earliest(self):
        """The first day the picker accepts: tomorrow for a snooze, today for a due date."""
        return self.today + timedelta(days=0 if self.allow_today else 1)

    def choose(self):
        return "Choose today or a later date" if self.allow_today else "Choose a date after today"

    def _options(self):
        today = (("0", "today", 0),) if self.allow_today else ()
        presets = today + (("1", "tomorrow", 1), ("2", "in 2 days", 2),
                           ("3", "in 3 days", 3), ("w", "in 1 week", 7))
        return tuple((key, label, self.today + timedelta(days=days)) for key, label, days in presets) + (
            ("m", "next Monday", holds.next_monday(self.now)),)

    def _choice_options(self):
        return [Option(Text("%s  %s · %s" % (key, label, d.strftime("%a %b %-d"))), id=key)
                for key, label, d in self.options] + [Option("c  pick on a calendar…", id="calendar"),
                                                      Option("d  type a date…", id="typed")]

    def compose(self):
        with VerticalScroll(id="picker"):
            yield Static(Text("%s: %s" % (self.title, self.what), style="bold", no_wrap=True, overflow="ellipsis"))
            yield OptionList(*self._choice_options(), id="choices")
            with Vertical(id="calendar"):
                yield Static("", id="month")
                yield Static("".join(" %s  " % day for day in "MTWTFSS"), id="weekdays")
                yield CalendarDays(id="days")
                yield Static("←/→ day  ↑/↓ week  PgUp/PgDn month", id="calendar_help")
                yield Static("t tomorrow  Enter pick  Esc list", id="calendar_close")
            with Vertical(id="typed"):
                examples = ("today, " if self.allow_today else "") + "tomorrow, YYYY-MM-DD, YYYYMMDD, 3d, fri"
                yield Input(placeholder=examples, id="when")
                yield Static("", id="problem")
            yield Static("", id="notice")

    def on_mount(self):
        self.query_one("#picker").can_focus = False
        self.query_one("#typed").display = False
        self.query_one("#calendar").display = False
        self.query_one("#notice").display = False
        self.query_one("#choices", OptionList).focus()
        self.set_interval(1, self._sync_day)

    def on_option_list_option_selected(self, event):
        event.stop()
        self._sync_day()
        if event.option.id == "typed":
            self.open_typed()
        elif event.option.id == "calendar":
            self.open_calendar()
        else:
            self.pick(next(day for key, _label, day in self.options if key == event.option.id))

    def on_key(self, event):
        if self.mode == "typed" and event.key == "enter":
            # Input.Submitted compares the visible preview with the date at submission.
            return
        self._sync_day()
        if self.mode == "list" and event.key in {key for key, _label, _day in self.options}:
            self.pick(next(day for key, _label, day in self.options if key == event.key))
            event.stop()
        elif self.mode == "list" and event.key == "d":
            self.open_typed()
            event.stop()
        elif self.mode == "list" and event.key == "c":
            self.open_calendar()
            event.stop()
        elif self.mode == "calendar":
            moves = {"left": -1, "right": 1, "up": -7, "down": 7}
            if event.key in moves:
                self.selected = max(self.earliest(), self.selected + timedelta(days=moves[event.key]))
            elif event.key in ("pageup", "pagedown"):
                delta = -1 if event.key == "pageup" else 1
                year, month = divmod(self.selected.year * 12 + self.selected.month - 1 + delta, 12)
                self.selected = max(self.earliest(), date(
                    year, month + 1, min(self.selected.day, calendar.monthrange(year, month + 1)[1])))
            elif event.key == "t":
                self.selected = self.today + timedelta(days=1)
            elif event.key == "enter":
                self.pick(self.selected)
            else:
                return
            self.month = self.selected.replace(day=1)
            self.draw_calendar()
            event.stop()

    def open_typed(self):
        self.mode = "typed"
        self.query_one("#choices").display = False
        self.query_one("#typed").display = True
        box = self.query_one("#when", Input)
        box.focus()
        self._preview(box.value)

    def open_calendar(self):
        self.mode = "calendar"
        self.query_one("#choices").display = False
        self.query_one("#typed").display = False
        self.query_one("#calendar").display = True
        self.draw_calendar()
        days = self.query_one("#days")
        days.focus()
        days.scroll_visible()

    def draw_calendar(self):
        self.query_one("#month", Static).update(self.month.strftime("%B %Y"))
        self.query_one("#days", CalendarDays).show_month(self.month, self.earliest(), self.selected, self.due)
        self.query_one("#days").scroll_visible()

    def calendar_pick(self, day):
        if day is not None:
            self._sync_day()
            self.pick(day)

    def _sync_day(self):
        """Refresh idle previews and resolve shortcuts against the day of the actual selection."""
        now = self.clock()
        today = datetime.fromtimestamp(now, holds.LOCAL_TZ).date()
        if today == self.today:
            return
        self.now, self.today = now, today
        self.options = self._options()
        choices = self.query_one("#choices", OptionList)
        highlighted = choices.highlighted
        choices.clear_options()
        choices.add_options(self._choice_options())
        choices.highlighted = highlighted
        self.selected = max(self.selected, self.earliest())
        self.month = self.selected.replace(day=1)
        self.query_one("#notice").display = False
        if self.mode == "calendar":
            self.draw_calendar()
        elif self.mode == "typed":
            self._preview(self.query_one("#when", Input).value)

    def pick(self, day):
        if day < self.earliest():
            self.query_one("#notice", Static).update(self.choose() + ".")
            self.query_one("#notice").display = True
            return
        self.dismiss(holds.day_start(day))

    def on_input_changed(self, event):
        self._sync_day()
        self._preview(event.value)

    def _preview(self, value):
        try:
            day = holds.parse_picker_date(value, self.now, allow_today=self.allow_today)
            message = Text("→ " + day.strftime("%a %b %-d" + (" %Y" if day.year != self.today.year else "")))
        except ValueError as exc:
            day = None
            message = Text(str(exc), style="bold")
        self.preview_day = day
        self.query_one("#notice").display = False
        self.query_one("#problem", Static).update(message)
        return day

    def on_input_submitted(self, event):
        event.stop()
        shown = self.preview_day
        self._sync_day()
        day = self._preview(event.value)
        if day is not None and day != shown:
            self.query_one("#notice", Static).update("Date changed. Check the preview and press Enter again.")
            self.query_one("#notice").display = True
        elif day is not None:
            self.pick(day)

    def action_cancel(self):
        if self.mode in ("calendar", "typed"):
            self.mode = "list"
            self.query_one("#calendar").display = False
            self.query_one("#typed").display = False
            self.query_one("#choices").display = True
            self.query_one("#problem", Static).update("")
            self.query_one("#notice").display = False
            self.query_one("#choices").focus()
        else:
            self.dismiss(None)


class PruneScreen(ModalScreen):
    """The status files a prune would move aside, and the ones it keeps. Unnamed sessions only, until
    n includes the sessions the user named."""

    DEFAULT_CSS = """
    PruneScreen { align: center middle; }
    PruneScreen VerticalScroll { width: 90%; max-width: 110; height: auto; max-height: 85%;
        border: round $accent; padding: 0 1; background: $surface; }
    """
    BINDINGS = [
        Binding("y", "confirm", show=False),
        Binding("n", "toggle_named", show=False),
        Binding("escape", "cancel", show=False),
    ]

    def __init__(self, plan):
        super().__init__()
        self.base = plan
        self.plan = plan

    def body(self):
        plan = self.plan
        t = Text(no_wrap=True, overflow="ellipsis")
        t.append("Prune status files · %d ready · %s\n" % (
            len(plan.candidates), "named sessions included" if plan.include_named else "unnamed sessions only"),
            style="bold")
        t.append("Moved to .pruned/, never deleted; a returning session gets its file back.\n", style="dim")
        for c in plan.candidates:
            t.append("\n  %s" % c["name"])
            t.append("  last active %s, %s" % (data.day(c["last"]), prune.why(c)), style="dim")
        if not plan.candidates:
            t.append("\n  nothing to prune")
        if plan.kept_open:
            t.append("\n\nKept: has open items (%d)" % len(plan.kept_open), style="bold")
            for c in plan.kept_open:
                t.append("\n  %s" % c["name"])
                t.append("  " + ", ".join(
                    x for x in (data.plural(c["questions"], "question") if c["questions"] else "",
                                data.plural(c["upcoming"], "upcoming item") if c["upcoming"] else "") if x),
                    style="dim")
        for entries, heading in ((plan.kept_named, "Kept: named session (%d)"),
                                 (plan.kept_unknown, "Kept: could not tell if named (%d)")):
            if entries:
                t.append("\n\n" + heading % len(entries), style="bold")
                for c in entries:
                    t.append("\n  %s" % c["name"])
                    t.append("  last active %s" % data.day(c["last"]), style="dim")
        keys = ["y prune these" if plan.candidates else "", "n %s named sessions" % (
            "leave out" if plan.include_named else "include"), "Esc cancel" if plan.candidates else "Esc closes"]
        t.append("\n\n" + ", ".join(k for k in keys if k), style="bold")
        return t

    def compose(self):
        with VerticalScroll():
            yield Static(self.body(), id="prune-body")

    def action_toggle_named(self):
        self.plan = self.plan.include(not self.plan.include_named)
        self.query_one("#prune-body", Static).update(self.body())

    def action_confirm(self):
        self.dismiss(self.plan if self.plan.candidates else None)

    def action_cancel(self):
        self.dismiss(None)


class FindScreen(ModalScreen):
    """Type-ahead jump: filter the live top-level sessions by name and persona."""

    DEFAULT_CSS = """
    FindScreen { align: center top; }
    FindScreen #finder { width: 72; max-width: 96%; height: auto; max-height: 80%; margin-top: 2;
                         border: round $primary; padding: 0 1; background: $surface; }
    FindScreen OptionList { height: auto; max-height: 14; border: none; padding: 0;
                            scrollbar-gutter: stable; scrollbar-size-vertical: 2; }
    FindScreen.-window #finder { width: 100%; max-width: 100%; height: 1fr; max-height: 100%; margin-top: 0; }
    FindScreen.-window OptionList { height: 1fr; max-height: 100%; }
    FindScreen.-window #note { height: 2; }
    """
    # The -window class is the jump window (as small as 80x16): the box fills the terminal, the message
    # row is always reserved, and the list takes the rest, so the list scrolls instead of being clipped
    # by the box, and a message appearing never shrinks the list under its highlighted row.
    BINDINGS = [
        Binding("escape", "cancel", show=False, priority=True),
        Binding("down,ctrl+n", "step(1)", show=False, priority=True),
        Binding("up,ctrl+p", "step(-1)", show=False, priority=True),
        Binding("ctrl+t", "review", show=False, priority=True),
    ]

    PLACEHOLDER = "Jump to session · Ctrl-T review · Enter jump"
    NO_MATCH = "no matching session"
    LOADING = "loading sessions…"

    NOTE_ROWS = 2

    def __init__(self, entries, waiting=False, classes=None):
        super().__init__(classes=classes)
        self.entries = entries
        self.waiting = waiting
        self.shown = []
        self.displaced = False
        self.note_text, self.note_kept = "", False

    def compose(self):
        with Vertical(id="finder"):
            yield Input(placeholder=self.PLACEHOLDER, id="query")
            yield OptionList(id="results")
            yield Static("", id="note")

    def on_mount(self):
        self.query_one("#results", OptionList).can_focus = False
        self.query_one("#note", Static).display = self.has_class("-window")
        self.query_one("#query", Input).focus()
        self.refill("")

    def room(self):
        """Columns a result row can use: the list's own width once laid out, else what the box will give it."""
        results = self.query_one("#results", OptionList)
        width = results.size.width
        if not width:
            box = self.app.size.width
            if not self.has_class("-window"):
                box = min(72, int(box * 0.96))
            width = box - 4  # finder border and padding
        return width - 2 - results.styles.scrollbar_size_vertical

    def on_resize(self, event):
        if self.room() != getattr(self, "drawn", None):
            self.keep_highlight(self.highlighted_entry(), self.query_one("#query", Input).value)
        if self.note_text:
            self.show_note()

    def keep_highlight(self, kept, query):
        self.refill(query)
        if kept is not None:
            key = (kept.get("sid"), kept["name"])
            for i, e in enumerate(self.shown):
                if (e.get("sid"), e["name"]) == key:
                    self.query_one("#results", OptionList).highlighted = i
                    return
            self.displaced = True

    def set_entries(self, entries):
        """New sessions for the open box: keep what has been typed, and the highlighted session while it
        is still listed."""
        kept = self.highlighted_entry()
        self.entries, self.waiting = entries, False
        self.keep_highlight(kept, self.query_one("#query", Input).value)

    def note(self, text, keep=False):
        """A message under the results (the jump window has no status line behind it). A `keep`t note is
        a reason the person has to read: a reload of the sessions leaves it (fade_note), and only the
        next key press or request clears it (clear_note)."""
        self.note_text, self.note_kept = text, keep
        self.show_note()

    def show_note(self):
        """Draw the note in the rows it has, ending in an ellipsis when it needs more than that."""
        box = self.query_one("#note", Static)
        width = box.size.width or max(self.app.size.width - 4, 10)
        text = Text(self.note_text, style="dim")
        lines = text.wrap(self.app.console, width)
        if len(lines) > self.NOTE_ROWS:
            kept = [line.plain.rstrip() for line in lines[:self.NOTE_ROWS - 1]]
            kept.append(lines[self.NOTE_ROWS - 1].plain.rstrip()[:max(width - 1, 1)] + "…")
            text = Text(" ".join(kept), style="dim")
        box.update(text)
        box.display = True

    def clear_note(self):
        self.note_text, self.note_kept = "", False
        box = self.query_one("#note", Static)
        box.update("")
        box.display = self.has_class("-window")

    def fade_note(self):
        """After a reload: drop a passing note (still loading), keep a reason."""
        if not self.note_kept:
            self.clear_note()

    def refill(self, query):
        self.shown = find.rank(query, self.entries)
        lst = self.query_one("#results", OptionList)
        lst.clear_options()
        room = self.room()
        self.drawn = room
        for e in self.shown:
            t = Text(no_wrap=True, overflow="ellipsis")
            t.append(e["name"], style="bold")
            if e["persona"]:
                t.append(" (%s)" % e["persona"])
            group = "  " + e["group"] if e["group"] else ""
            status = "  " + e["status"] if e["status"] else ""
            forms = e.get("counts") or ()
            form = next((f for f in forms if t.cell_len + 2 + f.cell_len + cell_len(group + status) <= room),
                        forms[-1] if forms else None)
            counts_width = 2 + form.cell_len if form is not None else 0
            # The list uses one line with an ellipsis. Keep the counts and status visible when the label is long.
            label_room = room - counts_width - cell_len(status)
            if t.cell_len + cell_len(group) > label_room:
                group = ""
            t.truncate(max(0, label_room - cell_len(group)), overflow="ellipsis")
            if form is not None:
                t.append("  ")
                t.append_text(form)
            t.append(group, style="dim")
            t.append(status, style="italic")
            lst.add_option(Option(t))
        if self.shown:
            lst.highlighted = 0
        else:
            lst.add_option(Option(Text(self.LOADING if self.waiting else self.NO_MATCH, style="dim"), disabled=True))

    def on_input_changed(self, event):
        event.stop()
        self.clear_note()
        self.refill(event.value)
        self.displaced = False      # the user is typing, so the row shown is the one they are looking at

    def on_input_submitted(self, event):
        event.stop()
        self.clear_note()
        chosen = self.highlighted_entry()
        if chosen is not None:
            self.submit(chosen)

    def highlighted_entry(self):
        i = self.query_one("#results", OptionList).highlighted
        return self.shown[i] if self.shown and i is not None and i < len(self.shown) else None

    def submit(self, entry):
        self.app.find_jump(entry["name"], entry.get("sid"))

    def action_review(self):
        """Ctrl-T: send the highlighted session the review message, then jump to it."""
        self.clear_note()
        chosen = self.highlighted_entry()
        if chosen is not None:
            if self.displaced:
                # The refusal puts the row on screen; the next Ctrl-T is the user's answer to it.
                self.displaced = False
                self.review_note("the highlighted row changed; check it, then press Ctrl-T again")
            elif os.environ.get("FLEETWATCH_DEMO"):
                self.review_note("demo: Ctrl-T would send to %s" % chosen["name"])
            else:
                self.app.find_review(chosen["name"], chosen.get("sid"))

    def review_note(self, text):
        if self.has_class("-window"):
            self.note(text, keep=True)
        else:
            self.app.say(text)

    def action_step(self, d):
        self.clear_note()
        lst = self.query_one("#results", OptionList)
        if self.shown:
            lst.highlighted = max(0, min(len(self.shown) - 1, (lst.highlighted or 0) + d))
            self.displaced = False

    def action_cancel(self):
        self.dismiss()


class TabFindScreen(FindScreen):
    """The find box over one tab's rows. Enter closes it and does what Enter does on the chosen row."""

    def __init__(self, entries, noun):
        super().__init__(entries)
        self.PLACEHOLDER = "Find %s: type part of its text, name or group" % noun
        kind = noun.split(" ", 1)[1].split(" on ")[0]
        self.NO_MATCH = "no matching %s" % kind

    def submit(self, entry):
        self.dismiss(entry)

    def action_review(self):
        """Ctrl-T asks a live session to review; these rows are not live sessions."""


class ResumeFindScreen(FindScreen):
    """The find box over the Resume tab: Enter resumes here, Ctrl-O opens a new window."""

    BINDINGS = FindScreen.BINDINGS + [Binding("ctrl+o", "new_window", show=False, priority=True)]

    PLACEHOLDER = "Resume session: type part of a name, persona or folder"

    def submit(self, entry):
        self.app.start_resume(entry["sid"], True)

    def action_review(self):
        """Ctrl-T asks a running session to review; these rows are saved sessions."""

    def action_new_window(self):
        chosen = self.highlighted_entry()
        if chosen is not None:
            self.app.start_resume(chosen["sid"], False)


class ParkScreen(ModalScreen):
    """Ask what a session is waiting on, then park it."""

    DEFAULT_CSS = """
    ParkScreen { align: center middle; }
    ParkScreen #parker { width: 72; max-width: 96%; height: auto; border: round $primary;
                         padding: 0 1; background: $surface; }
    ParkScreen Input { margin-top: 1; }
    """
    BINDINGS = [Binding("escape", "cancel", show=False, priority=True)]

    def __init__(self, session, note):
        super().__init__()
        self.session_name, self.note = session, note

    def compose(self):
        with Vertical(id="parker"):
            yield Static(Text("Park %s" % self.session_name, style="bold", no_wrap=True, overflow="ellipsis"))
            yield Input(value=self.note, placeholder="What is it waiting on?", id="note")
            yield Static(Text("Enter saves, Esc cancels", style="dim"))

    def on_mount(self):
        self.query_one("#note", Input).focus()

    def on_input_submitted(self, event):
        event.stop()
        self.dismiss(event.value)

    def action_cancel(self):
        self.dismiss(None)


class StillRunningScreen(ModalScreen):
    """A running session cannot be resumed; offer the jump instead."""

    DEFAULT_CSS = """
    StillRunningScreen { align: center middle; }
    StillRunningScreen #running { width: 72; max-width: 96%; height: auto; border: round $warning;
                                  padding: 0 1; background: $surface; }
    """
    BINDINGS = [Binding("enter,y", "confirm", show=False), Binding("escape,n", "cancel", show=False)]

    def __init__(self, message, can_jump):
        super().__init__()
        self.message, self.can_jump = message, can_jump

    def compose(self):
        with Vertical(id="running"):
            yield Static(Text(self.message))
            yield Static(Text("Enter jumps to its iTerm tab, Esc stays here" if self.can_jump
                              else "It is not in an iTerm2 tab fleetwatch can jump to. Esc closes", style="bold"))

    def action_confirm(self):
        if self.can_jump:
            self.dismiss(True)

    def action_cancel(self):
        self.dismiss(False)


class ReopenScreen(ModalScreen):
    """Confirm opening an ended session in a new window. Nothing starts without it."""

    DEFAULT_CSS = """
    ReopenScreen { align: center middle; }
    ReopenScreen #reopen { width: 72; max-width: 96%; height: auto; border: round $warning;
                           padding: 0 1; background: $surface; }
    """
    BINDINGS = [Binding("enter,y", "confirm", show=False), Binding("escape,n", "cancel", show=False)]

    def __init__(self, name):
        super().__init__()
        self.session_name = name

    def compose(self):
        with Vertical(id="reopen"):
            yield Static(Text("Reopen %s in a new window?" % self.session_name))
            yield Static(Text("Enter or y reopens it, Esc or n stays here", style="bold"))

    def action_confirm(self):
        self.dismiss(True)

    def action_cancel(self):
        self.dismiss(False)


class NeedsFilterScreen(ModalScreen):
    """Choose a filter for one tab; Escape leaves the current choice in place."""

    DEFAULT_CSS = """
    NeedsFilterScreen { align: center middle; }
    NeedsFilterScreen #picker { width: 60; max-width: 90%; height: auto; max-height: 90%;
                                border: round $primary; padding: 0 1; background: $surface; }
    NeedsFilterScreen OptionList { height: auto; max-height: 10; border: none; padding: 0; }
    """
    BINDINGS = [Binding("escape", "cancel", show=False, priority=True)] + [
        Binding(key, "choose_key('%s')" % key, show=False, priority=True)
        for key in sorted({key for options in views.FILTERS for _label, key, _predicate in options})]

    def __init__(self, counts, current, tab=0):
        super().__init__()
        self.counts, self.current, self.tab = counts, current, tab
        self.options = views.FILTERS[tab]

    def compose(self):
        with Vertical(id="picker"):
            yield Static(Text("Show on " + views.TAB_TITLES[self.tab], style="bold"))
            yield OptionList(*[Option("%s %s (%d)%s" % (key, "blocked (stuck on a prompt)" if label == "blocked"
                                                       else label, self.counts[label],
                                                       " (current)" if label == self.current else ""), id=key)
                               for label, key, _predicate in self.options], id="choices")
            yield Static("A letter or Enter applies, Esc cancels")

    def on_mount(self):
        choices = self.query_one("#choices", OptionList)
        choices.highlighted = [label for label, _key, _predicate in self.options].index(self.current)
        choices.focus()

    def on_option_list_option_selected(self, event):
        event.stop()
        self.dismiss(next(label for label, key, _predicate in self.options if key == event.option.id))

    def action_choose_key(self, key):
        label = next((label for label, letter, _predicate in self.options if letter == key), None)
        if label is not None:
            self.dismiss(label)

    def action_choose(self, label):
        self.dismiss(label)

    def action_cancel(self):
        self.dismiss(None)


class GroupPicker(ModalScreen):
    """Pick a group for one session, or type a new group name."""

    DEFAULT_CSS = """
    GroupPicker { align: center middle; }
    GroupPicker #picker { width: 48; max-width: 90%; height: auto; max-height: 90%;
                          border: round $primary; padding: 0 1; background: $surface; }
    GroupPicker OptionList { height: auto; max-height: 14; border: none; padding: 0; }
    GroupPicker Input { margin-top: 1; }
    """
    BINDINGS = [Binding("escape", "cancel", show=False)]
    NEW = "new-group"

    def __init__(self, session, names, current):
        super().__init__()
        self.session_name, self.names, self.current = session, names, current

    def compose(self):
        with Vertical(id="picker"):
            yield Static(Text("Move %s to" % self.session_name, style="bold", no_wrap=True,
                              overflow="ellipsis"))
            options = [Option(Text(n + ("  (now)" if n == self.current else "")), id="g:%d" % i)
                       for i, n in enumerate(self.names)]
            yield OptionList(*options, Option(Text("New group…", style="italic"), id=self.NEW), id="choices")
            yield Input(placeholder="New group name, then Enter", id="newname")

    def on_mount(self):
        self.query_one("#newname", Input).display = False
        lst = self.query_one("#choices", OptionList)
        if self.current in self.names:
            lst.highlighted = self.names.index(self.current)
        lst.focus()

    def on_option_list_option_selected(self, event):
        event.stop()
        if event.option.id == self.NEW:
            box = self.query_one("#newname", Input)
            box.display = True
            box.focus()
        else:
            self.dismiss(self.names[int(event.option.id.split(":")[1])])

    def on_input_submitted(self, event):
        event.stop()
        name = data.clean(event.value).strip()
        if name:
            self.dismiss(name[:60])

    def action_cancel(self):
        self.dismiss(None)


class SessionPicker(ModalScreen):
    """Pick which of several sessions holding the same item to jump to or message. Returns the option
    index, or None on cancel."""

    DEFAULT_CSS = """
    SessionPicker { align: center middle; }
    SessionPicker #picker { width: 56; max-width: 90%; height: auto; max-height: 90%;
                            border: round $primary; padding: 0 1; background: $surface; }
    SessionPicker OptionList { height: auto; max-height: 14; border: none; padding: 0; }
    """
    BINDINGS = [Binding("escape", "cancel", show=False)]

    def __init__(self, names, title="Go to which session?"):
        super().__init__()
        self.names, self.title_text = names, title

    def compose(self):
        with Vertical(id="picker"):
            yield Static(Text(self.title_text, style="bold", no_wrap=True))
            yield OptionList(*[Option(Text(n, no_wrap=True, overflow="ellipsis")) for n in self.names], id="choices")

    def on_mount(self):
        self.query_one("#choices", OptionList).focus()

    def on_option_list_option_selected(self, event):
        event.stop()
        self.dismiss(event.option_index)

    def action_cancel(self):
        self.dismiss(None)


def send_where(tty, sid, others=()):
    """Where a send would go, for the eye: the terminal and the start of the session ID, as in
    "ttys012 · 3fa9c1d2". The name and folder can be the same for two running sessions; this cannot, since
    the ID is shown far enough to differ from every session in `others`."""
    sid = data.clean(sid)
    n = 8
    while n < len(sid) and any(o != sid and o[:n] == sid[:n] for o in map(data.clean, others)):
        n += 1
    return "%s · %s" % (tty[len("/dev/"):], sid[:n])


class OneLineInput(Input):
    """A box that refuses a paste holding a line break or control character, so nothing is cut or
    changed without saying so: Input's own paste keeps only the first line."""

    def _on_paste(self, event):
        if send.has_break(event.text or ""):
            event.stop()
            event.prevent_default()
            self.screen.problem(send.ONE_LINE)


class SendScreen(ModalScreen):
    """Type one line for a session. `where` (send_where) has a line of its own, never cut, so two sessions
    with one name and folder read differently here. Enter runs `check()`, which returns a reason when the
    row the box was opened on no longer stands, and then `deliver(text) -> (ok, reason)` off the UI
    thread; a refusal shows here and keeps the text. Dismisses True once it was sent."""

    DEFAULT_CSS = """
    SendScreen { align: center middle; }
    SendScreen #sender { width: 76; max-width: 96%; height: auto; border: round $primary;
                         padding: 0 1; background: $surface; }
    SendScreen Input { margin-top: 1; }
    """
    BINDINGS = [Binding("escape", "cancel", show=False, priority=True)]

    def __init__(self, name, where, folder, deliver, about=None, check=None):
        super().__init__()
        self.session_name, self.where, self.folder, self.about = name, where, folder, about
        self.deliver, self.check = deliver, check
        self.sending = False

    def compose(self):
        with Vertical(id="sender"):
            yield Static(Text("Tell %s" % self.session_name, style="bold", no_wrap=True, overflow="ellipsis"),
                         id="to-name")
            yield Static(Text("to %s" % self.where, no_wrap=True, overflow="ellipsis"), id="to-where")
            yield Static(Text(self.folder, style="dim", no_wrap=True, overflow="ellipsis"), id="to-folder")
            if self.about:
                yield Static(Text("re: %s" % self.about, style="dim", no_wrap=True, overflow="ellipsis"),
                             id="to-about")
            yield OneLineInput(placeholder="Message for its Claude Code prompt", id="message")
            yield Static("", id="problem")
            yield Static(Text("Enter sends, Esc cancels. One line, up to %s characters." % format(send.MAX_LEN, ","),
                              style="dim"))

    def on_mount(self):
        self.query_one("#message", Input).focus()

    def problem(self, text):
        self.query_one("#problem", Static).update(Text(text or "", style="bold"))

    def on_input_submitted(self, event):
        event.stop()
        if self.sending:
            return
        text = event.value
        reason = send.check_text(text) or (self.check() if self.check else None)
        if reason:
            self.problem(reason)
            return
        self.sending = True
        self.problem("sending…")
        self.run_worker(lambda: self._deliver(text), thread=True, group="send")

    def _deliver(self, text):
        try:
            ok, reason = self.deliver(text)
        except Exception as exc:
            # The type only: an exception's text can quote the command line, which holds the message.
            ok, reason = False, "could not send (%s)" % type(exc).__name__
        self.app.call_from_thread(self._delivered, ok, reason)

    def _delivered(self, ok, reason):
        self.sending = False
        if ok:
            self.dismiss(True)
            return
        if reason.startswith(send.TYPED):
            # The text is in the session's box already; a second Enter would type it twice.
            self.query_one("#message", Input).value = ""
        self.problem(reason)

    def action_cancel(self):
        if not self.sending:
            self.dismiss(False)


class SettingRefused(Exception):
    """A save the settings editor refused; its text is the reason, shown in the edit box."""


class SettingEditScreen(ModalScreen):
    """Edit one option in a one-line box, prefilled. The value is checked as it is typed and again on
    Enter, and `save(value)` runs only for a valid one; it returns what happened ("saved", "unchanged" or
    "default") or raises SettingRefused, whose reason shows here with the box kept open."""

    DEFAULT_CSS = """
    SettingEditScreen { align: center middle; }
    SettingEditScreen #editor { width: 90; max-width: 96%; height: auto; border: round $primary;
                                padding: 0 1; background: $surface; }
    SettingEditScreen Input { margin-top: 1; }
    """
    BINDINGS = [Binding("escape", "cancel", show=False, priority=True)]

    def __init__(self, opt, value, save):
        super().__init__()
        self.opt, self.value, self.save = opt, value, save

    def compose(self):
        with Vertical(id="editor"):
            yield Static(Text("Edit: %s" % self.opt.label, style="bold", no_wrap=True, overflow="ellipsis"))
            yield Static(Text(self.opt.description, style="dim"))
            yield OneLineInput(value=self.value, id="value")
            yield Static("", id="problem")
            yield Static(Text("Enter saves to settings.toml, Esc cancels. %s." % self.opt.name, style="dim"))

    def on_mount(self):
        self.query_one("#value", Input).focus()

    def problem(self, text):
        self.query_one("#problem", Static).update(Text(text or "", style="bold"))

    def on_input_changed(self, event):
        event.stop()
        self.problem(self.opt.problem(event.value))

    def on_input_submitted(self, event):
        event.stop()
        reason = self.opt.problem(event.value)
        if reason:
            self.problem(reason)
            return
        try:
            result = self.save(event.value)
        except SettingRefused as exc:
            self.problem(str(exc))
            return
        self.dismiss(result)

    def action_cancel(self):
        self.dismiss(None)


class SettingListScreen(ModalScreen):
    """Edit a list option, one entry per line, with a preview of the session names on Your to-dos as the
    entries would trim them. Ctrl-S saves a valid list, Esc cancels. `save(text)` and its results are the
    same as SettingEditScreen's; `names` are the session names to preview."""

    DEFAULT_CSS = """
    SettingListScreen { align: center middle; }
    SettingListScreen #editor { width: 90; max-width: 96%; height: auto; border: round $primary;
                                padding: 0 1; background: $surface; }
    SettingListScreen TextArea { height: 5; margin-top: 1; }
    """
    BINDINGS = [Binding("escape", "cancel", show=False, priority=True),
                Binding("ctrl+s", "save", show=False, priority=True)]

    def __init__(self, opt, text, save, names):
        super().__init__()
        self.opt, self.text, self.save, self.names = opt, text, save, names

    def compose(self):
        with Vertical(id="editor"):
            yield Static(Text("Edit: %s" % self.opt.label, style="bold", no_wrap=True, overflow="ellipsis"))
            yield Static(Text(self.opt.description, style="dim"))
            yield TextArea(self.text, id="words", show_line_numbers=False)
            yield Static("", id="problem")
            yield Static("", id="names")
            yield Static(Text("Ctrl-S saves to settings.toml, Esc cancels. %s." % self.opt.name, style="dim"))

    def on_mount(self):
        self.query_one("#words", TextArea).focus()
        self.refresh_notes()

    def refresh_notes(self):
        text = self.query_one("#words", TextArea).text
        reason = self.opt.problem(text)
        self.query_one("#problem", Static).update(Text(reason or "", style="bold"))
        body = Text()
        if reason:
            body.append("No preview until every word is valid.", style="dim")
        else:
            body.append("Session names on Your to-dos and in --once timelines:\n", style="dim")
            lines = views.name_preview(self.names, self.opt.parse(text)[0])
            for before, after, trimmed in lines:
                body.append("  %s" % before)
                body.append("  ->  %s\n" % after if trimmed else "  (no change)\n", style="" if trimmed else "dim")
            if not lines:
                body.append("  no sessions on the board to preview", style="dim")
        self.query_one("#names", Static).update(body)

    def on_text_area_changed(self, event):
        event.stop()
        self.refresh_notes()

    def action_save(self):
        text = self.query_one("#words", TextArea).text
        reason = self.opt.problem(text)
        if reason:
            self.query_one("#problem", Static).update(Text(reason, style="bold"))
            return
        try:
            result = self.save(text)
        except SettingRefused as exc:
            self.query_one("#problem", Static).update(Text(str(exc), style="bold"))
            return
        self.dismiss(result)

    def action_cancel(self):
        self.dismiss(None)


class ConfirmScreen(ModalScreen):
    """A yes-or-no question; nothing happens without the yes."""

    DEFAULT_CSS = """
    ConfirmScreen { align: center middle; }
    ConfirmScreen #confirm { width: 72; max-width: 96%; height: auto; border: round $warning;
                             padding: 0 1; background: $surface; }
    """
    BINDINGS = [Binding("enter,y", "confirm", show=False), Binding("escape,n", "cancel", show=False)]

    def __init__(self, question, detail=""):
        super().__init__()
        self.question, self.detail = question, detail

    def compose(self):
        with Vertical(id="confirm"):
            yield Static(Text(self.question, style="bold"))
            if self.detail:
                yield Static(Text(self.detail))
            yield Static(Text("Enter or y: yes; Esc or n: no", style="dim"))

    def action_confirm(self):
        self.dismiss(True)

    def action_cancel(self):
        self.dismiss(False)


class PreviewScreen(DetailScreen):
    """A Settings option's preview; p closes it too."""

    BINDINGS = [Binding("escape,q,p,enter,space", "close", show=False)]


class ReviewGate:
    """One review request in flight per app: Ctrl-T pressed twice must not type the message twice, and
    the tab lookup and the send both take long enough for a second press to arrive."""

    review_busy = False
    REVIEW_BUSY = "a review request is already being sent"

    def claim_review(self):
        """True when this press now owns the request in flight; else says so and returns False. The owner
        calls release_review once the send and the jump are over, whatever they came to."""
        if self.review_busy:
            self.say(self.REVIEW_BUSY)
            return False
        self.review_busy = True
        return True

    def release_review(self):
        self.review_busy = False


class FleetwatchApp(ReviewGate, App):
    ENABLE_COMMAND_PALETTE = False
    CSS = """
    Screen { layout: vertical; layers: base over; }
    #head { height: 2; }
    #corner { layer: over; width: 9; height: 6; }
    #radar { width: 9; height: 5; }
    #version { width: 9; height: 1; }
    #top { height: 1; padding: 0 1; text-wrap: nowrap; text-overflow: ellipsis; }
    #status { height: 1; padding: 0 1; }
    ContentSwitcher { height: 1fr; }
    .pane { height: 1fr; }
    .sortline { height: 1; padding: 0 1; color: $text-muted; text-wrap: nowrap; text-overflow: ellipsis; }
    TabBar { padding: 0 1; }
    #footer { height: 1; padding: 0 1; }
    """
    BINDINGS = [
        Binding("1", "tab(0)", "Needs you", show=False),
        Binding("2", "tab(1)", "To-dos", show=False),
        Binding("3", "tab(2)", "Sessions", show=False),
        Binding("4", "tab(3)", "Resume", show=False),
        Binding("5", "tab(4)", "Indexes", show=False),
        Binding("6", "tab(5)", "Settings", show=False),
        Binding("y", "copy_search", show=False),
        Binding("tab", "next_tab(1)", "Next tab", show=False, priority=True),
        Binding("shift+tab", "next_tab(-1)", "Previous tab", show=False, priority=True),
        Binding("up,k", "move(-1)", show=False),
        Binding("down,j", "move(1)", show=False),
        Binding("home", "edge(0)", show=False),
        Binding("end", "edge(-1)", show=False),
        Binding("pageup", "page(-1)", show=False),
        Binding("pagedown", "page(1)", show=False),
        Binding("enter", "enter", show=False),
        Binding("g", "jump", show=False),
        Binding("t", "tell", show=False),
        Binding("ctrl+t", "review", show=False),
        Binding("slash", "find", show=False),
        Binding("ctrl+k", "find_sessions", show=False),
        Binding("space", "toggle", show=False),
        Binding("right,l", "open", show=False),
        Binding("left,h", "close", show=False),
        Binding("z", "fold_all", show=False),
        Binding("e", "all(True)", show=False),
        Binding("c", "all(False)", show=False),
        Binding("s", "sort", show=False),
        Binding("f", "filter", show=False),
        Binding("G", "groups", show=False),
        Binding("m", "regroup", show=False),
        Binding("P", "prune", show=False),
        Binding("p", "park", show=False),
        Binding("u", "unpark", show=False),
        Binding("H", "hide_resume", show=False),
        Binding("U", "toggle_resume_hidden", show=False),
        Binding("S", "snooze", show=False),
        Binding("x", "done", show=False),
        Binding("v", "convert", show=False),
        Binding("i", "details", show=False),
        Binding("o", "new_window", show=False),
        Binding("r", "refresh_now", show=False),
        Binding("R", "reset_all", show=False),
        Binding("question_mark", "help", show=False),
        Binding("q", "quit", show=False),
        Binding("ctrl+c", "quit_now", show=False, priority=True),
    ]

    def __init__(self, loader, interval=data.DEFAULT_INTERVAL_S, state_path=None, paths=None, **kw):
        """`interval` is the refresh period in seconds, which stays fixed; None follows settings.toml's
        [board] interval, read again on every refresh."""
        if os.environ.get("NO_COLOR") == "":
            del os.environ["NO_COLOR"]           # no-color.org: an empty value means color on; Textual reads it as off
        super().__init__(ansi_color=True, **kw)
        self.loader = loader
        self.paths = paths                    # None: no transcript scan, and the Resume tab stays empty
        self.resume_data = None               # resume.Loaded from the latest scan
        self.resume_rows = {}                 # sessionId -> entry shown on the Resume tab
        self.resume_owner_rows = {}           # all scanned sessions, regardless of Resume visibility
        self.show_resume_hidden = False
        self.scanning = False
        self.scanned_at = 0.0
        self.resuming = False
        self.index_owner_states = {}          # index name -> "running" or "resume", from index_owners()
        self.opened_at = {}                   # sessionId -> when a window was opened for it
        self.pinned_interval = interval is not None
        self.interval = interval if self.pinned_interval else settings.board_interval()
        self.poll_timer = None
        self.snapshot = None
        self.active = 0
        self.status_text = None
        self.status_until = 0.0
        self.loading = False
        self.refreshes = 0
        self.utf8 = data.is_utf8(sys.stdout)      # read before Textual swaps stdout for its capture
        self.jump_calls = []
        self.prune_clock = time.time
        self.state_path = state_path or config.state_path()
        self.state, self._state_warning = config.load_state(self.state_path)
        self.sorts = [views.sort_id(i, self.state["sort"].get(str(i))) for i in range(len(views.TAB_TITLES))]
        self.grouped = self.state["groups"]
        self.todo_group = self.state["todo_group"]
        self.holds = holds.Holds(self.state.get("holds"))
        self.show_held = False
        self.filters = ["all"] * len(views.TAB_TITLES)
        self.needs_filter = "all"
        self.needs_seen = []
        self.sortline_plain = []
        self.footer_plain = ""
        self.settings_note = ""
        self._cfg_warned = None

    def compose(self) -> ComposeResult:
        with Vertical(id="head"):
            yield Static(Text("fleetwatch · loading…", no_wrap=True), id="top")
            yield Static("", id="status")
        # One box holds the mark and the version under it, so a single offset places both.
        with Vertical(id="corner"):
            yield Static("", id="radar")
            yield Static("", id="version")
        with ContentSwitcher(initial="pane0"):
            for i, empty in enumerate(views.EMPTY):
                with Vertical(id="pane%d" % i, classes="pane"):
                    line = Static("", id="sort%d" % i, classes="sortline")
                    if i != views.SETTINGS_TAB:
                        yield line
                    yield FoldList(empty, id="tab%d" % i)
                    if i == views.SETTINGS_TAB:
                        yield line          # under the list: where the options are saved
        yield Static("", id="footer")
        yield TabBar(id="tabs")

    def on_resize(self, event):
        self.update_footer(event.size.width)
        self.show_header()
        self.show_radar()
        if getattr(self, "lists", None):
            self.rebuild_settings()

    def show_radar(self):
        """The radar mark, floating over the bottom-right corner above the hint line and the tab bar.

        It is decorative and takes no layout space; a terminal too small for it hides it. ASCII off UTF-8."""
        base = self.screen_stack[0]     # the board itself, even while a modal screen is up
        box = base.query_one("#radar", Static)
        version = base.query_one("#version", Static)
        corner = base.query_one("#corner")
        fits = self.size.height >= RADAR_MIN_ROWS and self.size.width >= RADAR_MIN_COLS
        # The corner floats on the over layer, so it would show beside a modal's box: hide it there.
        fits = fits and not any(isinstance(s, ModalScreen) for s in self.screen_stack)
        corner.display = box.display = version.display = fits
        if not fits:
            return
        corner.styles.offset = (self.size.width - radar.COLS - 1,
                                self.size.height - radar.ROWS - 1 - RADAR_BOTTOM_GAP)
        # The running version, right under the mark, so a glance says whether a restart would upgrade.
        version.update(Text(version_label(radar.COLS), style="dim", no_wrap=True))
        alert = bool(self.snapshot and self.needs_filter_summary_total())
        cells = radar.mark(alert, self.refreshes, self.utf8)
        text = Text(no_wrap=True)
        for i, line in enumerate(cells):
            text.append("\n" if i else "")
            for ch, color in line:
                text.append(ch, style=color)
        self.query_one("#radar", Static).update(text)

    def update_footer(self, width=None):
        if self._exit or not self.is_running:
            return
        try:
            footer = self.query_one("#footer", Static)
        except NoMatches:
            return
        node = self.lists[self.active].current() if getattr(self, "lists", None) else None
        width = (width or self.size.width or 80) - 2
        if self.active == views.INDEXES_TAB:
            text = footer_text(width, False, INDEX_HINTS, INDEX_DROP)
        elif self.active == views.SETTINGS_TAB:
            text = footer_text(width, False, SETTINGS_HINTS, SETTINGS_DROP)
        elif self.active == views.RESUME_TAB:
            text = footer_text(width, False, HOTKEY_RESUME_HINTS if resume.in_hotkey_window() else RESUME_HINTS,
                               RESUME_DROP)
        else:
            show_move = node is not None and node.session is not None
            todos = self.active in (0, views.TODO_TAB)
            hints, drop = (TODO_HINTS, TODO_DROP) if todos else (HINTS, DROP_ORDER)
            if self.active == 0:
                hints, drop = NEEDS_HINTS, NEEDS_DROP
            held = todos and self.held_note()
            if held:
                hints, drop = (NEEDS_HINTS_HELD, NEEDS_DROP_HELD) if self.active == 0 else (
                    TODO_HINTS_HELD, TODO_DROP_HELD)
            if self.active == 0 and width <= 80:
                hints = [(key, "filter" if key == "f" else label) for key, label in hints]
            text = footer_text(width, show_move, hints, drop)
            if held:
                # The count may displace secondary hints, but keep the action keys and `u` that fit without it.
                # `v` (convert) is secondary: it gives way to the full count and stays listed in `?` help.
                visible = {hint.split()[0] for hint in text.plain.split("  ")}
                protected = visible & {"S", "x", "u", "⌃T", "⌃K", "t"}
                limit = next((i for i, key in enumerate(drop) if key in protected), len(drop))
                for candidate in (held, self.held_note(short=True)):
                    room = width - cell_len(candidate)
                    fitted = footer_text(room, show_move, hints, drop[:limit])
                    if fitted.cell_len <= room:
                        text = fitted.append(candidate, style="dim")
                        break
        self.footer_plain = text.plain
        footer.update(text)

    def held_note(self, short=False):
        """'  ·  2 snoozed · 1 done (u shows them)', or '  ·  2z·1✓ u' when the line is narrow;
        empty when nothing is hidden."""
        snap = self.snapshot
        if snap is None:
            return ""
        snoozed, done = self.holds.counts(snap.view["held"], snap.now)
        if not snoozed and not done:
            return ""
        if short:
            return "  ·  %dz·%d✓ u" % (snoozed, done)
        return "  ·  %d snoozed · %d done (u %s them)" % (snoozed, done, "hides" if self.show_held else "shows")

    def on_mount(self):
        # Hide the radar corner while a modal is up, and show it again when the modal closes.
        self.screen_change_signal.subscribe(self, lambda _screen: self.show_radar())
        self.lists = [self.query_one("#tab%d" % i, FoldList) for i in range(len(views.TAB_TITLES))]
        for i, lst in enumerate(self.lists):
            lst.overrides.update({k: v for k, v in self.state["folds"].items()
                                  if k.startswith("grp:%d:" % i)})
            lst.on_fold = self.save_folds
            lst.on_move = self.update_footer
        self.update_sortlines()
        self.rebuild_settings()
        self.query_one(TabBar).update_tabs(self.tab_counts(), 0)
        self.lists[0].focus()
        self.event_loop = asyncio.get_running_loop()
        first = settings.start_tab()
        if first:
            self.show_tab(first)
        if self._state_warning:
            self.say(self._state_warning)
        self.refresh_now()
        self.poll_timer = self.set_interval(self.interval, self.refresh_now)
        self.set_interval(1.0, self._expire_status)
        self.set_interval(RESCAN_SECONDS, self.scan_resume)

    def check_action(self, action, parameters):
        """While a picker or the help panel is open, keys belong to it, not to the tabs behind."""
        if isinstance(self.screen, ModalScreen) and action != "quit_now":
            return False
        return True

    # ---- refresh

    def action_refresh_now(self):
        if self.active == views.SETTINGS_TAB:
            self.reset_setting()
            return
        self.refresh_now()

    def follow_interval(self):
        """Move the refresh timer to settings.toml's [board] interval when that changed; a period given on
        the command line stays."""
        if self.pinned_interval or self.poll_timer is None:
            return
        wanted = settings.board_interval()
        if wanted != self.interval:
            self.interval = wanted
            self.poll_timer.stop()
            self.poll_timer = self.set_interval(wanted, self.refresh_now)

    def refresh_now(self):
        self.follow_interval()
        if self.loading:
            return
        self.loading = True
        self.run_worker(self._load, thread=True, exclusive=False, group="load")

    def _load(self):
        try:
            snap = self.loader()
        except Exception as exc:
            self.call_from_thread(self._failed, data.clean(exc)[:80] or type(exc).__name__)
            return
        self.call_from_thread(self.apply, snap)

    def _failed(self, reason):
        self.loading = False
        self.say("refresh failed: %s" % reason)

    def show_header(self):
        snap = self.snapshot
        if snap is not None:
            # The widest form that fits: with the time, without it, then the short words.
            room = self.size.width - 2
            shown = next((h for h in (snap.header, snap.header_mid) if h.cell_len <= room), snap.header_short)
            if self.active == 0 and self.needs_filter != "all":
                shown = Text("Needs you · " + self.needs_filter_summary(), style="bold",
                             no_wrap=True, overflow="ellipsis")
                warnings = len({data.clean(w) for w in snap.warnings})
                if warnings:
                    shown.append(" · " + data.plural(warnings, "warning"), style="yellow")
            elif self.active == views.SETTINGS_TAB:
                choice = self.filters[views.SETTINGS_TAB]
                shown = Text("sorted by: listed order · showing: %s (%d of %d)" % (
                    choice, self.filter_count(views.SETTINGS_TAB, choice), len(settings_edit.OPTIONS)),
                    style="bold", no_wrap=True, overflow="ellipsis")
                warnings = len({data.clean(w) for w in snap.warnings})
                if warnings:
                    shown.append(" · " + data.plural(warnings, "warning"), style="yellow")
            self.query_one("#top", Static).update(shown)

    def apply(self, snap):
        self.loading = False
        if self._exit or not self.is_running:
            return
        self.snapshot = snap
        self.refreshes += 1
        snap.derive(self.holds)
        if self.holds.prune(snap.view["item_keys"], snap.now):
            self.state["holds"] = self.holds.as_dict()
            self._save_state()
            snap.derive(self.holds)
        self.rebuild()
        self.update_sortlines()
        self.show_header()
        self.show_radar()
        if type(self.screen) is FindScreen:
            self.screen.set_entries(self.find_entries())
        self.query_one(TabBar).update_tabs(self.tab_counts(), self.active)
        # The first scan waits for the first snapshot, so reading transcripts never delays the first paint.
        if self.resume_data is None:
            self.scan_resume()
        for w in snap.warnings:
            if w.startswith("restored status file"):
                self.say(w)
        if snap.cfg_warning != self._cfg_warned:
            self._cfg_warned = snap.cfg_warning
            if snap.cfg_warning:
                self.say(snap.cfg_warning)

    def rebuild(self):
        """Lay the tabs out again from the current snapshot, sorts and grouping."""
        self.rebuild_settings()
        snap = self.snapshot
        if snap is None:
            return
        self.rebuild_resume(cascade=False)
        self.index_owner_states = owners = self.index_owners()
        tabs, self.needs_seen = views.build_tabs(
            snap.view, snap.stale, snap.now, self.sorts, snap.grouping if self.grouped else None,
            self.needs_seen, len(snap.prune_plan.candidates), snap.indexes.rows, owners, snap.watches, snap.held,
            todo_group=self.todo_group, folders=snap.grouping, holds=self.holds, show_held=self.show_held,
            personas=snap.persona_flags, needs_filter=self.needs_filter, filters=self.filters)
        for lst, nodes in zip(self.lists, tabs):
            tab = self.lists.index(lst)
            lst.empty = ("Nothing matches; f changes the filter." if self.filters[tab] != "all"
                         else views.EMPTY[tab])
            lst.set_nodes(nodes)
        index_list = self.lists[views.INDEXES_TAB]
        index_list.empty = ((snap.indexes.note if snap.indexes.note != index_health.NO_INDEXES else None)
                            or "Nothing matches; f changes the filter."
                            if self.filters[views.INDEXES_TAB] != "all"
                            else snap.indexes.note or views.EMPTY[views.INDEXES_TAB])
        index_list.set_nodes(views.index_nodes(
            [h for h in snap.indexes.rows if views.filter_row(views.INDEXES_TAB,
                                                               self.filters[views.INDEXES_TAB], h, snap.now)],
            snap.now, self.sorts[views.INDEXES_TAB], owners))

    def tab_counts(self):
        counts = list(self.snapshot.counts) if self.snapshot else [0] * views.RESUME_TAB
        if self.snapshot:
            counts[0] += len(index_health.problem_rows(self.snapshot.indexes.rows, self.snapshot.now))
            counts[0] += len(self.snapshot.watches)
            counts[0] += len(self.snapshot.persona_flags)
            if self.filters[views.TODO_TAB] in ("all", "held") and (self.show_held or self.filters[views.TODO_TAB] == "held"):
                counts[views.TODO_TAB] += self._held_count()
        return counts + [len(self.resume_rows), len(self.snapshot.indexes.rows) if self.snapshot else 0, None]

    def needs_filter_summary(self):
        snap = self.snapshot
        if snap is None:
            return ""
        return "showing: %s (%d of %d)" % (
            self.needs_filter, self.needs_filter_count(self.needs_filter), self.tab_counts()[0])

    def needs_filter_count(self, choice):
        snap = self.snapshot
        if snap is None:
            return 0
        if choice == "all":
            return self.tab_counts()[0]
        if choice == "health":
            return (len(index_health.problem_rows(snap.indexes.rows, snap.now))
                    + len(snap.watches) + len(snap.persona_flags))
        return len(views.filtered_needs(snap.view, choice)["for_you"])

    def filter_count(self, tab, choice):
        snap = self.snapshot
        if snap is None:
            return 0
        if tab == 0:
            return self.needs_filter_count(choice)
        if tab == views.TODO_TAB:
            if choice == "held":
                return self._held_count()
            count = sum(views.filter_row(tab, choice, r, snap.now)
                        for r in data.timeline_rows(snap.view["timeline"]))
            return count + (self._held_count() if choice == "all" and self.show_held else 0)
        if tab == views.SESSIONS_TAB:
            return (sum(views.filter_row(tab, choice, r, snap.now) for r in snap.view["rows"])
                    + (len(snap.view["orphans"]) if choice in ("all", "helpers") else 0)
                    + (len(snap.stale) if choice in ("all", "not running") else 0))
        if tab == views.RESUME_TAB:
            now = time.time()
            return sum(views.filter_row(tab, choice, r, now) for r in self.resume_rows.values())
        if tab == views.INDEXES_TAB:
            return sum(views.filter_row(tab, choice, r, snap.now) for r in snap.indexes.rows)
        return sum(views.filter_row(tab, choice, r, snap.now)
                   for r in self.settings_rows())

    def _held_count(self):
        if self.snapshot is None:
            return 0
        group = views.held_group(self.snapshot.view, self.holds, self.snapshot.now)
        return len(group.children) if group else 0

    def settings_rows(self):
        path = settings.settings_path()
        raw, _error = settings_edit.read(path)
        return views.settings_nodes(raw, settings_edit.inline_options(path))

    def needs_filter_summary_total(self):
        snap = self.snapshot
        if snap is None:
            return 0
        return (snap.counts[0] + len(index_health.problem_rows(snap.indexes.rows, snap.now))
                + len(snap.watches) + len(snap.persona_flags))

    def index_owner(self, h):
        return self.owner_of(h.owner_id, h.owner)

    def owner_of(self, owner_id, owner):
        """(kind, sessionId, name) for an owner session: kind is "running" (held by a process or the daemon)
        or "resume" (found in the transcript scan), else None. A recorded id must resolve by id;
        a name that matches several sessions matches none."""
        held = self.snapshot.held if self.snapshot else {}
        pools = (("running", held), ("resume", self.resume_owner_rows))
        for kind, rows in pools:
            if owner_id and owner_id in rows:
                return kind, owner_id, data.clean(rows[owner_id]["name"])
        if owner_id:
            return None
        for kind, rows in pools:
            named = [sid for sid, r in rows.items() if owner and data.clean(r["name"]) == owner]
            if len(named) == 1:
                return kind, named[0], owner
        return None

    def index_owners(self):
        rows = self.snapshot.indexes.rows if self.snapshot else []
        return {h.name: found[0] for h in rows if (found := self.index_owner(h))}

    def rebuild_resume(self, cascade=True):
        """Lay out the Resume tab from the latest scan and who holds what right now."""
        lst = self.lists[views.RESUME_TAB]
        if self.resume_data is None:
            lst._layout()      # shows "Loading…" until the first scan lands
            lst._repaint()
            return
        current_state, warning = config.load_state(self.state_path)
        if not warning:
            self.state["resume_hidden"] = current_state["resume_hidden"]
        snap = self.snapshot
        self.resume_owner_rows = {e["sid"]: e for e in resume.mark_held(
            self.resume_data.entries(include_unnamed=True), snap.held if snap else {})}
        entries = self.resume_data.entries()
        if self.show_resume_hidden:
            base_ids = {e["sid"] for e in entries}
            entries = [e for e in self.resume_data.entries(include_unnamed=True)
                       if e["sid"] in base_ids or resume.is_hidden(e, self.state["resume_hidden"])]
        entries = resume.offered(resume.mark_held(entries, snap.held if snap else {}))
        entries = resume.visible_entries(entries, self.state["resume_hidden"], self.show_resume_hidden)
        self.resume_rows = {e["sid"]: e for e in entries}
        first = not lst.loaded
        now = time.time()
        shown = [e for e in entries if views.filter_row(views.RESUME_TAB,
                                                        self.filters[views.RESUME_TAB], e, now)]
        lst.empty = ("Nothing matches; f changes the filter." if self.filters[views.RESUME_TAB] != "all"
                     else views.EMPTY[views.RESUME_TAB])
        lst.set_nodes(views.resume_nodes(shown, now, self.sorts[views.RESUME_TAB],
                                         snap.groups if snap and self.grouped else None))
        if first:
            # Land on a session, so that the first Enter resumes rather than folds a section.
            for key in lst._order:
                if not lst._by_key[key].section:
                    lst.move_to(key)
                    break
        if cascade and self.index_owners() != self.index_owner_states:
            self.rebuild()

    def scan_resume(self):
        if self.paths is None or self.scanning:
            return
        self.scanning = True
        self.run_worker(self._scan_resume, thread=True, exclusive=False, group="resume-scan")

    def _scan_resume(self):
        warning = None
        try:
            loaded = resume.load(self.paths)
        except park.ParkedError as exc:
            warning = str(exc)
            loaded = resume.Loaded(resume.scan(self.paths), resume.read_personas(self.paths), {})
        except Exception as exc:
            self.call_from_thread(self._scan_failed, data.clean(exc)[:80] or type(exc).__name__)
            return
        self.call_from_thread(self._apply_resume, loaded, warning)

    def _scan_failed(self, reason):
        self.scanning = False
        self.say("could not read the transcripts: %s" % reason)

    def _apply_resume(self, loaded, warning):
        self.scanning = False
        self.scanned_at = time.monotonic()
        self.resume_data = loaded
        self.rebuild_resume()
        self.update_sortlines()
        self.query_one(TabBar).update_tabs(self.tab_counts(), self.active)
        if warning:
            self.say(warning)

    def update_sortlines(self):
        self.sortline_plain = []
        for i in range(len(views.TAB_TITLES)):
            if i == views.SETTINGS_TAB:
                self.sortline_plain.append(self.settings_note)
                self.query_one("#sort%d" % i, Static).update(Text(self.settings_note))
                continue
            sort = "sorted by: %s" % views.sort_label(i, self.sorts[i])
            choice = self.filters[i]
            total = self.tab_counts()[i]
            if total is None:
                total = len(settings_edit.OPTIONS)
            showing = "showing: %s (%d of %d)" % (choice, self.filter_count(i, choice), total)
            room = max(self.size.width - 2, 20)
            lead = sort + " · " + showing
            if len(lead) > room:
                lead = "sort: %s · %s" % (views.sort_label(i, self.sorts[i]), showing)
            if len(lead) > room:
                lead = showing
            t = Text(lead, no_wrap=True, overflow="ellipsis")
            if i == views.TODO_TAB:
                hidden = self.snapshot.view["look_ahead_hidden"] if self.snapshot is not None else 0
                if hidden:
                    t.append("  ·  %s hidden by look-ahead" % data.plural(hidden, "later to-do"), style="bold")
                t.append(TODO_GROUP_NOTE[self.todo_group], style="dim")
            elif self.grouped and i != views.INDEXES_TAB:
                t.append("  ·  grouped by project folder (G ungroups, m moves a session)", style="dim")
            self.sortline_plain.append(t.plain)
            self.query_one("#sort%d" % i, Static).update(t)

    # ---- the Settings tab

    def rebuild_settings(self):
        """Read settings.toml again and show it on the Settings tab, with the line under the list that
        names the file. Cheap enough for every refresh, which is how a hand edit shows up here."""
        path = settings.settings_path()
        raw, error = settings_edit.read(path)
        shown = settings.tilde(path)
        # One line. The path gets the room the words leave and loses its leading folders first, so the
        # file name and the words both show; a long parse error is what gets cut.
        if error:
            problem = error[len("settings.toml "):] if error.startswith("settings.toml ") else error
            lead, tail, style = "", " %s; fix it by hand" % problem, "bold"
        else:
            lead, tail, style = "Saved in ", "; edit other options there", "dim"
        room = max((self.size.width or 80) - 4 - len(lead) - len(tail), 16)
        if len(shown) > room:
            shown = "…" + shown[-(room - 1):]
        note = Text(lead + shown + tail, style=style, no_wrap=True, overflow="ellipsis")
        self.settings_note = note.plain
        if len(self.sortline_plain) > views.SETTINGS_TAB:
            self.sortline_plain[views.SETTINGS_TAB] = note.plain
        self.query_one("#sort%d" % views.SETTINGS_TAB, Static).update(note)
        lst = self.lists[views.SETTINGS_TAB] if getattr(self, "lists", None) else None
        if lst is not None:
            rows = views.settings_nodes(raw, settings_edit.inline_options(path))
            lst.empty = ("Nothing matches; f changes the filter." if self.filters[views.SETTINGS_TAB] != "all"
                         else views.EMPTY[views.SETTINGS_TAB])
            lst.set_nodes([r for r in rows if views.filter_row(views.SETTINGS_TAB,
                                                               self.filters[views.SETTINGS_TAB], r, time.time())])

    def setting_row(self, verb):
        """(option, parsed file) for the highlighted Settings row, else None after saying why."""
        node = self.current.current()
        if node is None or not node.setting:
            self.say("%s works on an option: highlight one on the Settings tab (6)" % verb)
            return None
        opt = settings_edit.option(*node.setting)
        raw, error = settings_edit.read()
        if error:
            self.rebuild_settings()
            self.say("%s; fix it by hand, nothing was saved" % error)
            return None
        if (opt.section, opt.key) in settings_edit.inline_options():
            self.say(settings_edit.inline_status(opt.key, None if settings_edit.current(opt, raw)[0] is not None
                                                 else opt.section))
            return None
        return opt, raw

    def board_names(self):
        """The session names on the board now, for previewing name suffixes."""
        snap = self.snapshot
        return [x["name"] for x in snap.view["rows"]] if snap is not None else []

    def edit_setting(self):
        found = self.setting_row("Enter")
        if found is None:
            return
        opt, raw = found
        value, problem = settings_edit.current(opt, raw)
        start = opt.text(opt.canon(value) if value is not None and not problem else opt.default)

        def save(text):
            new = opt.parse(text)[0]
            if value is None and opt.canon(new) == opt.canon(opt.default):
                return "default"            # pinning today's default would hide a better one later
            try:
                return "saved" if settings_edit.set_value(opt, new) else "unchanged"
            except settings_edit.SettingsError as exc:
                raise SettingRefused(str(exc)) from None

        def done(result):
            if result is None:
                return
            self.rebuild_settings()
            self.refresh_now()
            self.say({"saved": "saved %s to settings.toml" % opt.name,
                      "unchanged": "%s is unchanged" % opt.name,
                      "default": "that is the default; nothing was saved"}[result])
        if opt.type is list:
            self.push_screen(SettingListScreen(opt, start, save, self.board_names()), done)
        else:
            self.push_screen(SettingEditScreen(opt, start, save), done)

    def reset_setting(self):
        found = self.setting_row("r")
        if found is None:
            return
        opt, raw = found
        if settings_edit.current(opt, raw)[0] is None:
            self.say("%s is already the default" % opt.name)
            return

        def done(yes):
            if not yes:
                return
            try:
                settings_edit.reset(opt)
            except settings_edit.SettingsError as exc:
                self.say(str(exc))
                return
            self.rebuild_settings()
            self.refresh_now()
            self.say("reset %s; the default applies" % opt.name)
        self.push_screen(ConfirmScreen("Reset %s to its default?" % opt.label,
                                       "This removes %s from settings.toml." % opt.name), done)

    def action_reset_all(self):
        if self.active != views.SETTINGS_TAB:
            self.say("R resets every option on the Settings tab (6)")
            return
        raw, error = settings_edit.read()
        if error:
            self.rebuild_settings()
            self.say("%s; fix it by hand, nothing was saved" % error)
            return
        inline = settings_edit.inline_options()
        held = [o for o in settings_edit.set_options(raw) if (o.section, o.key) in inline]
        options = [o for o in settings_edit.set_options(raw) if o not in held]
        if not options:
            self.say("every option is already the default" if not held else settings_edit.inline_status(held[0].key))
            return

        def done(yes):
            if not yes:
                return
            try:
                removed, left = settings_edit.reset_all()
            except settings_edit.SettingsError as exc:
                self.say(str(exc))
                return
            self.rebuild_settings()
            self.refresh_now()
            self.say("reset %d option%s; the defaults apply%s" % (
                len(removed), "" if len(removed) == 1 else "s",
                "; left %s, held in an inline table" % ", ".join(o.key for o in left) if left else ""))
        detail = "This removes %s from settings.toml. Nothing else in the file changes." % ", ".join(
            o.name for o in options)
        if held:
            detail += " Left alone, held in an inline table: %s." % ", ".join(o.name for o in held)
        self.push_screen(ConfirmScreen("Reset %d option%s to the default?" % (
            len(options), "" if len(options) == 1 else "s"), detail), done)

    def preview_setting(self):
        node = self.current.current()
        opt = settings_edit.option(*node.setting) if node is not None and node.setting else None
        if opt is None or opt.preview is None and not opt.preview_names:
            self.say("p previews the highlighted option on the Settings tab (6)")
            return
        if opt.preview_names:
            raw, _ = settings_edit.read()
            words = settings.name_suffixes(raw or {})
            body = Text(opt.preview_note + "\n\n", style="dim")
            lines = views.name_preview(self.board_names(), words, limit=10)
            for before, after, trimmed in lines:
                body.append("  %s" % before)
                body.append("  ->  %s\n" % after if trimmed else "  (no change)\n", style="" if trimmed else "dim")
            if not lines:
                body.append("  no sessions on the board to preview", style="dim")
            self.push_screen(PreviewScreen(body))
            return
        text, warning = opt.preview()
        body = Text(opt.preview_note + "\n\n", style="dim")
        body.append(text)
        if warning:
            body.append("\n\n" + warning, style="bold")
        self.push_screen(PreviewScreen(body))

    # ---- remembered choices

    def _save_state(self):
        if not config.save_state(self.state, self.state_path):
            self.say("could not save %s" % os.path.basename(self.state_path))

    def action_hide_resume(self):
        if self.active != views.RESUME_TAB:
            return
        node = self.current.current()
        entry = self.resume_rows.get(node.resume) if node and node.resume else None
        if entry is None:
            self.say("no session is highlighted")
            return
        hidden = not entry["hidden"]
        try:
            self.state["resume_hidden"] = config.change_resume_hidden([entry["sid"]], hidden, self.state_path)
        except (OSError, ValueError) as exc:
            self.say("could not change hidden sessions: %s" % (data.clean(exc)[:80] or type(exc).__name__))
            return
        self.rebuild_resume()
        self.update_sortlines()
        self.query_one(TabBar).update_tabs(self.tab_counts(), self.active)
        self.say("hidden; U shows hidden sessions" if hidden else "unhidden")

    def action_toggle_resume_hidden(self):
        if self.active != views.RESUME_TAB:
            return
        self.show_resume_hidden = not self.show_resume_hidden
        self.rebuild_resume()
        self.update_sortlines()
        self.query_one(TabBar).update_tabs(self.tab_counts(), self.active)
        self.say("showing hidden sessions" if self.show_resume_hidden else "hidden sessions are concealed")

    def save_folds(self):
        folds = {}
        for lst in self.lists:
            folds.update({k: v for k, v in lst.overrides.items() if k.startswith("grp:")})
        if folds != self.state["folds"]:
            self.state["folds"] = folds
            self._save_state()

    # ---- status line

    def say(self, text):
        self.status_text = data.clean(text)
        self.status_until = time.monotonic() + STATUS_SECONDS
        self.query_one("#status", Static).update(Text(self.status_text, style="bold", no_wrap=True,
                                                      overflow="ellipsis"))

    def _expire_status(self):
        if self.status_text and time.monotonic() >= self.status_until:
            self.status_text = None
            self.query_one("#status", Static).update("")

    # ---- actions

    @property
    def current(self):
        return self.lists[self.active]

    def show_tab(self, i):
        self.active = i % len(views.TAB_TITLES)
        self.query_one(ContentSwitcher).current = "pane%d" % self.active
        self.query_one(TabBar).update_tabs(self.tab_counts(), self.active)
        self.current.focus()
        self.update_footer()
        self.show_header()
        if self.active == views.RESUME_TAB and time.monotonic() - self.scanned_at > TAB_OPEN_RESCAN_SECONDS:
            self.scan_resume()

    def action_tab(self, i):
        self.show_tab(i)

    def action_next_tab(self, d):
        self.show_tab(self.active + d)

    def action_move(self, d):
        self.current.move(d)

    def action_edge(self, which):
        order = self.current._order
        if order:
            self.current.move_to(order[which])

    def action_page(self, d):
        self.current.page(d)

    def action_open(self):
        node = self.current.current()
        if node is not None and node.expandable:
            self.current.set_open(node.key, True)

    def action_close(self):
        node = self.current.current()
        if node is not None and node.expandable:
            self.current.set_open(node.key, False)

    def action_toggle(self):
        self.current.toggle()

    def action_copy_search(self):
        """On an Indexes row: put `fleetwatch search --index NAME "` on the clipboard, open for the query."""
        node = self.current.current() if self.active == views.INDEXES_TAB else None
        if node is None or not node.index:
            self.say("y copies a command for the highlighted row on the Indexes tab (5)")
            return
        h = next((r for r in self.snapshot.indexes.rows if r.name == node.index), None) if self.snapshot else None
        steps = h.next_commands(self.snapshot.now) if h is not None else []
        if steps:
            self.copy_to_clipboard(steps[0])
            self.say("copied: %s" % steps[0])
            return
        self.copy_to_clipboard('fleetwatch search --index %s "' % node.index)
        self.say("copied the search command for %s" % node.index)

    def action_fold_all(self):
        self.current.toggle_all()

    def action_all(self, value):
        self.current.set_all(value)

    def action_help(self):
        self.push_screen(HelpScreen())

    def action_filter(self):
        if self.snapshot is None:
            return
        tab = self.active
        counts = {label: self.filter_count(tab, label) for label, _key, _predicate in views.FILTERS[tab]}

        def selected(label):
            if label is None:
                return
            old = self.current.current()
            key = old.key if old is not None else None
            self.filters[tab] = label
            if tab == 0:
                self.needs_filter = label
            self.rebuild()
            if key not in self.lists[tab]._by_key and self.lists[tab]._order:
                self.lists[tab].move_to(self.lists[tab]._order[0])
            self.update_sortlines()
            self.show_header()
            self.query_one(TabBar).update_tabs(self.tab_counts(), self.active)
            self.update_footer()

        self.push_screen(NeedsFilterScreen(counts, self.filters[tab], tab), selected)

    def action_sort(self):
        if self.active == views.SETTINGS_TAB:
            self.say("the Settings tab lists its options in one order")
            return
        self.sorts[self.active] = views.next_sort(self.active, self.sorts[self.active])
        self.state["sort"][str(self.active)] = self.sorts[self.active]
        self._save_state()
        self.rebuild()
        self.update_sortlines()

    def action_groups(self):
        if self.active == views.TODO_TAB:
            groups = views.TODO_GROUPS
            self.todo_group = groups[(groups.index(self.todo_group) + 1) % len(groups)]
            self.state["todo_group"] = self.todo_group
            self._save_state()
            self.update_sortlines()
            self.rebuild()
            return
        self.grouped = not self.grouped
        self.state["groups"] = self.grouped
        self._save_state()
        self.update_sortlines()
        self.rebuild()

    def action_regroup(self):
        node = self.current.current()
        if node is None or node.session is None or self.snapshot is None:
            self.say("no session is highlighted")
            return
        snap, name = self.snapshot, node.session
        names = snap.groups.names()
        current = snap.grouping.of(name)

        # A session that is not running has no live record; its Needs-you row
        # carries the folder and session id when its status file names them, so
        # the move updates the same pins a live move wrote. With neither, the
        # session is pinned by name alone and its paths give no group (Other).
        rec = snap.record_for(node.sid, name) or {}

        def chosen(group):
            if group is None:
                return
            try:
                config.set_override(config.groups_path(), name, group,
                                    snap.groups.by_path(rec.get("cwd")), rec.get("sessionId"))
            except (OSError, ValueError) as exc:
                self.say("could not save the group: %s" % (data.clean(exc)[:70] or type(exc).__name__))
                return
            self.say("moved %s to %s" % (name, group))
            self.refresh_now()
        self.push_screen(GroupPicker(name, names, current), chosen)

    def find_entries(self):
        return find_entries(self.snapshot)

    def action_find_sessions(self):
        """Ctrl-K: the live-session finder, from any tab."""
        if self.snapshot is None:
            self.say("still loading")
            return
        self.push_screen(FindScreen(self.find_entries()))

    def action_find(self):
        """/: find a row on the current tab."""
        if self.snapshot is None:
            self.say("still loading")
            return
        if self.active == views.RESUME_TAB:
            self.push_screen(ResumeFindScreen(self.resume_find_entries()))
            return
        entries = self.index_find_entries() if self.active == views.INDEXES_TAB else self.row_find_entries()
        self.push_screen(TabFindScreen(entries, FIND_NOUNS[self.active]),
                         lambda chosen: chosen and self.find_row(chosen))

    def row_find_entries(self):
        """Every row on the current tab that Enter acts on, headers left out, with the text it shows."""
        snap, out = self.snapshot, []

        def walk(nodes, depth):
            for n in nodes:
                if not n.section:
                    text = " ".join(n.head.plain.split())
                    names = [x for x in ([n.session] if n.session else []) + list(n.sessions) if x]
                    group = snap.grouping.of(n.session) if n.session else ""
                    # Ties go to the shallower row, so a session outranks its own question rows.
                    out.append({"key": n.key, "name": text, "persona": "", "status": "", "updated": -depth,
                                "group": group, "fields": [text] + names})
                walk(n.children, depth + 1)
        walk(self.current.nodes, 0)
        return out

    def index_find_entries(self):
        """Indexes match on the name, group and owner the row shows, never on what is inside the index."""
        out = []
        shown = {n.index for group in self.current.nodes for n in group.children if n.index}
        for h in self.snapshot.indexes.rows:
            if h.name not in shown:
                continue
            out.append({"key": "idx:" + h.name, "name": h.name, "persona": "", "status": "", "updated": 0,
                        "group": "%s%s" % (h.group, "  owner: " + h.owner if h.owner else ""),
                        "fields": [h.name, h.group, h.owner]})
        return out

    def find_row(self, entry):
        """Put the cursor on the chosen row (opening what hides it) and press Enter on it."""
        if not self.current.move_to(entry["key"]):
            self.say("that row is gone")
            return
        self.action_enter()

    def resume_find_entries(self):
        now, out = time.time(), []
        def row_ids(nodes):
            for node in nodes:
                if node.resume:
                    yield node.resume
                yield from row_ids(node.children)
        shown = set(row_ids(self.current.nodes))
        for e in self.resume_rows.values():
            if e["sid"] not in shown:
                continue
            status = " ".join((["parked"] if e["parked"] else []) + resume.tags(e))
            date = data.date_label(e["last"], now)
            # Rows end in an ellipsis when they overflow, so the folder takes only what is left.
            used = len(e["name"]) + len(date) + len(status) + (len(e["persona"]) + 3 if e["persona"] else 0)
            out.append({"sid": e["sid"], "name": e["name"], "persona": e["persona"], "updated": e["last"],
                        "fields": [e["name"], e["persona"] or "", find.exact(resume.short_folder(e["cwd"], 200))],
                        "group": "%s  %s" % (date, resume.short_folder(e["cwd"], max(FIND_ROW_ROOM - used, 8))),
                        "status": status})
        return out

    def find_jump(self, name, sid=None):
        tty, reason, shown = self.snapshot.target(name, sid=sid)
        if tty is None:
            self.say(reason)
            return
        self.run_worker(lambda: self._do_jump(shown, tty, True), thread=True, group="jump")

    def find_review(self, name, sid=None):
        """Ctrl-T in the finder: send the review message, then jump, closing the finder after a jump."""
        if not self.claim_review():
            return
        tty, reason, shown = self.snapshot.target(name, sid=sid)
        if tty is None:
            self.release_review()
            self.say(reason)
            return
        self.run_worker(lambda: self._do_review(sid, name, tty, shown, True), thread=True, group="jump")

    def _do_review(self, sid, name, tty, shown, close_find=False, *, picked=None, refusal=None):
        """In a worker thread: send first, so the message is in the prompt when the tab comes forward,
        then jump. A picker selection must still name the same session, process, terminal and state.
        A single-choice fallback only jumps, and the note explains the refusal."""
        try:
            snap = self.snapshot
            paths = self.paths or data.default_paths()
            state = None
            if picked is not None:
                changed = "%s's terminal or state changed; pick again" % name
                pid, state = picked["pid"], picked.get("registry_state") or ""
                current_tty, _, current = snap.send_target(sid, name)
                if (current_tty != tty or current["pid"] != pid or current["state"] != picked["state"]
                        or iterm.read_ttys().get(current.get("terminal_pid", pid)) != tty
                        or send.fresh_state(paths, pid, sid) != state):
                    self.call_from_thread(self.say, changed)
                    return
            if refusal is None:
                sent, note, _ = review_send(snap, paths, sid, name, tty, expected_state=state)
            else:
                sent, note = False, "review request not sent: %s" % refusal
            if picked is not None:
                if not sent and send.STATE_CHANGED in note:
                    self.call_from_thread(self.say, note)
                    return
                current_state = send.fresh_state(paths, pid, sid)
                if (iterm.read_ttys().get(picked.get("terminal_pid", pid)) != tty
                        or current_state is None or current_state is send.AMBIGUOUS
                        or not sent and current_state != state):
                    self.call_from_thread(self.say, "%s; %s" % (changed, note))
                    return
            self.jump_calls.append(tty)
            ok, reason = iterm.jump_to_tty(tty)
            if ok and close_find:
                self.call_from_thread(self._close_find)
            self.call_from_thread(self.say, ("jumped to %s; %s" % (shown, note)) if ok else
                                  "%s; %s" % (unreachable(reason), note))
        finally:
            self.release_review()

    def _close_find(self):
        if isinstance(self.screen, FindScreen):
            self.screen.dismiss()

    def action_jump(self):
        node = self.current.current()
        if node is not None and node.resume:
            self._jump_held(node.resume)
            return
        # A Needs-you row knows whether its own session has ended; an item row has only a name.
        ended = node is not None and self.snapshot is not None and (
            node.ended or (node.sid is None and node.session in self.snapshot.gone))
        if ended and node.helper is None and len(node.sessions) <= 1:
            self.offer_reopen(node.session, node.sid or self.snapshot.gone.get(node.session, {}).get("sessionId"))
            return
        if node is None or (node.session is None and node.helper is None):
            self.say("no session is highlighted")
            return
        if self.snapshot is None:
            return
        if len(node.sessions) > 1:
            self.push_screen(SessionPicker(node.sessions),
                             lambda i: self._picked(node.sessions[i]) if i is not None else None)
            return
        tty, reason, name = self.snapshot.target(node.session, node.helper, node.sid, node.helper_sid)
        if tty is None:
            self.say(reason)
            return
        self.run_worker(lambda: self._do_jump(name, tty), thread=True, group="jump")

    def action_tell(self):
        """Type a message into the Claude Code prompt of the session the highlighted row is about.

        Which session that is comes from the row's `tell` and from nothing else on the row or around it
        (Snapshot.send_choices): the row's own session, a helper line's helper, a question's asker, an
        item's reporters, with a picker when there are several. A row that names no session by its ID
        refuses, and so does a row the list itself put under the cursor in place of one that went away.
        What is running in the tab is checked again when the message is sent (send.deliver)."""
        lst = self.current
        node = lst.current()
        if self.snapshot is None:
            self.say("still loading")
        elif node is None or not node.tell:
            self.say("t works on a session, question or to-do row")
        elif lst.displaced:
            lst.displaced = False
            self.say("the highlighted row changed; check it, then press t again")
        else:
            choices = self.snapshot.send_choices(node)
            if os.environ.get("FLEETWATCH_DEMO"):
                self.say("; ".join(c["reason"] or "demo: t would send to %s" % c["name"] for c in choices))
            elif len(choices) == 1:
                self._tell(choices[0], node)
            else:
                sids = [c["sid"] for c in choices if c["tty"] is not None]
                labels = [self._choice_label(c, sids) for c in choices]
                self.push_screen(SessionPicker(labels, "Tell which session?"), lambda i: self._tell_picked(i, node))

    def action_review(self):
        """Ctrl-T on a row: send the row's session the review message (the target `t` would pick, by its
        session ID), then jump to its tab."""
        lst = self.current
        node = lst.current()
        if self.review_busy:
            self.say(self.REVIEW_BUSY)
        elif self.snapshot is None:
            self.say("still loading")
        elif node is None or not node.tell:
            self.say("Ctrl-T works on a session, question or to-do row")
        elif lst.displaced:
            lst.displaced = False
            self.say("the highlighted row changed; check it, then press Ctrl-T again")
        else:
            choices = self.snapshot.send_choices(node)
            if os.environ.get("FLEETWATCH_DEMO"):
                self.say("; ".join(c["reason"] or "demo: Ctrl-T would send to %s" % c["name"] for c in choices))
            elif len(choices) == 1:
                self._review(choices[0], node)
            else:
                sids = [c["sid"] for c in choices if c["tty"] is not None]
                labels = [self._choice_label(c, sids) for c in choices]
                self.push_screen(SessionPicker(labels, "Ask which session to review?"),
                                 lambda i: self._review_picked(choices[i]) if i is not None else None)

    def _review_picked(self, choice):
        sid, tty, name = choice["sid"], choice["tty"], choice["name"]
        if tty is None:
            current_tty, _, _ = self.snapshot.send_target(sid, name)
            self.say("%s's terminal or state changed; pick again" % name if current_tty else choice["reason"])
            return
        if self.claim_review():
            self.run_worker(lambda: self._do_review(sid, name, tty, name, picked=choice["rec"]), thread=True,
                            group="jump")

    def _review(self, choice, node):
        """Jump to the single session that was asked, or use Enter's destination when it has no tab."""
        if not self.claim_review():
            return
        sid, tty, name = choice["sid"], choice["tty"], choice["name"]
        refusal = choice["reason"]
        shown = name
        if tty is None:
            tty, shown = self._review_fallback(node, sid)
        if tty is None:
            self.release_review()
            self.say(refusal)
            return
        self.run_worker(lambda: self._do_review(sid, name, tty, shown, refusal=refusal), thread=True, group="jump")

    def _review_fallback(self, node, sid):
        if node.resume or not sid:
            return None, None
        snap = self.snapshot
        own = node.helper_sid if node.helper else node.sid
        if sid == own and (node.session or node.helper):
            tty, _, shown = snap.target(node.session, node.helper, node.sid, node.helper_sid)
            return tty, shown
        if node.todo and len(node.sessions) <= 1:
            # To-do rows carry the reporter in tell and show the item under its top-level session.
            helper = snap.helpers_by_sid.get(sid)
            parent = helper and helper.get("parent")
            if parent and data.clean(parent["name"]) == node.session and (not node.sid or parent["sessionId"] == node.sid):
                tty, _ = snap._tty(parent, node.session)
                return tty, node.session
        return None, None

    def _choice_label(self, choice, sids):
        """A picker line. Where the text would go comes first, so it stays in view when the line is cut."""
        if choice["tty"] is None:
            return "no send · %s" % choice["reason"]
        return "%s  %s  %s" % (send_where(choice["tty"], choice["sid"], sids), choice["name"],
                               resume.short_folder(choice["rec"].get("cwd"), 40))

    def _tell_picked(self, index, node):
        if index is not None and self.snapshot is not None:
            self._tell(self.snapshot.send_choices(node)[index], node)

    def _tell(self, choice, node):
        if choice["tty"] is None:
            self.say(choice["reason"] + ("; Enter resumes it" if node.resume and "not running" in choice["reason"] else ""))
            return
        rec, tty, name = choice["rec"], choice["tty"], choice["name"]
        pid, sid, question = rec["pid"], rec["sessionId"], node.question
        paths = self.paths or data.default_paths()
        worded = self.snapshot.question_text(question) if question is not None and self.snapshot else None

        def check():
            # The box answers one question as it was worded when the box opened; if that question has been
            # answered, withdrawn or reworded since, the text no longer has the subject the user saw.
            if question is not None:
                now = self.snapshot.question_text(question) if self.snapshot else None
                if now is None:
                    return "that question is no longer asked; Esc closes this, then pick a row again"
                if now != worded:
                    return "that question was reworded since this box opened; Esc closes this, then read it again"
            return None
        about = " ".join(node.head.plain[node.hang:].split()) if question is not None else None
        self.push_screen(
            SendScreen(name, send_where(tty, sid, self.snapshot.send_records), resume.short_folder(rec.get("cwd"), 70),
                       lambda text: send.deliver(name, pid, sid, tty, text, paths,
                                                 **({"terminal_pid": rec["terminal_pid"], "job_id": rec["job_id"]}
                                                    if rec.get("terminal_pid") is not None else {})), about, check),
            lambda sent: self.say("sent to %s" % name) if sent else None)

    def offer_reopen(self, name, sid):
        """Enter on a session that has ended: confirm, then open it as `o` does on the Resume tab.
        `sid` is the row's own session ID, None when its status file named none."""
        if self.resume_data is None:
            self.say("fleetwatch is still reading the Resume list; try again in a moment")
            return
        held = self.snapshot.held if self.snapshot else {}
        entries = resume.mark_held(self.resume_data.entries(), held)
        entry = next((e for e in entries if sid and e["sid"] == sid), None)
        if entry is None and sid is None:
            entry = next((e for e in entries if e["name"].casefold() == name.casefold()), None)
        if entry is None:
            self.say("%s is not on the Resume list, so fleetwatch can't reopen it; prune it with P if it's finished" % name)
            return
        if entry["held"]:
            self.say("%s is still running, so fleetwatch won't reopen it" % name)
            return
        tags = resume.tags(entry)
        if "no transcript" in tags:
            self.say("%s has no transcript in the projects folder or the archive, so fleetwatch can't reopen it" % name)
            return
        if "folder gone" in tags or "folder unusable" in tags:
            self.say("%s: its folder is %s, so fleetwatch can't reopen it" % (
                name, "gone" if "folder gone" in tags else "unusable"))
            return
        sid = entry["sid"]

        def chosen(yes):
            if yes:
                self.resume_rows.setdefault(sid, entry)
                self.start_resume(sid, False)
        self.push_screen(ReopenScreen(name), chosen)

    def _picked(self, name):
        if name is None or self.snapshot is None:
            return
        tty, reason, shown = self.snapshot.target(name)
        if tty is None:
            self.say(reason)
            return
        self.run_worker(lambda: self._do_jump(shown, tty), thread=True, group="jump")

    def action_enter(self):
        node = self.current.current()
        if self.active == views.SETTINGS_TAB:
            self.edit_setting()
        elif node is not None and node.index and not node.section:
            self.go_to_index_owner(node.index)
        elif node is not None and node.watch and not node.section:
            self.go_to_watch_owner(*node.watch)
        elif node is not None and node.section:
            self.current.toggle()
        elif node is not None and node.resume:
            self.start_resume(node.resume, True)
        else:
            self.action_jump()

    def go_to_index_owner(self, name):
        """Enter on an index row: jump to its owner's tab, or resume the owner, by the same paths a session
        row and a Resume row use. With nobody to go to, say which command to run."""
        h = next((r for r in self.snapshot.indexes.rows if r.name == name), None) if self.snapshot else None
        if h is None:
            return
        found = self.index_owner(h)
        if found is None:
            command = ("fleetwatch index verify %s" % name if h.protection == "refused"
                       else "fleetwatch index refresh %s" % name)
            who = "no owner session" if not h.owner else "owner %s is not running and has nothing to resume" % h.owner
            self.say("%s for %s; from a terminal, run: %s" % (who, name, command))
            return
        self.go_to_owner(found)

    def go_to_watch_owner(self, sid, name):
        """Enter on a Watches row: the owner session, by the path an index row's owner takes."""
        found = self.owner_of(sid, name)
        if found is None:
            self.say("%s is not running and has nothing to resume; another session can take its watches over "
                     "by declaring them" % name)
            return
        self.go_to_owner(found)

    def go_to_owner(self, found):
        """Jump to a running owner's tab, or resume a stopped one; in the demo, only say which."""
        kind, sid, owner = found
        if os.environ.get("FLEETWATCH_DEMO"):
            self.say("demo: Enter would %s %s" % ("jump to" if kind == "running" else "resume", owner))
        elif kind == "running":
            tty, reason = self.snapshot.held_target(sid, owner)
            if tty is None:
                self.say(reason)
            else:
                self.run_worker(lambda: self._do_jump(owner, tty, True), thread=True, group="jump")
        else:
            entry = self.resume_owner_rows.get(sid)
            if entry is None:
                self.say("owner %s has no session entry to resume" % owner)
                return
            self.start_resume(sid, True, entry=entry)

    def _do_jump(self, name, tty, close_find=False):
        self.jump_calls.append(tty)
        ok, reason = iterm.jump_to_tty(tty)
        if ok and close_find:
            self.call_from_thread(self._close_find)
        self.call_from_thread(self.say, ("jumped to %s" % name) if ok
                              else unreachable(reason))

    # ---- resume and park

    def _jump_held(self, sid):
        e = self.resume_rows.get(sid)
        name = e["name"] if e else sid
        if self.snapshot is None or sid not in self.snapshot.held:
            self.say("%s is not running; Enter resumes it" % name)
            return
        tty, reason = self.snapshot.held_target(sid, name)
        if tty is None:
            self.say(reason)
            return
        self.run_worker(lambda: self._do_jump(name, tty, True), thread=True, group="jump")

    def action_new_window(self):
        node = self.current.current()
        if self.active != views.RESUME_TAB:
            self.say("o opens a session from the Resume tab (4)")
        elif node is None or not node.resume:
            self.say("no session is highlighted")
        else:
            self.start_resume(node.resume, False)

    def start_resume(self, sid, here, entry=None):
        """Enter or o on a row. The gate and any archive copy run off the UI thread."""
        e = entry if entry is not None else self.resume_rows.get(sid)
        if e is None:
            self.say("session %s has no entry to resume" % sid)
            return
        if self.resuming:
            return
        here = here and not resume.in_hotkey_window()
        opened = self.opened_at.get(sid)
        if opened is not None and time.monotonic() - opened < REOPEN_GUARD_SECONDS:
            self.say("%s was just opened in a new window" % e["name"])
            return
        self.resuming = True
        self.run_worker(lambda: self._run_resume(e, here), thread=True, exclusive=False, group="resume-go")

    def _run_resume(self, entry, here):
        try:
            ready = resume.prepare(entry, self.paths)
        except resume.Blocked as blocked:
            self.call_from_thread(self._resume_blocked, entry, blocked)
            return
        except Exception as exc:
            self.call_from_thread(self._resume_failed, "could not resume: %s" % (
                data.clean(exc)[:80] or type(exc).__name__))
            return
        if here:
            self.call_from_thread(self.exit, ready)
            return
        ok, info = resume.open_new_window(ready)
        self.call_from_thread(self._window_opened, ready, ok, info)

    def _resume_failed(self, message):
        self.resuming = False
        self.say(message)

    def _resume_blocked(self, entry, blocked):
        self.resuming = False
        if blocked.kind != "live":
            self.say(str(blocked))
            return
        tty, _ = self.snapshot.held_target(entry["sid"], entry["name"]) if self.snapshot else (None, None)
        if tty is None and blocked.record is not None:
            # A session that started since the last refresh is not in the snapshot's map yet.
            ttys = iterm.jump_context()
            tty = ttys["ttys"].get(blocked.record.get("pid"))
            tty = tty if ttys["iterm"] and tty in ttys["iterm"] else None

        def chosen(jump):
            if jump:
                self._close_find()
                self.run_worker(lambda: self._do_jump(entry["name"], tty), thread=True, group="jump")
        self.push_screen(StillRunningScreen(str(blocked), tty is not None), chosen)

    def _window_opened(self, entry, ok, info):
        self.resuming = False
        if not ok:
            self.say("could not reach iTerm2: %s" % info)
            return
        self.opened_at[entry["sid"]] = time.monotonic()
        self._close_find()
        notes = resume.notes_for(entry)
        self.say("opened %s in a new window%s" % (entry["name"], ". " + notes[-1] if notes else ""))
        self._reload_parked()

    def _reload_parked(self):
        """Pick up a change to the parked file now, without waiting for the next scan."""
        if self.resume_data is None:
            return
        try:
            self.resume_data.parked = park.load()
        except park.ParkedError as exc:
            self.say(str(exc))
            return
        self.rebuild_resume()
        self.update_sortlines()
        self.query_one(TabBar).update_tabs(self.tab_counts(), self.active)

    def _row_session(self):
        """(sessionId, name) of the highlighted row on any tab, else (None, None)."""
        node = self.current.current()
        if node is None:
            return None, None
        if node.resume:
            e = self.resume_rows.get(node.resume)
            return (node.resume, e["name"]) if e else (None, None)
        if node.sid:
            # A session that is not running has no live row; its status file may still name its id.
            return node.sid, node.session
        if node.session and self.snapshot is not None:
            rec = self.snapshot.record_for(None, node.session)
            if rec is not None and rec.get("sessionId"):
                return rec["sessionId"], node.session
        return None, None

    def action_park(self):
        if self.active == views.SETTINGS_TAB:
            self.preview_setting()
            return
        sid, name = self._row_session()
        if sid is None:
            self.say("no session is highlighted")
            return
        try:
            note = data.clean(park.load().get(sid, {}).get("note") or "")
        except park.ParkedError as exc:
            self.say(str(exc))
            return

        def chosen(text):
            if text is None:
                return
            try:
                saved = park.park(sid, name, text)
            except (park.ParkedError, OSError) as exc:
                self.say("could not park: %s" % (data.clean(exc)[:80] or type(exc).__name__))
                return
            self.say("parked %s%s" % (name, ": " + saved if saved else ""))
            self._reload_parked()
        self.push_screen(ParkScreen(name, note), chosen)

    def action_unpark(self):
        node = self.current.current()
        if self.active == views.TODO_TAB or (node is not None and node.todo):
            self.action_toggle_held()
            return
        sid, name = self._row_session()
        if sid is None:
            self.say("no session is highlighted")
            return
        try:
            gone = park.unpark(sid)
        except (park.ParkedError, OSError) as exc:
            self.say("could not unpark: %s" % (data.clean(exc)[:80] or type(exc).__name__))
            return
        self.say(("unparked %s" if gone is not None else "%s is not parked") % name)
        self._reload_parked()

    # ---- snooze and done

    def _owned_status_item(self, owner, source):
        """Find one item by its recorded owner while the status lock is held."""
        sid, name, identity = owner
        matches = []
        for path in glob.glob(os.path.join(self.paths["status"], "*.json")):
            try:
                doc = data.load_json(path)
            except (OSError, ValueError):
                continue
            if not isinstance(doc, dict) or doc.get("sessionId") != sid or doc.get("session") != name:
                continue
            entries = doc.get("questions" if source == "question" else "upcoming")
            if not isinstance(entries, list):
                continue
            if source == "question":
                # Each entry's identity on its own, so the index is the raw list's: questions_of skips blanks.
                indices = [i for i, entry in enumerate(entries)
                           if any(key == identity for _text, _since, key in data.questions_of([entry]))]
            else:
                indices = [i for i, item in enumerate(entries)
                           if isinstance(item, dict) and item.get("id") == identity]
            matches.extend((path, doc, i) for i in indices)
        return matches[0] if len(matches) == 1 else None

    def _write_hold_file(self, owner, field, value):
        sid = owner[0]
        with write_status.locked(self.paths["status"]):
            found = self._owned_status_item(owner, "todo")
            if found is None:
                return False
            path, doc, index = found
            item = doc["upcoming"][index]
            item.pop("snoozed_until", None)
            item.pop("done_at", None)
            if field:
                item[field] = value
            write_status.write_document_at(path, doc, sid)
            return True

    def _write_hold(self, keys, field, value):
        """Write only uniquely attributed items; keep a local hold when any owner refuses."""
        failed = []
        for key in keys:
            owner = self.holds.owners.get(key)
            written = False
            if owner and self.paths and self.paths.get("status"):
                try:
                    written = self._write_hold_file(owner, field, value)
                except (write_status.StatusError, OSError, ValueError):
                    pass
            if not written:
                failed.append(key)
                continue
            self.holds.clear((key, self.holds.aliases.get(key)))
            sid, name, item_id = owner
            pending = [rec for group in self.snapshot.sections.values() for rec in group] + list(self.snapshot.stale)
            seen = set()
            while pending:
                rec = pending.pop()
                if id(rec) in seen:
                    continue
                seen.add(id(rec))
                pending.extend(rec.get("children", ()))
                if rec.get("terminal_record"):
                    pending.append(rec["terminal_record"])
                sf = rec.get("status") or {}
                if sf.get("sessionId") == sid and sf.get("session") == name:
                    for item in sf.get("upcoming", []):
                        if isinstance(item, dict) and item.get("id") == item_id:
                            item.pop("snoozed_until", None)
                            item.pop("done_at", None)
                            if field:
                                item[field] = value
        return failed

    def action_toggle_held(self):
        """u on a to-do: show or hide the snoozed and done items."""
        self.show_held = not self.show_held
        self.rebuild()
        self.update_sortlines()
        self.query_one(TabBar).update_tabs(self.tab_counts(), self.active)
        self.update_footer()
        if not self.snapshot or not self.snapshot.view["held"]:
            self.say("nothing is snoozed or done")

    def _holds_changed(self, message):
        self.state["holds"] = self.holds.as_dict()
        self._save_state()
        snap = self.snapshot
        snap.derive(self.holds)
        self.rebuild()
        self.update_sortlines()
        self.show_header()
        self.show_radar()
        self.query_one(TabBar).update_tabs(self.tab_counts(), self.active)
        self.update_footer()
        self.say(message)

    def _todo_row(self, verb):
        node = self.current.current()
        if node is None or not node.todo or not node.todo[0]:
            self.say("%s works on a to-do: highlight one on Your to-dos or a task on Needs you" % verb)
            return None
        return node

    def _question_owner(self, node):
        if not node.question or not node.tell or not node.tell[0][0]:
            return None
        sid = node.tell[0][0]
        pending = [rec for group in self.snapshot.sections.values() for rec in group] + list(self.snapshot.stale)
        seen = set()
        while pending:
            rec = pending.pop()
            if id(rec) in seen:
                continue
            seen.add(id(rec))
            pending.extend(rec.get("children", ()))
            if rec.get("terminal_record"):
                pending.append(rec["terminal_record"])
            sf = rec.get("status") or {}
            if data.ident(rec) == node.question[0] and sf.get("sessionId") == sid and sf.get("session"):
                matching = [text for text, _since, key in data.questions_of(sf.get("questions"))
                            if key == node.question[1]]
                if len(matching) == 1:
                    return (sid, sf["session"], node.question[1]), matching[0]
        return None

    def _write_conversion_file(self, owner, source, due=None):
        """Convert the one item `owner` names in place. `updated` is the owner's own promise under
        cadence_min, so this write leaves it alone, as _write_hold_file does."""
        sid = owner[0]
        with write_status.locked(self.paths["status"]):
            found = self._owned_status_item(owner, source)
            if found is None:
                raise write_status.StatusError("item no longer has one owning status file", 2)
            path, doc, index = found
            # ensure_ids keeps every entry in its place, so the index still names the found item.
            write_status.ensure_ids(doc)
            message = status.convert_at(doc, source, index, due)
            write_status.write_document_at(path, doc, sid)
            return message

    def _shows_questions(self, owner):
        """Whether a question in the owner's file would show on Needs you: its file is read by a
        session row (data.make_row), not only by a row for a session that is not running."""
        sid, name, _item = owner
        for key in ("needs", "questions", "quiet", "working", "idle"):
            for rec in self.snapshot.sections.get(key, ()):
                if rec.get("parent") is not None or data.looks_generated(rec):
                    continue
                for src in [rec] + ([rec["terminal_record"]] if rec.get("terminal_record") else []) + rec.get("children", []):
                    sf = src.get("status") or {}
                    if not src.get("file_only") and sf.get("sessionId") == sid and sf.get("session") == name:
                        return True
        return False

    def action_convert(self):
        node = self.current.current()
        if self.active not in (0, views.TODO_TAB) or node is None or (not node.question and not node.todo):
            self.say("v works on a question or to-do on Needs you or Your to-dos")
            return
        if not self.paths or not self.paths.get("status"):
            self.say("no status folder is known; convert with fleetwatch status")
            return
        if node.held:
            self.say("unsnooze or un-done it first (u shows held items)")
            return
        if node.question:
            question = self._question_owner(node)
            if question is None:
                self.say("could not identify the question's owning status file")
                return
            owner, what = question

            def chosen(until):
                if until is None:
                    return
                due = datetime.fromtimestamp(until, data.LOCAL_TZ).date().isoformat()
                try:
                    message = self._write_conversion_file(owner, "question", due)
                except (write_status.StatusError, OSError, ValueError) as exc:
                    self.say("could not convert: %s" % data.clean(str(exc))[:80])
                    return
                self.refresh_now()
                self.say(message)

            self.push_screen(SnoozeScreen(what, time.time(), title="Due date for", allow_today=True), chosen)
            return
        # A Needs-you task converts only what its own row's sessions reported; Your to-dos merges every
        # session's copy of an item into one row, so that row may name several.
        keys = node.own_keys if node.own_keys is not None else node.todo[0]
        owners = [self.holds.owners.get(key) for key in keys]
        sessions = {owner[:2] if owner else ("key", key) for key, owner in zip(keys, owners)}
        if len(sessions) > 1:
            self.say("this row combines %d sessions' items. Use Needs you or fleetwatch status." % len(sessions))
            return
        if len(keys) > 1:
            self.say("this row combines %d items. Use fleetwatch status todo to-question ID." % len(keys))
            return
        # An item without an ID uses its legacy content key as its only hold key.
        if keys and self.holds.aliases.get(keys[0]) == keys[0]:
            self.say("v needs a to-do ID. Ask the session to report this item with an ID.")
            return
        if not keys or owners[0] is None:
            self.say("could not identify the to-do's owning status file")
            return
        if not self._shows_questions(owners[0]):
            self.say("its session is not running; its questions would not show")
            return
        try:
            message = self._write_conversion_file(owners[0], "todo")
        except (write_status.StatusError, OSError, ValueError) as exc:
            self.say("could not convert: %s" % data.clean(str(exc))[:80])
            return
        self.refresh_now()
        self.say(message)

    def action_snooze(self):
        node = self._todo_row("S")
        if node is None:
            return
        keys, what = node.todo
        if node.held:
            refused = self._write_hold(keys, None, None)
            self.holds.clear(tuple(keys) + tuple(self.holds.aliases.get(k) for k in keys))
            if refused and any(self.holds.reported.get(k) for k in keys):
                self._holds_changed("could not clear status hold: %s" % what)
            else:
                self._holds_changed("back on your list: %s" % what)
            return

        def chosen(until):
            if until is None:
                return
            day = datetime.fromtimestamp(until, data.LOCAL_TZ).date().isoformat()
            local_only = self._write_hold(keys, "snoozed_until", day)
            if local_only:
                self.holds.snooze(local_only, until)
            when = datetime.fromtimestamp(until, data.LOCAL_TZ).strftime("%a %b %-d")
            self._holds_changed("%ssnoozed until %s: %s" % ("local only: " if local_only else "", when, what))
        due = node.due.astimezone(data.LOCAL_TZ).date() if node.due else None
        self.push_screen(SnoozeScreen(what, time.time(), due), chosen)

    def action_done(self):
        node = self._todo_row("x")
        if node is None:
            return
        keys, what = node.todo
        if node.held:
            refused = self._write_hold(keys, None, None)
            self.holds.clear(tuple(keys) + tuple(self.holds.aliases.get(k) for k in keys))
            if refused and any(self.holds.reported.get(k) for k in keys):
                self._holds_changed("could not clear status hold: %s" % what)
            else:
                self._holds_changed("back on your list: %s" % what)
            return
        local_only = self._write_hold(keys, "done_at", datetime.now().astimezone().isoformat(timespec="seconds"))
        if local_only:
            self.holds.done(local_only)
        self._holds_changed("%smarked done: %s" % ("local only: " if local_only else "", what))

    def action_details(self):
        if self.active != views.RESUME_TAB:
            self.say("i shows the details of a row on the Resume tab (4)")
            return
        node = self.current.current()
        e = self.resume_rows.get(node.resume) if node is not None and node.resume else None
        if e is None:
            self.say("no session is highlighted")
            return
        self.push_screen(DetailScreen(views.resume_details(e, time.time())))

    def action_prune(self):
        if self.snapshot is None:
            self.say("still loading")
            return
        self.push_screen(PruneScreen(self.snapshot.prune_plan), lambda chosen: chosen and self._start_prune(chosen))

    def _start_prune(self, plan):
        self.say("pruning %d status files…" % len(plan.candidates))
        self.run_worker(lambda: self._run_prune(plan), thread=True, exclusive=False, group="prune")

    def _run_prune(self, plan):
        try:
            moved, skipped = prune.apply(plan, self.prune_clock())
        except Exception as exc:
            self.call_from_thread(self.say, "prune failed: %s" % (data.clean(exc)[:80] or type(exc).__name__))
            return
        self.call_from_thread(self._prune_done, moved, skipped)

    def _prune_done(self, moved, skipped):
        self.say("pruned %d status files%s" % (len(moved), ", skipped %d" % len(skipped) if skipped else ""))
        self.refresh_now()

    async def action_quit(self):
        self.exit()

    async def action_quit_now(self):
        self.exit()


def gather_jump(paths, window_s, horizon, state_path=None):
    """What the live-session finder needs and nothing else: the registry's records, the groups, the saved
    holds (so its counts are the board's) and the iTerm2 tab map. No indexes, watches, persona health,
    held map or prune plan, and nothing is written, the holds included."""
    warnings = []
    now = time.time()
    records = data.build_records(paths, now, warnings)
    sections, stale = data.classify(records, now, window_s, True)
    groups, cfg_warning = config.load_groups()
    snap = Snapshot(sections, stale, now, warnings, horizon, iterm.jump_context(use_cache=True), groups, cfg_warning,
                    look_ahead=settings.look_ahead_days())
    state, _ = config.load_state(state_path)
    snap.derive(holds.Holds(state.get("holds")))
    return snap


class JumpApp(ReviewGate, App):
    """`fleetwatch jump`: the live-session finder alone. Enter jumps to the session's iTerm2 tab and exits;
    Esc or Ctrl-C exits without jumping. The finder is on screen before the sessions load, so typing
    can begin at once.

    The iTerm2 hotkey window hides when it loses focus, or on its own hotkey, and the process keeps
    running behind it. So each time the terminal reports focus coming back, the sessions and the iTerm2
    tab map are read again; without that a reopened window would offer the sessions and the failed tab
    lookup of the first time it opened."""

    BINDINGS = [Binding("ctrl+c", "quit_now", show=False, priority=True)]

    def __init__(self, loader, paths=None, **kw):
        if os.environ.get("NO_COLOR") == "":
            del os.environ["NO_COLOR"]           # no-color.org: an empty value means color on; Textual reads it as off
        super().__init__(ansi_color=True, **kw)
        self.loader = loader
        self.paths = paths or data.default_paths()
        self.snapshot = None
        self.jump_calls = []
        self.loaded = False
        self.reading = False

    def on_mount(self):
        self.event_loop = asyncio.get_running_loop()
        self.push_screen(FindScreen([], waiting=True, classes="-window"), lambda _: self.exit())
        self.reload()

    def background(self, work):
        """Run work on a daemon thread, not a Textual thread worker: those run in the event loop's default
        executor, which asyncio.run (under App.run) joins on the way out, so Esc or Ctrl-C would wait for
        a slow `claude agents --json`. A daemon thread does not hold up the exit, and deliver() drops
        what it hands back afterwards."""
        threading.Thread(target=work, daemon=True).start()

    def deliver(self, callback, *args):
        """From a background thread: run callback on the app, unless the app is leaving or gone."""
        if self._exit:
            return
        try:
            self.call_from_thread(callback, *args)
        except RuntimeError:
            pass

    def on_app_focus(self, event):
        """The terminal reports focus coming back (xterm focus reporting, which Textual turns on)."""
        self.reload()

    def reload(self):
        """Read the sessions and the iTerm2 tab map; a read already under way stands for this one."""
        if self.reading:
            return
        self.reading = True
        self.background(self._load)

    def _load(self):
        try:
            snap = self.loader()
        except Exception as exc:
            self.deliver(self._failed, exc)
            return
        self.deliver(self._loaded, snap)

    def _failed(self, exc):
        self.reading = False
        self.say("could not read sessions: %s" % (data.clean(exc)[:80] or type(exc).__name__))

    def _loaded(self, snap):
        self.snapshot, self.loaded, self.reading = snap, True, False
        if isinstance(self.screen, FindScreen):
            self.screen.fade_note()
            self.screen.set_entries(find_entries(snap))

    def say(self, text, keep=False):
        """`keep` makes the note a reason that outlives a reload; the next key press clears it."""
        if isinstance(self.screen, FindScreen):
            self.screen.note(text, keep)

    def refuse(self, text, review=False):
        """Say why nothing happened, and end the review request in flight when `review` says one was."""
        if review:
            self.release_review()
        self.say(text, True)

    def find_jump(self, name, sid=None, review=False):
        if self.snapshot is None:
            if review:
                self.release_review()
            self.say("still loading")
            return
        if self.snapshot.jump.get("iterm") is None:
            # The tab lookup failed when the sessions were read; iTerm2 may answer now.
            self.background(lambda: self._look_up_tabs(name, sid, review))
            return
        self._jump_to(name, sid, review)

    def find_review(self, name, sid=None):
        """Ctrl-T: send the session the review message, then jump to it. One request at a time: the flag is
        taken before the tab lookup, which can be slow, and held until the jump is over."""
        if self.claim_review():
            self.find_jump(name, sid, True)

    def _look_up_tabs(self, name, sid, review):
        try:
            ctx = iterm.jump_context()
        except Exception as exc:
            self.deliver(self.refuse, unreachable(data.clean(exc)[:80] or type(exc).__name__), review)
            return
        self.deliver(self._tabs_found, ctx, name, sid, review)

    def _tabs_found(self, ctx, name, sid, review):
        self.snapshot.jump = ctx
        if isinstance(self.screen, FindScreen):
            self.screen.set_entries(find_entries(self.snapshot))
        self._jump_to(name, sid, review)

    def _jump_to(self, name, sid, review=False):
        tty, reason, shown = self.snapshot.target(name, sid=sid)
        if tty is None:
            self.refuse(reason, review)
            return
        self.background(lambda: self._do_jump(tty, (sid, name) if review else None))

    def _do_jump(self, tty, review=None):
        """Jump to the tab, after sending the review message first when `review` is (session ID, name).
        The window leaves after a jump, except when the message was refused, which stays open to say why,
        and when the setting was not used, which stays WARNING_HOLD_S so the warning can be read."""
        sent, note, warning = True, None, None
        try:
            if review is not None:
                sent, note, warning = review_send(self.snapshot, self.paths, *review, tty)
            self.jump_calls.append(tty)
            ok, reason = iterm.jump_to_tty(tty)
            if not ok:
                self.deliver(self.say, unreachable(reason) + ("; " + note if note else ""), True)
            elif not sent:
                self.deliver(self.say, "jumped; " + note, True)
            elif warning:
                self.deliver(self.say, "jumped; " + note, True)
                time.sleep(WARNING_HOLD_S)
                self.deliver(self.exit)
            else:
                self.deliver(self.exit)
        finally:
            if review is not None:
                self.release_review()

    async def action_quit_now(self):
        self.exit()


# How long `fleetwatch jump` stays open after a successful Ctrl-T that had to use the default message.
WARNING_HOLD_S = 2.0


def request_exit(app):
    """App.exit, scheduled on the app's loop from any thread without waiting for it."""
    loop = getattr(app, "event_loop", None)
    if loop is not None:
        loop.call_soon_threadsafe(app.exit)


def run_jump(paths, window_s=None, horizon=data.DEFAULT_HORIZON_DAYS):
    """Run the jump finder; returns when a session was jumped to or the person left."""
    window_s = window_s or data.parse_window("24h")
    app = JumpApp(lambda: gather_jump(paths, window_s, horizon), paths=paths)
    guard = hangup.Guard(lambda: request_exit(app), sys.__stdout__.fileno())
    guard.install()
    try:
        app.run()
    finally:
        guard.stop()
    return 0


def run(paths, window_s, horizon, interval):
    """Run the app. Returns the entry to resume in this terminal, once the terminal is restored.
    SIGTERM, SIGHUP and a terminal that goes away end it (fleetwatch.hangup)."""
    app = FleetwatchApp(lambda: gather(paths, window_s, horizon), interval, paths=paths)
    guard = hangup.Guard(lambda: request_exit(app), sys.__stdout__.fileno())
    guard.install()
    try:
        return app.run()
    finally:
        guard.stop()
