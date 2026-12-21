"""fleetwatch tab models: the tabs as trees of folding nodes. Rich Text only, never markup."""
from dataclasses import dataclass, field
from datetime import datetime

from rich.text import Text

from collections import Counter

from .config import OTHER
from .data import (ITEM_MARKER, LOCAL_TZ, TASK_KINDS, address, ago, build_view, clean,
                   date_label, day, dedup_key,
                   due_label, has_overdue, ident, items_of, plural, short_name, short_name_with, suffix_pattern,
                   silent_text, task_label, timeline_rows)
from .index_health import problem_rows
from . import settings, settings_edit
from .providers import format_counts
from .resume import home_folder, left_off, short_folder, tags, usable_folder
from .write_status import shown

RED = "bold red"
DIM = "dim"
BREAKDOWN_KINDS = ("prompt", "silent", "question", "overdue", "today", "todo")
NEEDS_FILTERS = (("urgent", "u"), ("overdue", "o"), ("due today", "d"),
                 ("blocked", "b"), ("health", "h"),
                 ("questions", "q"), ("to-dos", "t"), ("all", "a"))
_FILTER_CHOICES = (
    NEEDS_FILTERS,
    (("overdue", "o"), ("due today", "d"), ("this week", "w"),
     ("later", "l"), ("undated", "n"), ("check-ins", "c"), ("held", "h"), ("all", "a")),
    (("working", "w"), ("idle", "i"), ("quiet", "q"), ("needs you", "n"),
     ("not running", "r"), ("personas", "p"), ("helpers", "h"), ("all", "a")),
    (("can resume here", "c"), ("folder missing", "f"), ("archived only", "r"),
     ("named", "n"), ("unnamed", "u"), ("last 24 hours", "h"),
     ("last 7 days", "d"), ("hidden", "x"), ("all", "a")),
    (("problems", "p"), ("refreshing", "r"), ("healthy", "h"),
     ("protected groups", "g"), ("all", "a")),
    (("changed from default", "c"), ("all", "a")),
)


def filter_row(tab, choice, row, now):
    """Whether a tab's source row belongs to one option."""
    for label, _key, predicate in FILTERS[tab]:
        if label == choice:
            return predicate(row, now)
    raise ValueError(choice)


def _row_matches(tab, choice, row, now):
    if choice == "all":
        return True
    if tab == TODO_TAB:
        if choice == "held":
            return False
        slot = time_slot(row, now) if row["due"] is not None else "undated"
        return {"overdue": slot == "overdue", "due today": slot == "today",
                "this week": slot in ("today", "tomorrow") or slot.startswith("d"),
                "later": slot in ("month", "later"), "undated": slot == "undated",
                "check-ins": row["kind"] == "checkin"}[choice]
    if tab == SESSIONS_TAB:
        if choice == "helpers":
            return bool(row["r"]["children"])
        return {"working": bool(row["working"] and not row["quiet"]),
                "idle": bool(session_state(row)[0] == "idle"),
                "quiet": bool(row["quiet"]),
                "needs you": bool(row["qs"] or row["tasks"] or row["stuck"] is not None
                                  or row["helper_stuck"] or row.get("silent") is not None),
                "not running": not row["r"]["live"],
                "personas": bool(row["persona"])}[choice]
    if tab == RESUME_TAB:
        return {"can resume here": bool(row["path"] and row["folder_ok"] and usable_folder(row["cwd"])
                                        and not row["held"] and (row["last"] is None
                                                               or now - row["last"] >= 60)),
                "folder missing": bool(row["path"] and not row["folder_ok"]),
                "archived only": bool(row["archived"]),
                "named": bool(row.get("named")), "unnamed": not row.get("named"),
                "last 24 hours": row["last"] is not None and 0 <= now - row["last"] <= 86400,
                "last 7 days": row["last"] is not None and 0 <= now - row["last"] <= 604800,
                "hidden": bool(row.get("hidden"))}[choice]
    if tab == INDEXES_TAB:
        return {"problems": bool(row.problems(now)),
                "refreshing": row.refresh_state in ("refreshing", "waiting"),
                "healthy": row.state == "ok" and not row.problems(now) and not row.refresh_state,
                "protected groups": row.protection in ("ok", "refused", "plain")}[choice]
    if tab == SETTINGS_TAB:
        return choice == "changed from default" and row.changed
    raise ValueError(choice)


# Each option carries the predicate used by row filtering and picker counts.
# Needs you keeps its child-row selection in filtered_needs.
FILTERS = tuple(tuple((label, key,
                       lambda row, now, tab=tab, choice=label:
                       bool(filtered_needs({"for_you": [row]}, choice)["for_you"])
                       if tab == 0 else _row_matches(tab, choice, row, now))
                      for label, key in options)
                for tab, options in enumerate(_FILTER_CHOICES))
BREAKDOWN_MARKERS = {"prompt": "!", "silent": "~", "question": "?", "overdue": "⏰", "today": "◷", "todo": "✎"}
TAB_TITLES = ("Needs you", "Your to-dos", "Sessions", "Resume", "Indexes", "Settings")
SHORT_TITLES = ("Needs", "To-dos", "Sessions", "Resume", "Indexes", "Settings")
SHORTER_TITLES = SHORT_TITLES[:-1] + ("Set",)       # keeps the real names at 80 columns with large counts
TINY_TITLES = ("Need", "Todo", "All", "Resume", "Idx", "Set")   # the labels must still fit 60 columns
EMPTY = ("Nothing waiting on you", "No to-dos for you", "No sessions found",
         "No custom-named session is parked or stopped", "No indexes are registered",
         "No option can be edited here")
TODO_TAB = 1
SESSIONS_TAB = 2
RESUME_TAB = 3
INDEXES_TAB = 4
SETTINGS_TAB = 5

# How the To-dos tab is grouped: by when it is due (the default), by project folder, or not at all.
TODO_GROUPS = ("time", "folder", "none")
# Sub-groups inside a time group run in this order.
TIME_KINDS = ("deadline", "deploy", "meeting", "milestone", "todo", "checkin")
WEEK_DAYS = 7          # "the next 7 days": tomorrow through today + 7

# Per tab: (id, label shown as "sorted by: <label>"). The first entry is the default.
SORTS = (
    (("oldest", "oldest question"), ("count", "most questions"),
     ("recent", "most recently updated"), ("name", "name")),
    (("date", "date"), ("overdue", "most overdue first"), ("session", "session")),
    (("recent", "last activity"), ("name", "name")),
    (("recent", "last active"), ("name", "name")),
    (("name", "name"), ("problems", "problems first")),
    (("listed", "listed order"),),
)


def sort_id(tab, wanted):
    """The sort id to use for a tab: the wanted one when it exists there, else the default."""
    ids = [i for i, _ in SORTS[tab]]
    return wanted if wanted in ids else ids[0]


def next_sort(tab, current):
    ids = [i for i, _ in SORTS[tab]]
    return ids[(ids.index(sort_id(tab, current)) + 1) % len(ids)]


def sort_label(tab, current):
    return dict(SORTS[tab])[sort_id(tab, current)]


class Grouping:
    """Which group each top-level session is in, and the order groups are shown."""

    def __init__(self, by_name, order, fallback=None):
        self.by_name, self.order, self.fallback = dict(by_name), list(order), fallback

    def of(self, name):
        # A session with no live row (only a status file) has no folder to match;
        # `fallback` still applies the overrides pinned to its name.
        if name in self.by_name:
            return self.by_name[name]
        return self.fallback(name) if self.fallback else OTHER

    def present(self, names):
        seen = {self.of(n) for n in names}
        return [g for g in self.order if g in seen] + sorted(seen - set(self.order))


@dataclass
class Node:
    key: str
    head: Text
    body: list = field(default_factory=list)       # [(label Text, text Text)] shown when open
    children: list = field(default_factory=list)   # nested Nodes shown when open
    start_open: bool = False
    session: str = None                            # cleaned name of the owning top-level session
    helper: str = None                             # a helper session this row is about; its own tab first
    sid: str = None                                # sessionId of the owning top-level session; Enter and p go by it
    helper_sid: str = None                         # sessionId of the helper a helper row is about
    ended: bool = False                            # a Needs-you row for a session that is not running
    # Where `t` may type: (sessionId or None, name, running) of each session whose own data made this row,
    # from data.address or data.reporter where that data is read. `t` goes by this and by nothing else on
    # the row: not `session`, `helper`, `sid` or the row's place. Empty on a row that is about no session.
    tell: tuple = ()
    question: tuple = None                         # a question row: (who asked it, which question), data's q_keys
    sessions: list = field(default_factory=list)   # every session holding a merged item (a picker when > 1)
    section: bool = False                          # a header: Enter folds it, nothing to jump to
    sort: tuple = ()                               # coarse rank that stabilise() keeps rows within
    hang: int = 0                                  # continuation lines of the head indent this much more
    resume: str = None                             # a Resume row: the sessionId it would bring back
    index: str = None                              # an Indexes row: the index name
    watch: tuple = None                            # a Watches row: (owner sessionId, owner name)
    head_shut: Text = None                         # shown instead of head while the row is closed
    head_forms: tuple = ()                         # candidate head Texts, widest first, picked to fit width
    todo: tuple = None                             # an item row: (hold keys, what), for snooze and done
    own_keys: tuple = None                         # a Needs-you task: the keys this row's sessions reported, for v
    due: object = None                             # local due date shown by the snooze calendar
    held: str = None                               # a hidden item shown on request: "snoozed" or "done"
    setting: tuple = None                          # a Settings row: (section, key) of its option
    changed: bool = False                          # the Settings value differs from its default

    @property
    def expandable(self):
        return bool(self.body or self.children)


def _key_part(value):
    if isinstance(value, tuple):
        return ":".join(_key_part(v) for v in value)
    if isinstance(value, str):
        return value.replace("%", "%25").replace(":", "%3A")
    return "%r" + _key_part(repr(value))      # no escaped string starts with %r


def node_key(kind, *parts):
    """The key of a row about a session: the row kind, then the identity of what the row shows.

    A session or helper goes in as its data.ident, never as its display name, and every part is escaped
    so that parts cannot run together. Two different rows therefore never share a key, whatever the
    sessions are named. The cursor, the folds and the row order are all kept by key, so a shared key
    would put the cursor on a row other than the one it is drawn on."""
    return ":".join([kind] + [_key_part(p) for p in parts])


def _row_text(parts):
    t = Text(no_wrap=False)
    for s, style in parts:
        if s:
            t.append(s, style=style or "")
    return t


def _due(row, now):
    return due_label(row, now) if row["due"] else "no date"


def _marker(_row):
    return ITEM_MARKER


def _oldest_question(x):
    """Age stamp of the session's oldest unanswered question: its since, else the file's updated time."""
    fallback = x["updated"] or 0
    return min([since if since is not None else fallback for _t, since, _tag in x["qs"]] or [fallback])


def _needs_key(sort, x):
    """Sort key of a Needs row. A session stuck on a prompt leads (it blocks work), then one
    with an overdue item of yours, under every sort."""
    over = 0 if has_overdue(x) else 1
    stuck = 0 if (x["stuck"] is not None or x["helper_stuck"]) else 1
    upd = x["updated"] or 0
    if sort == "count":
        return (stuck, over, -len(x["qs"]))
    if sort == "recent":
        return (stuck, over, -upd)
    if sort == "name":
        return (stuck, over, x["name"].casefold())
    return (stuck, over, _oldest_question(x))


def task_bits(x):
    """[(text, style)] for a folded row's tasks, in words: "1 overdue", "1 due today", "2 tasks" (the
    undated rest). Color alone never says overdue."""
    kinds = Counter(t["kind"] for t in x["tasks"])
    out = []
    if kinds["overdue"]:
        out.append(("%d overdue" % kinds["overdue"], RED))
    if kinds["today"]:
        out.append(("%d due today" % kinds["today"], ""))
    rest = len(x["tasks"]) - kinds["overdue"] - kinds["today"]
    if rest:
        out.append((plural(rest, "task"), ""))
    return out


PREVIEW_CHARS = 60


def question_preview(x, now):
    """The oldest unanswered question cut near PREVIEW_CHARS, then its age: the same text the open row
    lists, so a folded row shows nothing new."""
    if not x["qs"]:
        return None
    fallback = x["updated"] or 0
    text, since, _tag = min(x["qs"], key=lambda q: q[1] if q[1] is not None else fallback)
    stamp = since if since is not None else fallback
    if len(text) > PREVIEW_CHARS:
        cut = text[:PREVIEW_CHARS].rsplit(" ", 1)[0] if " " in text[:PREVIEW_CHARS] else text[:PREVIEW_CHARS]
        text = cut.rstrip(" ,;:.") + "…"
    return "%s · %s" % (text, ago(now - stamp))


def needs_nodes(view, now, sort="oldest"):
    nodes = []
    for x in sorted(view["for_you"], key=lambda x: (_needs_key(sort, x), x["updated"] or 0)):
        n_q = len(x["qs"])
        own, sid, gone = ident(x["r"]), x["r"].get("sessionId"), bool(x.get("gone"))
        base = node_key("needs", own)
        head = [(x["name"], "bold")]
        if x["persona"]:
            head.append((" (%s)" % x["persona"], ""))
        head.append(("  ", ""))
        bits = []
        if x.get("gone"):
            bits.append(("not running", DIM))
        elif x["stuck"] is None and not x.get("prompt_hidden"):
            bits.append(session_state(x))
        if x["stuck"] is not None:
            bits.append(("stuck on a prompt %s" % ago(x["stuck"]), RED))
        elif x["helper_stuck"]:
            bits.append(("a helper is stuck %s" % ago(x["helper_stuck"][0][1]), RED))
        if x.get("silent") is not None:
            bits.append(("silent %s" % ago(x["silent"] * 60), RED))
        if n_q:
            bits.append((plural(n_q, "question"), ""))
        bits += task_bits(x)
        if x.get("unnamed"):
            bits.append(("unnamed: /rename it", DIM))
        if x["updated"] is not None:
            bits.append(("updated %s" % ago(now - x["updated"]), DIM))
        for i, (s, style) in enumerate(bits):
            if i:
                head.append((" · ", DIM))
            head.append((s, style))
        kids = []
        if x.get("silent") is not None:
            kids.append(Node(node_key("needs", own, "silent"), _row_text(
                [("! ", RED), (silent_text(x), RED)]), session=x["name"], sid=sid, tell=(address(x["r"]),),
                hang=2))
        for c, secs in x["helper_stuck"]:
            cname = clean(c["name"])
            kids.append(Node(node_key("needs", own, "h", ident(c)), _row_text(
                [("! ", RED), ("helper %s stuck on a prompt %s" % (cname, ago(secs)), RED)]),
                session=x["name"], sid=sid, helper=cname, helper_sid=c.get("sessionId"), tell=(address(c),),
                hang=2))
        for t in x["tasks"]:
            label, red = task_label(t)
            kid = _row_text([(label + ": ", RED if red else DIM if t["kind"] == "undated" else ""),
                             (t["what"], RED if red else DIM if t["kind"] == "undated" else "")])
            kids.append(Node(node_key("needs", own, "t", t["id"]), kid, session=x["name"], sid=sid,
                             ended=gone, tell=tuple(t["owners"]), hang=2, todo=(tuple(t["keys"]), t["what"]),
                             due=t["due"], own_keys=tuple(t.get("own_keys", ()))))
        width = len(str(n_q))
        for i, (text, since, tag) in enumerate(x["qs"], 1):
            lead = "%*d. " % (width, i)
            t = Text(lead + text)
            if since is not None:
                t.append(" · %s" % ago(now - since), style=DIM)
            if tag:
                t.append(" [%s]" % tag, style=DIM)
            asker, asked = x["q_helpers"][i - 1], x["q_keys"][i - 1]
            # Keyed by who asked and which question, never by its number: when a question is answered,
            # the next one must not take over its key, and with it the cursor.
            kids.append(Node(node_key("needs", own, "q", asked), t, session=x["name"], sid=sid, helper=tag,
                             helper_sid=asker.get("sessionId") if asker else None,
                             tell=(x["q_tell"][i - 1],), question=asked, hang=len(lead)))
        node = Node(base, _row_text(head), children=kids, session=x["name"], sid=sid, ended=gone,
                    tell=(address(x["r"]),), sort=_needs_key(sort, x))
        preview = question_preview(x, now)
        if preview:
            node.head_shut = _row_text(head + [("\n" + preview, "")])
        nodes.append(node)
    return nodes


def filtered_needs(view, choice):
    """A Needs-only view with matching session rows and matching child items."""
    if choice == "all":
        return view
    rows = []
    for x in view["for_you"]:
        prompt = x["stuck"] is not None or bool(x["helper_stuck"]) or x.get("silent") is not None
        overdue = has_overdue(x)
        matches = {
            "urgent": overdue or prompt,
            "overdue": overdue,
            "due today": any(t["kind"] == "today" for t in x["tasks"]),
            "blocked": prompt,
            "health": False,
            "questions": bool(x["qs"]),
            "to-dos": bool(x["tasks"]),
        }
        if not matches[choice]:
            continue
        row = dict(x)
        if choice not in ("blocked", "urgent"):
            # Removing a prompt from the filter must not relabel a waiting session as idle.
            row.update(prompt_hidden=x["stuck"] is not None, stuck=None, helper_stuck=[], silent=None)
        kinds = {"urgent": {"overdue"}, "overdue": {"overdue"}, "due today": {"today"},
                 "blocked": set(), "questions": set(),
                 "to-dos": set(TASK_KINDS)}[choice]
        row["tasks"] = [t for t in x["tasks"] if t["kind"] in kinds]
        if choice != "questions":
            for key in ("qs", "q_helpers", "q_keys", "q_tell"):
                row[key] = []
        rows.append(row)
    return dict(view, for_you=rows)


def stabilise(nodes, previous):
    """Within equal rank, keep rows in the order the viewer saw them; new rows go after, oldest first.

    The Needs tab sorts ties by last update, which changes every few seconds for a busy session and
    would shuffle rows under the cursor on every refresh.
    """
    rank = {k: i for i, k in enumerate(previous)}
    order = {id(n): i for i, n in enumerate(nodes)}
    return sorted(nodes, key=lambda n: (n.sort, n.key not in rank,
                                        rank.get(n.key, 0) if n.key in rank else order[id(n)]))


def _item_node(prefix, row, now, datew):
    """One dated or undated item row: date, marker, what, session names."""
    names = "+".join(short_name(n) for n in row["sessions"])
    red = RED if row["red"] else ""
    lead = _due(row, now).ljust(datew) + " " + _marker(row) + " "
    parts = [(lead, red or DIM if not row["due"] else red)]
    if row["red"]:
        parts.append(("overdue ", RED))
    parts += [(row["what"], red), ("  " + names, DIM)]
    return Node("%s:%s:%s" % (prefix, row["bucket"], "|".join(map(str, _dedup(row)))), _row_text(parts),
                session=row["sessions"][0], sessions=list(row["sessions"]), tell=_reporters(row), hang=len(lead),
                todo=(tuple(row.get("keys", ())), row["what"]), due=row["due"])


def _reporters(row):
    """Every session that reported a merged item, once each, in the order they were read."""
    return tuple(dict.fromkeys(owner for _home, owner in row.get("owners", ())))


def held_node(row, hold, now, datew):
    """A snoozed or done item, dimmed, with when it comes back. S or x on it puts it back at once."""
    names = "+".join(short_name(n) for n in row["sessions"])
    kind, until = hold
    when = "snoozed until " + datetime.fromtimestamp(until, LOCAL_TZ).strftime("%a %b %-d") if kind == "snoozed" \
        else "done"
    lead = _due(row, now).ljust(datew) + " " + _marker(row) + " "
    t = _row_text([(lead + row["what"] + "  " + names + "  · " + when, DIM)])
    return Node("held:%s" % "|".join(map(str, _dedup(row))), t, session=row["sessions"][0],
                sessions=list(row["sessions"]), tell=_reporters(row), hang=len(lead),
                todo=(tuple(row["keys"]), row["what"]), held=kind)


def held_group(view, holds, now, sort="date"):
    """The To-dos section for snoozed and done items, shown while `u` is on; None when there are none."""
    rows = [(r, holds.row_status(r["keys"], now)) for r in view["held"]]
    rows = [(r, h) for r, h in rows if h]
    if not rows:
        return None
    datew = _datew([r for r, _h in rows], now)
    head = _row_text([("Snoozed and done", "bold"), (" · %d" % len(rows), DIM)])
    node = Node("todo-held", head, start_open=True, section=True)
    node.children = [held_node(r, h, now, datew) for r, h in sorted(rows, key=lambda item: _item_key(sort)(item[0]))]
    return node


def _datew(rows, now):
    return max([len(_due(r, now)) for r in rows] or [6])


def _dedup(row):
    return dedup_key(row)


def _when(row):
    return row["due"].timestamp() if row["due"] else float("inf")


def _item_key(sort):
    if sort == "session":
        return lambda r: (short_name(r["sessions"][0]).casefold(), _when(r), r["what"].lower())
    if sort == "overdue":
        # overdue first, the oldest due date at the top; then undated; then what is still ahead
        return lambda r: (not r["red"], r["due"] is not None and not r["red"], _when(r), r["what"].lower())
    return lambda r: (not r["red"], _when(r), r["what"].lower())


def todo_rows(view, sort="date", filter_choice="all", now=None):
    """(undated items, dated items).

    Undated: `upcoming` entries without a date and the old `remind` strings, by session then text.
    Dated: in the chosen sort. The undated block stays above the dated one under every sort."""
    rows = [r for r in timeline_rows(view["timeline"])
            if filter_row(TODO_TAB, filter_choice, r, now)]
    undated = sorted((r for r in rows if r["due"] is None),
                     key=lambda r: (short_name(r["sessions"][0]).casefold(), r["what"].lower()))
    dated = sorted((r for r in rows if r["due"] is not None), key=_item_key(sort))
    return undated, dated


def time_slot(row, now):
    """Which time group a dated row belongs to, in the local zone: overdue, today, tomorrow, d2..d7
    (that many days ahead), month (later this calendar month) or later."""
    today = datetime.fromtimestamp(now, LOCAL_TZ).date()
    due = row["due"].astimezone(LOCAL_TZ).date()
    delta = (due - today).days
    if row["red"] or delta < 0:
        return "overdue"
    if delta == 0:
        return "today"
    if delta == 1:
        return "tomorrow"
    if delta <= WEEK_DAYS:
        return "d%d" % delta
    return "month" if (due.year, due.month) == (today.year, today.month) else "later"


def _slot_order(slot):
    fixed = ("overdue", "today", "tomorrow")
    if slot in fixed:
        return fixed.index(slot)
    if slot.startswith("d"):
        return 3 + int(slot[1:])
    return {"month": 20, "later": 21, "undated": 22}[slot]


def _slot_label(slot, rows):
    if slot in ("today", "tomorrow", "overdue") or slot.startswith("d"):
        first = rows[0]["due"].astimezone(LOCAL_TZ)
        day = first.strftime("%a %b %-d")
        if slot == "overdue":
            return "Overdue"
        return {"today": "Today · " + day, "tomorrow": "Tomorrow · " + day}.get(slot, day)
    return {"month": "Later this month", "later": "Later", "undated": "Undated"}[slot]


def _kind_counts(rows):
    """[(kind, n)] busiest first, ties in kind order."""
    c = Counter(r["kind"] for r in rows)
    return sorted(c.items(), key=lambda kv: (-kv[1], TIME_KINDS.index(kv[0]) if kv[0] in TIME_KINDS else 99))


def _time_group(slot, rows, now, datew, sort_key):
    label = _slot_label(slot, rows)
    key = "grp:%d:t:%s" % (TODO_TAB, slot)
    head = _row_text([(label, "bold"), (" · %d" % len(rows), DIM)])
    shut = _row_text([(label, "bold"), (" · %d" % len(rows), DIM)] + [
        (" · %d %s" % (n, kind), DIM) for kind, n in _kind_counts(rows)])
    node = Node(key, head, start_open=True, section=True)
    node.head_shut = shut
    if slot == "undated":
        node.children = [_item_node("todo", r, now, datew) for r in rows]
        return node
    for kind in sorted({r["kind"] for r in rows}, key=lambda k: TIME_KINDS.index(k) if k in TIME_KINDS else 99):
        mine = sorted((r for r in rows if r["kind"] == kind), key=sort_key)
        kid = _row_text([(kind, "bold"), (" · %d" % len(mine), DIM)])
        node.children.append(Node("%s:%s" % (key, kind), kid, start_open=True, section=True,
                                  children=[_item_node("up", r, now, datew) for r in mine]))
    return node


def _time_nodes(undated, dated, now, datew, sort):
    slots = {}
    for r in dated:
        slots.setdefault(time_slot(r, now), []).append(r)
    out = [_time_group(s, slots[s], now, datew, _item_key(sort)) for s in sorted(slots, key=_slot_order)]
    if undated:
        out.append(_time_group("undated", undated, now, datew, None))
    return out


def todo_nodes(view, now, sort="date", grouping=None, mode=None, filter_choice="all"):
    """The To-dos tab. `mode` "time" groups by due date, "folder" by `grouping`, "none" not at all;
    without it, `grouping` alone decides (folder when given)."""
    undated, dated = todo_rows(view, sort, filter_choice, now)
    datew = _datew(undated + dated, now)
    if mode == "time":
        return _time_nodes(undated, dated, now, datew, sort)
    if mode == "none":
        grouping = None

    def block(und, dat):
        out = [_item_node("todo", r, now, datew) for r in und]
        out += [_item_node("up", r, now, datew) for r in dat]
        return out

    if grouping is None:
        return block(undated, dated)
    groups = grouping.present([r["sessions"][0] for r in undated + dated])
    out = []
    for g in groups:
        def mine(rows):
            return [r for r in rows if grouping.of(r["sessions"][0]) == g]
        u, d = mine(undated), mine(dated)
        group_rows = u + d
        out.append(_group_node(TODO_TAB, g, len(group_rows), block(u, d),
                               counts=breakdown(todos=group_rows, now=now)))
    return out


def _prompt_count(row):
    return int(row["stuck"] is not None) + len(row["helper_stuck"])


def breakdown(needs=(), todos=(), sessions=(), now=None):
    """Per-kind item counts for a group header: {prompt, silent, question, overdue, today, todo}.

    `needs` counts Needs-you session rows (prompts, questions, and tasks deduplicated by id; undated
    counts as todo). `sessions` counts prompts, silent sessions and questions on Sessions rows. `todos` counts timeline
    rows (`red` overdue, due today today, the rest todo)."""
    counts = dict.fromkeys(BREAKDOWN_KINDS, 0)
    seen_tasks = set()
    for x in needs:
        counts["prompt"] += _prompt_count(x)
        counts["silent"] += int(x.get("silent") is not None)
        counts["question"] += len(x["qs"])
        for t in x["tasks"]:
            tid = t["id"]
            if tid in seen_tasks:
                continue
            seen_tasks.add(tid)
            if t["kind"] == "overdue":
                counts["overdue"] += 1
            elif t["kind"] == "today":
                counts["today"] += 1
            else:
                counts["todo"] += 1
    for x in sessions:
        counts["prompt"] += _prompt_count(x)
        counts["silent"] += int(x.get("silent") is not None)
        counts["question"] += len(x["qs"])
    if todos:
        today = datetime.fromtimestamp(now, LOCAL_TZ).date() if now is not None else datetime.now(LOCAL_TZ).date()
        for r in todos:
            if r["red"]:
                counts["overdue"] += 1
            elif r["due"] is not None and r["due"].astimezone(LOCAL_TZ).date() == today:
                counts["today"] += 1
            else:
                counts["todo"] += 1
    return counts


def _count_parts(counts):
    """(F1, F2, F3) lists of (text, style) for the nonzero kinds in `counts`, urgent first, or None when
    nothing is counted. F1 spells the kinds out, F2 shortens them, F3 is the marker form."""
    items = [(k, counts.get(k, 0)) for k in BREAKDOWN_KINDS if counts.get(k, 0)]
    if not items:
        return None

    def style_of(k):
        return RED if k in ("prompt", "silent", "overdue") else ""

    def label_f1(k, n):
        if k == "prompt":
            return plural(n, "prompt")
        if k == "silent":
            return "%d silent" % n
        if k == "question":
            return plural(n, "question")
        if k == "overdue":
            return "%d overdue" % n
        if k == "today":
            return "%d due today" % n
        return plural(n, "to-do")

    def label_f2(k, n):
        return "%d %s" % (n, {"prompt": "stuck", "silent": "silent", "question": "q", "overdue": "overdue",
                              "today": "today", "todo": "to-do"}[k])

    f1, f2, f3 = [], [], []
    for i, (k, n) in enumerate(items):
        st = style_of(k)
        if i:
            f1.append((" · ", DIM))
            f2.append((" · ", DIM))
            f3.append((" ", ""))
        f1.append((label_f1(k, n), st))
        f2.append((label_f2(k, n), st))
        f3.append(("%s%d" % (BREAKDOWN_MARKERS[k], n), st))
    return f1, f2, f3


def _group_head_forms(group, counts, sessions=None):
    """(F1, F2, F3) Text forms for a group header, widest first; only nonzero kinds, urgent first."""
    parts = _count_parts(counts)
    if parts is None:
        if sessions is None:
            return (_row_text([(group, "bold")]),)
        return (
            _row_text([(group, "bold"), (" · ", DIM), (plural(sessions, "session"), DIM)]),
            _row_text([(group, "bold"), (" · ", DIM), ("%d" % sessions, DIM)]),
        )
    forms = [[(group, "bold")] for _ in range(3)]
    if sessions is not None:
        for form, label in zip(forms, (plural(sessions, "session"), "%d" % sessions, "%d" % sessions)):
            form += [(" · ", DIM), (label, DIM)]
    for form, part in zip(forms, parts):
        form += [(" · ", DIM)] + part
    return tuple(_row_text(f) for f in forms)


def session_counts(view, now):
    """{session ident: per-kind counts} for each top-level session row, by the Sessions tab's rule: its
    prompts (helpers' included), silence and questions, and the to-dos whose first report is its own."""
    todos = timeline_rows(view["timeline"])
    out = {}
    for x in view["rows"]:
        home = ident(x["r"])
        mine = [r for r in todos if r["owners"] and r["owners"][0][0] == home]
        out[home] = breakdown(sessions=[x], todos=mine, now=now)
    return out


def count_forms(counts):
    """(F1, F2, F3) Text forms of one session's counts, widest first, or () when none are waiting."""
    parts = _count_parts(counts)
    return tuple(_row_text(p) for p in parts) if parts else ()


def _group_node(tab, group, count, kids, counts=None, sessions=None, key=None):
    node_id = key if key is not None else "grp:%d:%s" % (tab, group)
    if counts is None:
        head = _row_text([(group, "bold"), (" · %d" % count, DIM)])
        return Node(node_id, head, children=kids, start_open=True, section=True)
    forms = _group_head_forms(group, counts, sessions=sessions)
    return Node(node_id, forms[0], children=kids, start_open=True, section=True, head_forms=forms)


def _grouped(tab, nodes, grouping, rows_by_group=None):
    """Wrap session-owned nodes in one folding section per group, in group order."""
    if grouping is None:
        return nodes
    out = []
    for g in grouping.present([n.session for n in nodes]):
        kids = [n for n in nodes if grouping.of(n.session) == g]
        counts = breakdown(needs=rows_by_group.get(g, ())) if rows_by_group is not None else None
        out.append(_group_node(tab, g, len(kids), kids, counts=counts))
    return out


def session_state(x):
    if x["stuck"] is not None:
        return "stuck on a prompt", RED
    if x["quiet"]:
        return "quiet, expected every %g min" % x["quiet"], "yellow"
    if x["working"]:
        return "working", "green"
    return "idle" if x["r"]["live"] else "idle (exited)", ""


def session_persona(r, health, now):
    """Match the raw status label to a config and find any missed check cadence."""
    status = r["status"] or {}
    name = status.get("persona")
    if not isinstance(name, str) or not name:
        return None
    if name not in health:
        folded = name.casefold()
        matches = [stem for stem in health if stem.casefold() == folded]
        if len(matches) != 1:
            return None
        name = matches[0]
    check = health[name]
    cadence, checked = status.get("cadence_min"), check["checked"]
    late = (r["live"] and type(cadence) in (int, float) and cadence > 0 and checked is not None
            and now - checked > 3 * cadence * 60)
    return dict(check, name=name, late_cadence=cadence if late else None)


def _persona_age(now, checked):
    age = now - checked
    if 3600 <= age < 172800:
        return ("%.1f" % (age / 3600)).removesuffix(".0") + "h"
    return ago(age)


def _persona_head(check, now):
    name = shown(check["name"], 64)
    prefix = "\npersona " + name + " · "
    if check["problem"]:
        return [(prefix, DIM), ("config refused: " + shown(check["problem"], 60), RED)]
    if check["modules"] is not None:
        prefix += plural(check["modules"], "module") + " · "
    if check["bad_record"]:
        return [(prefix, DIM), ("check record unreadable", RED)]
    if check["checked"] is None:
        return [(prefix + "never checked", DIM)]
    age = _persona_age(now, check["checked"])
    if check["failed"]:
        return [(prefix, DIM), ("check failed", RED), (" %s ago" % age, DIM)]
    if check["late_cadence"] is not None:
        return [(prefix, DIM), ("checked %s ago, expected every %g min" % (age, check["late_cadence"]), "yellow")]
    return [(prefix + "checked %s ago" % age, DIM)]


def session_node(x, now):
    r = x["r"]
    state, style = session_state(x)
    head = [(x["name"], "bold")]
    if x["persona"]:
        head.append((" (%s)" % x["persona"], ""))
    head += [("  " + state, style)]
    if x.get("unnamed"):
        head += [(" · ", DIM), ("unnamed: /rename it", DIM)]
    kids = r["children"]
    if kids:
        head += [(" · ", DIM), (plural(len(kids), "helper"), "")]
    if x["updated"] is not None:
        head += [(" · ", DIM), ("updated %s" % ago(now - x["updated"]), DIM)]
    check = x.get("persona_health")
    if check:
        head += _persona_head(check, now)
    body = []
    if x["working_on"]:
        body.append((Text("  "), Text(x["working_on"])))
    if x.get("renamed_from"):
        body.append((Text("  "), Text("renamed from %s" % x["renamed_from"], style=DIM)))
    children = []
    for c in kids:
        cname = clean(c["name"])
        t = Text("↳ ", style=DIM)
        t.append("%s  %s" % (cname, clean(c["state"])))
        children.append(Node(node_key("ses", ident(r), "k", ident(c)), t, session=x["name"],
                             sid=r.get("sessionId"), helper=cname, helper_sid=c.get("sessionId"),
                             tell=(address(c),), hang=2))
    return Node(node_key("ses", ident(r)), _row_text(head), body, children, session=x["name"],
                sid=r.get("sessionId"), tell=(address(r),), hang=2 if check else 0)


def _session_key(sort):
    if sort == "name":
        return lambda x: x["name"].casefold()
    return lambda x: -(x["updated"] or 0)


def sessions_nodes(view, stale, now, sort="recent", grouping=None, ready=0, filter_choice="all"):
    rows = sorted((x for x in view["rows"] if filter_row(SESSIONS_TAB, filter_choice, x, now)),
                  key=_session_key(sort))
    todos = timeline_rows(view["timeline"])
    out = []

    def group_todos(group_rows):
        homes = {ident(x["r"]) for x in group_rows}
        # The first report assigns the merged item to its top-level session.
        return [r for r in todos if r["owners"] and r["owners"][0][0] in homes]

    if grouping is None:
        groups = {"working": [], "quiet": [], "idle": []}
        for x in rows:
            groups["quiet" if x["quiet"] else "working" if x["working"] else "idle"].append(x)
        for key, title in (("working", "Working"), ("quiet", "Gone quiet"), ("idle", "Idle")):
            if groups[key]:
                group_rows = groups[key]
                counts = breakdown(sessions=group_rows, todos=group_todos(group_rows), now=now)
                out.append(_group_node(SESSIONS_TAB, title, len(group_rows),
                                       [session_node(x, now) for x in group_rows],
                                       counts=counts, sessions=len(group_rows), key="sesg:" + key))
    else:
        for g in grouping.present([x["name"] for x in rows]):
            group_rows = [x for x in rows if grouping.of(x["name"]) == g]
            counts = breakdown(sessions=group_rows, todos=group_todos(group_rows), now=now)
            out.append(_group_node(SESSIONS_TAB, g, len(group_rows),
                                   [session_node(x, now) for x in group_rows],
                                   counts=counts, sessions=len(group_rows)))
    if view["orphans"] and filter_choice in ("all", "helpers"):
        node = Node("sesg:orphans", _row_text([("Unattached helpers", "bold"),
                                               (" · %d" % len(view["orphans"]), DIM)]), section=True)
        node.children = [Node(node_key("orph", ident(r)), _row_text(
            [(clean(r["name"]), ""), ("  " + clean(r["state"]), DIM)]), helper=clean(r["name"]),
            helper_sid=r.get("sessionId"), tell=(address(r),))
            for r in view["orphans"]]
        out.append(node)
    if stale and filter_choice in ("all", "not running"):
        label = [("Stale", "bold"), (" · %d" % len(stale), DIM)]
        if ready:
            label.append((" · %d ready to prune (P)" % ready, DIM))
        node = Node("sesg:stale", _row_text(label), section=True)
        node.children = [Node(node_key("stale", ident(r)), _row_text(
            [(clean(r["name"]), ""), ("  %s, last active %s" % ("status file only" if r.get("file_only") else clean(r["state"]), day(r["last"])), DIM)]),
            helper=clean(r["name"]), helper_sid=r.get("sessionId"), tell=(address(r),))
            for r in stale]
        out.append(node)
    return out


def resume_node(e, now):
    """One Resume row. A parked note is part of the head, so it shows without opening the row."""
    t = _row_text([(e["name"], "bold"), (" (%s)" % e["persona"] if e["persona"] else "", ""),
                   ("  " + date_label(e["last"], now), DIM), ("  " + short_folder(e["cwd"]), DIM)])
    for tag in tags(e):
        t.append("  ")
        t.append(tag, style="green" if tag == "running" else DIM if tag == "archived" else "yellow")
    if e["parked"]:
        t.append("\nparked %s" % date_label(e["parked_at"], now), style=DIM)
        if e["note"]:
            t.append(": " + e["note"])
    line = left_off(e, now)
    body = [(Text("  "), Text(line, style=DIM))] if line else []
    body += [(Text("  "), Text(clean(home_folder(e["cwd"]) if e["cwd"] else "folder unknown")))]
    if e["persona"]:
        body.append((Text("  "), Text("%s's scheduled loop does not come back with it" % e["persona"], style=DIM)))
    return Node("res:" + e["sid"], t, body, resume=e["sid"], tell=((e["sid"], clean(e["name"]), bool(e.get("held"))),),
                hang=2)


def resume_details(e, now):
    """The `i` view of a Resume row: the lines the row leaves out (the session ID and the transcript path)
    beside the ones it shows."""
    lines = [("name", clean(e["name"]) + (" (%s)" % e["persona"] if e["persona"] else "")),
             ("last active", date_label(e["last"], now)),
             ("folder", clean(e["cwd"]) if e["cwd"] else "folder unknown"),
             ("session ID", e["sid"]),
             ("transcript", clean(e["path"]) if e.get("path") else "no transcript found")]
    if e["parked"]:
        lines.append(("parked", date_label(e["parked_at"], now) + (": " + e["note"] if e["note"] else "")))
    line = left_off(e, now)
    if line:
        lines.append(("last status", line))
    tag = tags(e)
    if tag:
        lines.append(("state", ", ".join(tag)))
    if e["persona"]:
        lines.append(("note", "%s's scheduled loop does not come back with it" % e["persona"]))
    t = Text()
    for i, (label, value) in enumerate(lines):
        t.append(("\n" if i else "") + label.ljust(13), style=DIM)
        t.append(value)
    return t


def resume_nodes(entries, now, sort="recent", groups=None):
    """Parked sessions in a section of their own, first; then the rest, flat or by group.

    `groups` is the config.Groups: entries of one name can sit in different folders, so a group is
    worked out per entry rather than through a by-name Grouping.
    """
    key = (lambda e: e["name"].casefold()) if sort == "name" else (lambda e: -(e["last"] or 0))
    parked = sorted((e for e in entries if e["parked"]), key=key)
    rest = sorted((e for e in entries if not e["parked"]), key=key)
    out = []
    if parked:
        out.append(Node("resg:parked", _row_text([("Parked", "bold"), (" · %d" % len(parked), DIM)]),
                        children=[resume_node(e, now) for e in parked], start_open=True, section=True))
    if groups is None:
        return out + [resume_node(e, now) for e in rest]
    by_group = {}
    for e in rest:
        by_group.setdefault(groups.of(e["name"], e["cwd"], e["sid"]), []).append(e)
    order = [g for g in groups.names() if g in by_group] + sorted(set(by_group) - set(groups.names()))
    return out + [_group_node(RESUME_TAB, g, len(by_group[g]), [resume_node(e, now) for e in by_group[g]])
                  for g in order]


def _age_text(seconds):
    return ago(seconds) if seconds is not None else "never"


def owner_text(h, owners):
    """'owner: NAME (running)' or '(can resume)' from the owners map, 'no owner session' when none is recorded."""
    if not h.owner and not h.owner_id:
        return "no owner session"
    where = (owners or {}).get(h.name)
    if h.owner_id and not where:
        return "owner: %s (unavailable)" % (h.owner or h.owner_id)
    return "owner: %s%s" % (h.owner, {"running": " (running)", "resume": " (can resume)"}.get(where, ""))


def next_lines(h, now):
    """The "next:" body lines of an index row: the command alone, so each fits one line at 100 columns."""
    return [(Text("  "), Text("next: %s (y copies)" % c)) for c in h.next_commands(now)]


def index_node(h, now, owners=None):
    """One index row: status and numbers, in words as well as color. Nothing from inside the index."""
    problems = h.problems(now)
    head = [(h.name, "bold"), ("  " + h.kind, DIM)]
    if h.state == "never":
        head += [(" · ", DIM), ("never refreshed", DIM)]
    else:
        word = "refreshed %s ago" % _age_text(h.age(now)) if h.state == "ok" else "refresh FAILED (%s) %s ago" % (
            h.reason, _age_text(h.age(now)))
        head += [(" · ", DIM), (word, RED if h.state == "failed" and h.refresh_state != "refreshing" else "")]
    if h.refresh_state == "refreshing":
        head += [(" · ", DIM), ("refreshing now", "bold")]
    elif h.refresh_state == "waiting":
        head += [(" · ", DIM), ("waiting for the running refresh", DIM)]
    elif h.is_stale(now):
        head += [(" · ", DIM), ("STALE", RED)]
    if h.protection == "plain":
        head += [(" · ", DIM), ("plain index: its own scripts build the corpus", DIM)]
    elif h.protection:
        head += [(" · ", DIM), ("protection ok" if h.protection == "ok" else "protection REFUSED (%s)" % h.refusal,
                              "" if h.protection == "ok" else RED)]
    if h.exchanges is not None:
        head += [(" · ", DIM), (plural(h.exchanges, "exchange"), DIM)]
    if h.files is not None:
        head += [(" · ", DIM), (plural(h.files, "file"), DIM)]
    body = [(Text("  "), Text(owner_text(h, owners))),
            (Text("  "), Text("group: %s" % h.group)),
            (Text("  "), Text("refresh schedule: %s" % ("installed, stale after %s" % _age_text(h.stale_after)
                                                         if h.scheduled else "not installed, stale after 2 d")))]
    if h.exchanges_by_provider is not None:
        body.append((Text("  "), Text("exchanges by provider: " + format_counts(h.exchanges_by_provider))))
    if h.agent_runs:
        counts = h.agent_runs
        body.append((Text("  "), Text("agent runs: %d by launch, %d by folder, %d by catch-all" %
                                      (counts.get("launch", 0), counts.get("folder", 0), counts.get("catch_all", 0)))))
    body = [(Text("  "), Text(p, style=RED)) for p in problems] + next_lines(h, now) + body
    return Node("idx:" + h.name, _row_text(head), body, session=None, index=h.name, hang=2)


def index_nodes(rows, now, sort="name", owners=None):
    """One folding section per trust group; with the problems-first sort, rows that need a look lead."""
    def key(h):
        return (not h.problems(now), h.name.casefold()) if sort == "problems" else (h.name.casefold(),)
    out = []
    for g in sorted({h.group for h in rows}, key=str.casefold):
        kids = [index_node(h, now, owners) for h in sorted((h for h in rows if h.group == g), key=key)]
        out.append(_group_node(INDEXES_TAB, g, len(kids), kids))
    return out


def index_problem_group(rows, now, owners=None):
    """The Needs you section for indexes that failed, are refused or are stale; None when all are fine."""
    bad = problem_rows(rows, now)
    if not bad:
        return None
    kids = []
    for h in bad:
        t = Text(h.name, style="bold")
        t.append("  " + "; ".join(h.problems(now)), style=RED)
        body = next_lines(h, now)
        body.append((Text("  "), Text(owner_text(h, owners))))
        kids.append(Node("needs-idx:" + h.name, t, body, index=h.name, hang=2, start_open=True))
    head = _row_text([("Indexes", "bold"), (" · %d" % len(kids), DIM)])
    return Node("needs-idx", head, children=kids, start_open=True, section=True)


def watch_group(rows, now, held=()):
    """The Needs you section for session watches; None when nothing is flagged and nothing failed. Each row
    is counts and numbers from the watch state; Enter on it goes to the owner session."""
    if not rows:
        return None
    kids = []
    for w in rows:
        if not w.sid:
            # the runs themselves: no owner session to go to
            head = [("Watch runs", "bold"), (" · ", DIM), ("watch error: " + (w.error or ""), RED)]
            body = [(Text("  "), Text("one problem for every session's watches; the log is watch-run.log "
                                      "in fleetwatch's state folder"))]
            kids.append(Node(w.key, _row_text(head), body, hang=2))
            continue
        who = "running" if w.sid in held else "stopped" if w.owner_state == "active" else w.owner_state
        head = [(w.owner, "bold"), (" (%s)" % who, "")]
        if w.repo:
            head += [(" · ", DIM), (w.repo.split("/", 1)[1], "")]
        for part in w.parts:
            head += [(" · ", DIM), (part, "")]
        if w.error:
            head += [(" · ", DIM), ("watch error: " + w.error, RED)]
        if w.kind:
            head += [(" · ", DIM), (w.kind, DIM)]
        body = []
        if w.repo:
            body.append((Text("  "), Text("repo: " + w.repo)))
        if w.checked is not None:
            body.append((Text("  "), Text("checked %s ago" % ago(now - w.checked))))
        body.append((Text("  "), Text("Enter goes to %s; it reads these with fleetwatch watch report" % w.owner)))
        kids.append(Node(w.key, _row_text(head), body, watch=(w.sid, w.owner), hang=2))
    head = _row_text([("Watches", "bold"), (" · %d" % len(kids), DIM)])
    return Node("needs-watch", head, children=kids, start_open=True, section=True)


def persona_group(rows, now):
    """The Needs you section for persona problems on live sessions."""
    if not rows:
        return None
    kids = []
    for x in rows:
        check, r = x["persona_health"], x["r"]
        head = [(x["name"], "bold"), (" (%s)" % shown(check["name"], 64), ""), (" · ", DIM)]
        if check["problem"]:
            head.append(("config refused: " + shown(check["problem"], 120), RED))
        elif check["bad_record"]:
            head.append(("check record unreadable", RED))
        elif check["failed"]:
            age = _persona_age(now, check["checked"])
            module, reason = check["failed"][0]
            detail = "check failed %s ago: %s (%s)" % (age, shown(module, 64), shown(reason, 120))
            if len(check["failed"]) > 1:
                detail += " and %d more" % (len(check["failed"]) - 1)
            head.append((detail, RED))
        else:
            age = _persona_age(now, check["checked"])
            head.append(("no check for %s, expected every %g min" % (age, check["late_cadence"]), "yellow"))
        kids.append(Node(node_key("needs-persona", ident(r)), _row_text(head), session=x["name"],
                         sid=r.get("sessionId"), tell=(address(r),), hang=2))
    head = _row_text([("Personas", "bold"), (" · %d" % len(kids), DIM)])
    return Node("needs-persona", head, children=kids, start_open=True, section=True)


def settings_nodes(raw, inline=()):
    """One row per editable option: a star when its value differs from the default, its label, the value
    settings.toml gives it (or "default"), and what it does; opened, its key and its default. `raw` is the
    parsed file, or None when it does not parse; `inline` holds the (section, key) of options the file sets
    inside an inline table, which the editor leaves to a hand edit."""
    out = []
    for opt in settings_edit.OPTIONS:
        value, problem = (None, None) if raw is None else settings_edit.current(opt, raw)
        head = Text(no_wrap=False)
        starred = raw is not None and settings_edit.changed(opt, raw)
        head.append("* " if starred else "  ", style="bold yellow")
        head.append(opt.label, style="bold")
        head.append("  ")
        if raw is None:
            head.append("unknown: settings.toml does not parse", style=RED)
        elif value is None:
            head.append(opt.unset_text, style=DIM)
            if (opt.section, opt.key) in inline:
                head.append("  (%s)" % settings_edit.inline_reason(opt.key, opt.section), style=RED)
        else:
            head.append(clean(opt.shown(value)))
            if problem:
                head.append("  (%s)" % (("these words are ignored: %s" % problem) if isinstance(value, list)
                                        and opt.type is list
                                        else "not used: %s; the default applies" % problem),
                            style=RED)
            if (opt.section, opt.key) in inline:
                head.append("  (%s)" % settings_edit.inline_reason(opt.key), style=RED)
        head.append("\n" + opt.description, style=DIM)
        body = [(Text("key: ", style=DIM), Text(opt.name)),
                (Text("default: ", style=DIM), Text(clean(opt.shown(opt.default))))]
        out.append(Node(node_key("setting", opt.section, opt.key), head, body=body,
                        setting=(opt.section, opt.key), changed=starred))
    return out


def name_preview(names, words, limit=4):
    """[(name as it shows with no suffixes, name as it shows with `words` cut, whether they differ)] for up
    to `limit` of the distinct session `names`: the names the words change come first."""
    pattern = suffix_pattern(words)
    seen, rows = set(), []
    for name in names:
        if name in seen:
            continue
        seen.add(name)
        before, after = short_name_with(name, None), short_name_with(name, pattern)
        rows.append((before, after, before != after))
    rows.sort(key=lambda r: not r[2])
    return rows[:limit]


def tab_counts(view, stale):
    return [len(view["for_you"]), len(timeline_rows(view["timeline"])),
            len(view["rows"]) + len(view["orphans"]) + len(stale)]


def build_tabs(view, stale, now, sorts=(None,) * 3, grouping=None, seen=(), ready=0, indexes=(), owners=None,
               watches=(), held=(), todo_group=None, folders=None, holds=None, show_held=False, personas=(),
               needs_filter="all", filters=None):
    """(node tree of each tab, Needs row order).

    Each tab is in its chosen sort order, optionally wrapped in group sections. `seen` is the
    Needs row order the viewer last saw; rows that tie keep it (see stabilise).
    """
    s = [sort_id(i, sorts[i]) for i in range(3)]
    filters = filters or (needs_filter, "all", "all", "all", "all", "all")
    needs_view = filtered_needs(view, needs_filter)
    needs = stabilise(needs_nodes(needs_view, now, s[0]), seen)
    by_group = None
    if grouping is not None:
        by_group = {}
        for x in needs_view["for_you"]:
            by_group.setdefault(grouping.of(x["name"]), []).append(x)
    needs_tab = list(_grouped(0, needs, grouping, by_group))
    bad = index_problem_group(indexes, now, owners) if needs_filter in ("all", "health") else None
    if bad is not None:
        needs_tab.append(bad)
    flagged = watch_group(watches, now, held) if needs_filter in ("all", "health") else None
    if flagged is not None:
        needs_tab.append(flagged)
    persona_checks = persona_group(personas, now) if needs_filter in ("all", "health") else None
    if persona_checks is not None:
        needs_tab.append(persona_checks)
    todos = todo_nodes(view, now, s[1], folders if todo_group == "folder" else grouping,
                       todo_group, filters[TODO_TAB])
    hidden = (held_group(view, holds, now, s[1])
              if (filters[TODO_TAB] == "held" or show_held and filters[TODO_TAB] == "all") and holds else None)
    if filters[TODO_TAB] == "held":
        todos = []
    if hidden is not None:
        todos.append(hidden)
    return [needs_tab, todos, sessions_nodes(view, stale, now, s[2], grouping, ready,
                                             filters[SESSIONS_TAB])], [n.key for n in needs]


def needs_parts(view, short=False):
    """[(text, style)] for what is waiting on you: questions, stuck prompts, overdue, today, undated."""
    fy = view["for_you"]
    n_q = sum(len(x["qs"]) for x in fy)
    n_stuck = sum(_prompt_count(x) for x in fy)
    n_silent = sum(1 for x in fy if x.get("silent") is not None)
    tc = view["task_counts"]
    n_over = tc["overdue"]
    words = ("question", "stuck", "overdue", "due today", "need a date")
    if short:
        words = ("q", "stuck", "overdue", "today", "undated")
    out = []
    for n, word, style in ((n_q, words[0], ""), (n_stuck, words[1], RED), (n_silent, "silent", RED),
                           (n_over, words[2], RED),
                           (tc["today"], words[3], ""), (tc["undated"], words[4], "")):
        if not n:
            continue
        if word == "question":
            word = "question" if n == 1 else "questions"
        elif word == "need a date" and n == 1:
            word = "needs a date"
        out.append(("%d %s" % (n, word), style))
    return out


def state_counts(view):
    """{state: n} over the same rows the Sessions tab groups: working, quiet and idle, plus the Needs rows
    for sessions that are not running."""
    out = Counter("quiet" if x["quiet"] else "working" if x["working"] else "idle" for x in view["rows"])
    out["not running"] = sum(1 for x in view["for_you"] if x.get("gone"))
    return out


def header_text(view, counts, now, warnings, short=False, index_problems=0, watch_flags=0, stamp=True,
                persona_flags=0, persona_failed=False):
    """One line: what needs you, then how many sessions are in each state, with the rows' own words and
    counts, so the header always matches the tabs below it."""
    when = datetime.fromtimestamp(now, LOCAL_TZ).strftime("%a %b %-d %-I:%M %p %Z")
    states = state_counts(view)
    parts = needs_parts(view, short)
    if index_problems:
        parts.append(("%d idx" % index_problems if short else plural(index_problems, "index problem"), RED))
    if watch_flags:
        parts.append(("%d watch" % watch_flags if short else plural(watch_flags, "watch flag"), ""))
    if persona_flags:
        text = "%d persona" % persona_flags if short else plural(persona_flags, "persona check")
        parts.append((text, RED if persona_failed else ""))
    bits = ["fleetwatch", when] if stamp and not short else ["fleetwatch"]
    t = Text(no_wrap=True, overflow="ellipsis")
    t.append(" · ".join(bits), style="")
    t.stylize("bold", 0, len("fleetwatch"))
    t.append(" · ")
    if not parts:
        t.append("nothing needs you")
    for i, (text, style) in enumerate(parts):
        if i:
            t.append(" · ")
        t.append(text, style=style)
    rest = ["%d working" % states["working"]]
    if states["quiet"]:
        rest.append("%d quiet" % states["quiet"])
    rest.append("%d idle" % states["idle"])
    if states["not running"]:
        rest.append("%d not running" % states["not running"])
    t.append(" · " + " · ".join(rest))
    uniq = len({clean(w) for w in warnings})
    if uniq:
        t.append(" · ")
        t.append(plural(uniq, "warning"), style="yellow")
    return t
