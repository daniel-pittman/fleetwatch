"""`fleetwatch write-status`: a session writes its own status file, keyed by its stable sessionId."""
import argparse
import contextlib
import copy
import fcntl
import glob
import hashlib
import json
import os
import re
import stat
import sys
import time
import unicodedata
from collections import Counter
from datetime import date, datetime, timezone
import uuid

from . import data, index_orphans, prune, settings, watches
from .config import atomic_write

FIELDS = ("persona", "cadence_min", "working_on", "questions", "upcoming", "remind", "watches", "scope")
STAMPED = ("session", "sessionId", "updated", "unnamed", "cleared", "taken_over_from")
DISPLAY_ONLY = ("hold_notes",)
MAX_INPUT = 256 * 1024
CLEARED_RETENTION_S = 14 * 24 * 3600


class StatusError(Exception):
    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


def slug(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "session"


def find_session(sessions_dir, ppids, start_pid):
    """(name, sessionId) of the first process at or above start_pid that has a registry file."""
    rec = find_record(sessions_dir, ppids, start_pid)
    return rec["name"], rec["sessionId"]


def find_record(sessions_dir, ppids, start_pid):
    """The registry record (a dict) of the first process at or above start_pid that names a session."""
    seen, pid = set(), start_pid
    while isinstance(pid, int) and pid > 1 and pid not in seen and len(seen) < 512:
        seen.add(pid)
        path = os.path.join(sessions_dir, "%d.json" % pid)
        if os.path.isfile(path):
            try:
                d = data.load_json(path)
            except Exception:
                d = None
            if isinstance(d, dict) and isinstance(d.get("name"), str) and d["name"].strip() \
                    and isinstance(d.get("sessionId"), str) and d["sessionId"]:
                return d
        pid = ppids.get(pid)
    if getattr(ppids, "unreadable", False):
        raise StatusError("could not read the process table (ps failed or timed out; the machine may "
                          "be busy); try again", 2)
    raise StatusError("no Claude session found above this process; run it from inside a session", 2)


def helper_reason(rec):
    """Why this registry record is a helper session (a message naming the fix), or None.

    Helpers are worktree lanes and run ids (data.HELPER_NAME), headless `-p` and SDK runs.
    The session that started a helper reports for it."""
    name = data.clean(rec["name"]).strip()
    if data.HELPER_NAME.search(name) or data.is_headless(rec.get("entrypoint")):
        return "helper sessions don't write status; the session that started you does"
    return None


def status_name(rec):
    """The status name and whether it was assigned to an unnamed session."""
    source = rec.get("nameSource")
    if isinstance(source, str) and source and source != "user" and not helper_reason(rec):
        cwd = rec.get("cwd")
        folder = data.clean(os.path.basename(os.path.normpath(cwd))).strip() if isinstance(cwd, str) and cwd else ""
        return "%s %s" % (folder or "session", rec["sessionId"][:8]), True
    return rec["name"], False


def _text(value, field):
    if not isinstance(value, str):
        raise StatusError("%s must be a string" % field)
    return data.clean(value).strip()


def _when(value, field):
    if data.to_epoch(value) is None or not isinstance(value, str):
        raise StatusError("%s must be an ISO 8601 time" % field)
    return value


def scope_key(name):
    key = " ".join(name.split()).casefold()
    if not 1 <= len(key) <= 40:
        raise StatusError("a scope area key must be 1 to 40 characters")
    if data.clean(key) != key:
        raise StatusError("a scope area key cannot contain control characters")
    if key == "everyone":
        raise StatusError("the everyone area reaches every session and cannot be turned off")
    return key


def validate_scope(value):
    if not isinstance(value, dict):
        raise StatusError("scope must be an object")
    scope = {}
    for name, enabled in value.items():
        key = scope_key(name)
        if not isinstance(enabled, bool):
            raise StatusError("a scope value must be a boolean")
        if not enabled:
            scope[key] = False
    if len(scope) > 20:
        raise StatusError("scope can turn off at most 20 areas")
    return scope


UPCOMING_KEYS = ("what", "due", "kind", "id", "since", "done", "moved_from", "snoozed_until", "done_at",
                 "converted_at")
DUE_REQUIRED = "every to-do needs a due date (YYYY-MM-DD or an ISO date-time, local if no offset)"
# Keys sessions reach for when they mean `due`; naming the fix teaches the session at once
DUE_SYNONYMS = ("when", "date", "by", "deadline", "due_date", "on")


def _check_moved_from(value):
    """The stamp `status todo|question move` leaves on an item: the session that held it before
    (name and id) and when it moved. Anything else is refused."""
    keys = ("session", "sessionId", "at")
    if not isinstance(value, dict) or set(value) != set(keys) \
            or not all(isinstance(value[k], str) and value[k] for k in keys):
        raise StatusError("moved_from must be an object of three non-empty strings: session, sessionId and at")
    session, sid = _text(value["session"], "moved_from session"), _text(value["sessionId"], "moved_from sessionId")
    if not session or not sid:
        raise StatusError("moved_from session and sessionId must hold more than spaces and control characters")
    return {"session": session, "sessionId": sid, "at": _when(value["at"], "moved_from at")}


def _check_upcoming_shape(x):
    """Refuse an upcoming item a reader would misread: an unknown key (it would be dropped, so
    a date under the wrong name is lost), the removed yours key or an unknown kind."""
    if not isinstance(x, dict):
        return  # parse_upcoming_item names this one
    if "yours" in x:
        raise StatusError("bad upcoming item %r: the yours key was removed in 1.5; every upcoming item is "
                          "shown to you. Keep a session's own task in its notes, not in upcoming."
                          % shown(x.get("what", "?"), None))
    if x.get("done") is not None and not isinstance(x["done"], bool):
        raise StatusError("bad upcoming item: done must be a boolean")
    if "snoozed_until" in x and "done_at" in x:
        raise StatusError("bad upcoming item: give either snoozed_until or done_at")
    if "snoozed_until" in x:
        try:
            if not isinstance(x["snoozed_until"], str) or date.fromisoformat(x["snoozed_until"]).isoformat() != x["snoozed_until"]:
                raise ValueError
        except ValueError:
            raise StatusError("bad upcoming item: snoozed_until must be YYYY-MM-DD") from None
    if "done_at" in x:
        try:
            if not isinstance(x["done_at"], str) or datetime.fromisoformat(x["done_at"]).tzinfo is None:
                raise ValueError
        except ValueError:
            raise StatusError("bad upcoming item: done_at must be an ISO time with an offset") from None
    if "id" in x:
        _check_id(x["id"])
    if "moved_from" in x:
        _check_moved_from(x["moved_from"])
    for key in sorted(set(x) - set(UPCOMING_KEYS)):
        hint = "; did you mean due?" if key in DUE_SYNONYMS else ""
        raise StatusError("bad upcoming item: unknown key %r (allowed: %s)%s"
                          % (data.clean(key), ", ".join(UPCOMING_KEYS), hint))
    kind = x.get("kind")
    if kind is not None and kind not in data.KINDS:
        raise StatusError("bad upcoming item: kind %r is not one of %s"
                          % (data.clean(str(kind)), ", ".join(sorted(data.KINDS))))


def validate(payload, sid=None, session_name=None):
    """The cleaned fields of a status payload. Malformed input raises StatusError."""
    if not isinstance(payload, dict):
        raise StatusError("the payload must be a JSON object")
    extra = sorted(set(payload) - set(FIELDS) - set(STAMPED) - set(DISPLAY_ONLY))
    if extra:
        raise StatusError("unknown field(s): %s" % ", ".join(data.clean(k) for k in extra))
    out = {}
    for key, val in payload.items():
        if key in STAMPED or key in DISPLAY_ONLY:
            continue
        if key in ("persona", "working_on"):
            out[key] = _text(val, key)
        elif key == "cadence_min":
            if isinstance(val, bool) or not isinstance(val, (int, float)) or val <= 0:
                raise StatusError("cadence_min must be a positive number")
            out[key] = val
        elif key == "remind":
            if not isinstance(val, list):
                raise StatusError("remind must be a list")
            out[key] = [_text(x, "remind entry") for x in val]
        elif key == "questions":
            if not isinstance(val, list):
                raise StatusError("questions must be a list")
            qs = []
            for x in val:
                if isinstance(x, dict):
                    if set(x) - {"q", "since", "id", "moved_from", "converted_at", "via"}:
                        raise StatusError("a question object takes only q, since, id, moved_from, converted_at and via")
                    q = {"q": _text(x.get("q"), "question")}
                    if x.get("since") is not None:
                        q["since"] = _when(x["since"], "since")
                    if "id" in x:
                        q["id"] = _check_id(x["id"])
                    if "moved_from" in x:
                        q["moved_from"] = _check_moved_from(x["moved_from"])
                    if "converted_at" in x:
                        q["converted_at"] = _when(x["converted_at"], "converted_at")
                    if "via" in x:
                        if x["via"] != "status":
                            raise StatusError('question via must be "status"')
                        q["via"] = x["via"]
                    qs.append(q)
                else:
                    qs.append(_text(x, "question"))
            out[key] = qs
        elif key == "upcoming":
            if not isinstance(val, list):
                raise StatusError("upcoming must be a list")
            items = []
            for x in val:
                _check_upcoming_shape(x)
                try:
                    item = data.parse_upcoming_item(x)
                except (ValueError, TypeError) as exc:
                    label = data.clean(x.get("what", "?")) if isinstance(x, dict) else "?"
                    raise StatusError("bad upcoming item %r (%s)" % (label, data.clean(exc))) from None
                clean_item = {"what": item["what"], "kind": item["kind"]}
                if x.get("due") is not None:
                    clean_item["due"] = x["due"]
                if "id" in x:
                    clean_item["id"] = x["id"]
                if x.get("since") is not None:
                    clean_item["since"] = _when(x["since"], "since")
                if x.get("done"):
                    clean_item["done"] = True
                if "moved_from" in x:
                    clean_item["moved_from"] = _check_moved_from(x["moved_from"])
                if "converted_at" in x:
                    clean_item["converted_at"] = _when(x["converted_at"], "converted_at")
                for hold_field in ("snoozed_until", "done_at"):
                    if hold_field in x:
                        clean_item[hold_field] = x[hold_field]
                items.append(clean_item)
            out[key] = items
        elif key == "watches":
            try:
                out[key] = watches.validate(val)
                if sid:
                    from . import sources
                    for watch in out[key]:
                        if watch["kind"] == "source":
                            sources.validate(watch, sid, session_name)
            except (watches.WatchError, ValueError) as exc:
                raise StatusError(str(exc)) from None
        elif key == "scope":
            out[key] = validate_scope(val)
    return out


def _check_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{8}", value):
        raise StatusError("item id must be eight lowercase hex digits")
    return value


def new_id(used):
    while True:
        value = uuid.uuid4().hex[:8]
        if value not in used:
            used.add(value)
            return value


@contextlib.contextmanager
def locked(folder):
    """Lock the directory so atomic replacements cannot invalidate the lock inode."""
    os.makedirs(folder, exist_ok=True)
    fd = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _unshown_file(folder, sid):
    """A file with this session ID that the board cannot show (hand-written, with no time or name)."""
    for path in sorted(glob.glob(os.path.join(folder, "*.json"))):
        try:
            doc = data.load_json(path)
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict) and doc.get("sessionId") == sid:
            return doc
    return {}


FORK_FLAG = "--fork-session"
# How far from the end of the owner's transcript the continued-in entry may sit. The host writes it
# as the fork starts and the owner's host then appends only a few records, so it lands within a few
# KB of the end; an entry further back than this is not read, and the fork is refused.
FORK_TAIL_BYTES = 1 << 20


class ForkedSid(str):
    """A session id on `taken` or `aside` whose file the caller took over as the owner's fork."""


class LoginSid(str):
    """A stopped owner identified by a login continuation after takeover was already allowed."""


class Caller:
    """What current() needs to tell a fork of a file's owner from another live session: the
    caller's registry record, its process ancestry (data.Ancestry or a stand-in with get(),
    process_args() and process_unreadable) and the folder of session transcripts."""

    def __init__(self, rec, ppids, projects):
        self.rec, self.ppids, self.projects = rec, ppids, projects


def warn_stored_watches(doc, command, err):
    """Report a watch kept for repair only after the takeover has been written."""
    if "watches" in doc:
        try:
            watches.validate(doc["watches"])
        except watches.WatchError as exc:
            print("fleetwatch %s: warning: stored watches need repair (%s)" %
                  (command, data.clean(exc)[:100]), file=err)


def took_over_line(old_sid):
    """The line `status` and `write-status` print after taking over a status file."""
    if isinstance(old_sid, ForkedSid):
        return "took over status file from session %s (this session is its fork)" % shown(old_sid)
    if isinstance(old_sid, LoginSid):
        return "took over status file from session %s (this session is its /login continuation)" % shown(old_sid)
    return "took over status file from session %s (no longer running)" % shown(old_sid)


def aside_line(old_sid, path):
    """The line `status` and `write-status` print after moving a session's file aside."""
    if isinstance(old_sid, ForkedSid):
        return "moved session %s's status file aside to %s (this session is its fork)" % (
            shown(old_sid), shown(path, 500))
    if isinstance(old_sid, LoginSid):
        return "moved session %s's status file aside to %s (this session is its /login continuation)" % (
            shown(old_sid), shown(path, 500))
    return "moved the stopped session %s's status file aside to %s" % (shown(old_sid), shown(path, 500))


def carry_watch_state(old_sids, sid):
    """Move each session's watch state to sid (watches.move_state) after a write that took its
    status file over or moved it aside; returns one line per session whose state could not move."""
    notes = []
    for old_sid in old_sids:
        try:
            watches.move_state(old_sid, sid)
        except (OSError, ValueError, watches.WatchError) as exc:
            notes.append("could not carry session %s's watch state over (%s)" % (shown(old_sid),
                                                                                 data.clean(exc)[:100]))
    return notes


def continued_in(projects, old_sid):
    """The session id the owner's transcript says it continued in: the continuedInSessionId of the
    newest continued-in entry in the last FORK_TAIL_BYTES of <projects>/*/<old_sid>.jsonl (the
    newest file when there are several), else None. An entry naming another session, a candidate
    line that is not JSON, or any error reading is None."""
    paths = prune.transcript_paths({"projects": projects}, old_sid)
    if not paths:
        return None
    path = max(paths, key=os.path.getmtime)
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)    # never block on a FIFO planted at the name
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        start = max(0, info.st_size - FORK_TAIL_BYTES)
        os.lseek(fd, start, os.SEEK_SET)
        chunks, left = [], info.st_size - start
        while left > 0:
            chunk = os.read(fd, min(left, 1 << 16))
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
    finally:
        os.close(fd)
    lines = b"".join(chunks).split(b"\n")
    if start > 0:
        lines = lines[1:]       # the first line is cut off at the tail's start
    for line in reversed(lines):
        if b"continued-in" not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            return None
        if not isinstance(entry, dict) or entry.get("type") != "continued-in":
            continue
        new = entry.get("continuedInSessionId")
        return new if entry.get("sessionId") == old_sid and isinstance(new, str) and new else None
    return None


def is_fork_of_owner(caller, old_sid, sessions_dir):
    """True only when every check shows the caller is the owner's fork, one conversation moved to
    a new session id: the caller's process carries the fork flag, every live record naming the
    owner belongs to an ancestor of it, and the owner's transcript records that it continued in
    the caller's session id (continued_in()). Any doubt, or any error while checking, is False."""
    try:
        rec, ppids = caller.rec, caller.ppids
        pid, sid = rec.get("pid"), rec.get("sessionId")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
            return False
        if not isinstance(sid, str) or not sid or sid == old_sid:
            return False
        # The flag is a cheap first filter only: `ps` flattens argv with spaces, so a quoted prompt
        # holding the flag as a word passes it. The continued-in proof below is what binds the
        # caller to this owner, which makes that harmless.
        read_args = getattr(ppids, "process_args", None)
        args = read_args(pid) if read_args is not None else None
        if getattr(ppids, "process_unreadable", True) or not isinstance(args, str) \
                or FORK_FLAG not in args.split():
            return False
        above, seen, up = set(), {pid}, ppids.get(pid)
        while isinstance(up, int) and up > 1 and up not in seen and len(seen) < 512:
            above.add(up)
            seen.add(up)
            up = ppids.get(up)
        if getattr(ppids, "process_unreadable", True):
            return False
        live = [g.get("pid") for g in data.read_registry(sessions_dir)
                if g.get("sessionId") == old_sid and data.pid_alive(g.get("pid"))]
        if not live or any(p not in above for p in live):
            return False
        return continued_in(caller.projects, old_sid) == sid
    except Exception:
        return False


def current(folder, name, sid, sessions_dir=None, taken=None, aside=None, caller=None, *, stamp=None,
            replacement_watches=None):
    """The caller's status document as shown on the board, subject to ownership of the target.

    When the name's file belongs to a stopped session and the caller already has a file of its
    own (a /rename onto that name), the caller's own document wins, with the stopped file's open
    upcoming items, questions, reminders and watches carried into it (carry()), and (sessionId, path,
    carried) goes on `aside`; the caller must move the file with set_aside() before writing, or
    the write overwrites it. Without a file of its own, the caller takes over the stopped file
    (`taken`). A live owner's file is taken over the same way when the caller is that session's
    fork (is_fork_of_owner(); `caller` is a Caller), and the id goes on `taken` as a ForkedSid.
    """
    target = os.path.join(folder, slug(name) + ".json")
    try:
        doc = data.load_json(target)
        if not isinstance(doc, dict) or doc.get("sessionId") is None:
            return doc
        if doc["sessionId"] != sid:
            old_sid = doc["sessionId"]
            if doc.get("session", name) != name:
                raise StatusError("status file belongs to a differently named session (%s). "
                                  "Use /rename to choose a distinct name" % shown(doc.get("session")), 2)
            fork = False
            if sessions_dir is None or prune.live_now({"sessions": sessions_dir}, time.time(), old_sid, ""):
                fork = sessions_dir is not None and caller is not None \
                    and is_fork_of_owner(caller, old_sid, sessions_dir)
                if not fork:
                    raise StatusError("status file belongs to another live session; /rename one of the two sessions", 2)
            if not fork and caller and index_orphans.login_from(caller.projects, sid) == old_sid:
                old_sid = LoginSid(old_sid)
            own = data.session_status_file(folder, sid)
            if own is not None and aside is not None:
                carried = carry(doc, own, stamp=stamp, replacement_watches=replacement_watches)
                aside.append((ForkedSid(old_sid) if fork else old_sid, target, carried))
                return own
            if "upcoming" in doc and (not isinstance(doc["upcoming"], list)
                                      or any(not isinstance(x, dict) for x in doc["upcoming"])):
                raise StatusError("stored upcoming must be a list of objects. Repair the status file before takeover", 2)
            if taken is not None:
                taken.append(ForkedSid(old_sid) if fork else old_sid)
            return doc
    except FileNotFoundError:
        doc = {}
    except ValueError as exc:
        raise StatusError("status file %s is malformed (%s); move it aside" %
                          (target, data.clean(exc)[:80]), 2) from None
    # The write that follows removes every other file with this session ID, so when the board shows none of them,
    # what one of them holds must still be carried into the new file.
    return data.session_status_file(folder, sid) or doc or _unshown_file(folder, sid)


def _carry_watches(mine, theirs):
    """Keep only additions that leave the combined list runnable, with the caller's watches first."""
    added = []
    if isinstance(theirs, list):
        for watch in theirs:
            if len(mine) + len(added) >= watches.MAX_WATCHES:
                break
            try:
                # Source ownership may still be pending transfer. The runner checks it before fetching.
                watches.validate(mine + added + [watch])
            except (StatusError, watches.WatchError):
                continue
            added.append(watch)
    return added


def carry(stopped, doc, *, stamp=None, replacement_watches=None):
    """Append the stopped document's open upcoming items, questions, reminders and watches to doc, in place.

    Items keep their ids. Without an id, the text must match, and upcoming items also match on kind
    and due date. Both owners' recent clearance records are merged: a cleared item is never carried in, and an
    item this document holds open is never dropped by the stopped file's records.
    Done items and duplicate watches are skipped, as are watches past watches.MAX_WATCHES.
    Returns {field: [carried entries]} for the fields that gained any."""
    carried = {}
    if previous := index_orphans.previous(stopped):
        doc[index_orphans.HISTORY] = previous + index_orphans.previous(doc)
    if "cleared" in stopped or "cleared" in doc:
        doc["cleared"] = [record for records in (doc.get("cleared"), stopped.get("cleared"))
                          if isinstance(records, list) for record in records]
        prune_cleared(doc, stamp or datetime.now().astimezone().isoformat(timespec="seconds"))
        # An item open in this document is live here, whatever the stopped file recorded: a move keeps the item's
        # ID on the receiver and records it as cleared on the holder, so a holder's record for an ID this document
        # holds must not survive the merge, or the next full write from the live file is refused.
        open_ids = {x.get("id") for field in ("upcoming", "questions") for x in doc.get(field) or []
                    if isinstance(x, dict) and x.get("id")}
        doc["cleared"] = [r for r in doc["cleared"] if not (isinstance(r, dict) and r.get("id") in open_ids)]
    find_clearance = _cleared_matcher(doc.get("cleared", []))

    def present(entries, entry, text_key):
        if isinstance(entry, dict) and entry.get("id"):
            return any(isinstance(x, dict) and x.get("id") == entry["id"] for x in entries)
        if text_key == "what":
            return any(isinstance(x, dict) and _same_upcoming(x, entry) for x in entries)
        text = entry.get(text_key) if isinstance(entry, dict) else entry
        return any((x.get(text_key) if isinstance(x, dict) else x) == text for x in entries)

    for field, text_key in (("upcoming", "what"), ("questions", "q")):
        theirs = stopped.get(field)
        if not isinstance(theirs, list):
            continue
        mine = doc.get(field) if isinstance(doc.get(field), list) else []
        for entry in theirs:
            if field == "upcoming" and (not isinstance(entry, dict) or entry.get("done")):
                continue
            if find_clearance(field, entry, check_content=True):
                continue
            if field == "upcoming" and isinstance(entry, dict) and entry.get("id"):
                same = [x for x in mine if isinstance(x, dict) and x.get("id") == entry["id"]]
                if len(same) == 1:
                    now = time.time()
                    hold = data.status_item_hold(entry, now)
                    if hold and not data.status_item_hold(same[0], now):
                        field_name = "done_at" if hold[0] == "done" else "snoozed_until"
                        same[0].pop("snoozed_until", None)
                        same[0][field_name] = entry[field_name]
            if not isinstance(entry, (dict, str)) or present(mine, entry, text_key):
                continue
            mine.append(entry)
            carried.setdefault(field, []).append(entry)
        if field in carried:
            doc[field] = mine
    reminders = doc.get("remind") if isinstance(doc.get("remind"), list) else []
    for item in _reminder_items(stopped.get("remind")):
        if item["what"] not in reminders:
            reminders.append(item["what"])
            carried.setdefault("remind", []).append(item["what"])
    if "remind" in carried:
        doc["remind"] = reminders
    mine = doc.get("watches") if isinstance(doc.get("watches"), list) else []
    # A full replacement spends its watch slots on the submitted list first.
    base = mine if replacement_watches is None else replacement_watches
    added = _carry_watches(base, stopped.get("watches"))
    if added:
        if replacement_watches is None:
            doc["watches"] = mine + added
        carried["watches"] = added
    return carried


def shown(value, limit=40):
    """A value from a status file, which another session may have written, safe on one terminal line:
    data.clean() drops C0 and C1 controls (escape sequences included), and this also drops line and
    paragraph separators and format characters (bidirectional overrides), then caps the length
    (None keeps it whole, for item text)."""
    text = "".join(c for c in data.clean(value) if unicodedata.category(c) not in ("Zl", "Zp", "Cf"))
    return text if limit is None else text[:limit]


def carried_note(old_sid, carried):
    """One line naming what carry() moved from a stopped session, or None when it moved nothing."""
    parts = []
    for field, one, many in (("upcoming", "upcoming item", "upcoming items"), ("questions", "question", "questions"),
                             ("remind", "reminder", "reminders"), ("watches", "watch", "watches")):
        entries = carried.get(field)
        if not entries:
            continue
        if field == "watches":
            names = ["%s %s" % (shown(w.get("kind")), shown(w.get("label") if w.get("kind") == "source"
                                                           else w.get("repo"), 140)) for w in entries]
        elif field == "remind":
            names = [shown(x) for x in entries]
        else:
            names = [shown(x.get("id")) if isinstance(x, dict) and x.get("id") else "(no id)" for x in entries]
        parts.append("%s (%s)" % (data.plural(len(entries), one, many), ", ".join(names)))
    return "carried from session %s: %s" % (shown(old_sid), ", ".join(parts)) if parts else None


def set_aside(folder, aside):
    """Park each stopped session's file from current() in .pruned/; returns (sessionId, new path, carried)."""
    return [(old_sid, prune.park(folder, path, time.time()), carried) for old_sid, path, carried in aside]


def legacy_id(field, entry, used):
    """An ID for an entry written without one, derived from its content so that every call
    (show, a failed match, the write that finally stores it) names it the same way."""
    text = json.dumps([field, entry], sort_keys=True, ensure_ascii=False, default=str)
    for n in range(1000):
        value = hashlib.sha256(("%s\n%d" % (text, n)).encode("utf-8", "surrogatepass")).hexdigest()[:8]
        if value not in used:
            used.add(value)
            return value
    return new_id(used)


def content_id(field, entry):
    """Hash a copy of the item content, without status metadata or its assigned ID."""
    if field == "upcoming":
        content = {"what": entry.get("what"), "kind": data.upcoming_kind(entry)}
        if entry.get("due") is not None:
            content["due"] = entry["due"]
    else:
        content = {"q": entry.get("q")} if isinstance(entry, dict) else {"q": entry}
    return legacy_id(field, content, set())


def item_ids(doc):
    """To-dos and questions share one set of IDs per status file."""
    return {item["id"] for field in ("upcoming", "questions") if isinstance(doc.get(field), list)
            for item in doc[field] if isinstance(item, dict) and isinstance(item.get("id"), str)}


def ensure_ids(doc):
    """Give legacy entries IDs while preserving IDs and all reader-visible fields."""
    used = item_ids(doc)
    for field in ("upcoming", "questions"):
        if field not in doc:
            continue
        entries = []
        for entry in doc[field]:
            if field == "questions" and isinstance(entry, str):
                entry = {"q": entry}
            if isinstance(entry, dict) and not entry.get("id"):
                entry["id"] = legacy_id(field, entry, used)
            entries.append(entry)
        doc[field] = entries
    return doc


def item_label(item):
    return data.upcoming_text(item) if isinstance(item, dict) else ""


def _matches_selector(item, selector):
    return selector == item.get("id") or selector.casefold() == item_label(item).casefold()


def _selector_matches(entries, selector):
    return [i for i, x in enumerate(entries) if isinstance(x, dict) and _matches_selector(x, selector)]


def _named_items(before, selectors, flag):
    named = set()
    for selector in selectors:
        matches = _selector_matches(before, selector)
        if len(matches) != 1:
            candidates = [before[i] for i in matches] if matches else [x for x in before if isinstance(x, dict)]
            listing = "; ".join("%s %s" % (x.get("id", "(no id)"), item_label(x))
                                for x in candidates) or "(none)"
            raise StatusError("--%s %r matches %d items; candidates: %s" %
                              (flag, selector, len(matches), listing), 2)
        named.add(matches[0])
    return named


def _named_drops(before, selectors, upcoming_count, pairs):
    """The stored indexes `--drop` names. Shared text can authorize removing reminders
    once any ambiguous upcoming removals are named by their own selectors."""
    selections = [(selector, _selector_matches(before, selector)) for selector in selectors]
    explicit = {matches[0] for _, matches in selections if len(matches) == 1}
    named = explicit.copy()
    for selector, matches in selections:
        if len(matches) == 1:
            continue
        upcoming = [i for i in matches if i < upcoming_count]
        if len(upcoming) < len(matches) and (len(upcoming) <= 1 or all(i in pairs or i in explicit for i in upcoming)):
            named.update(i for i in matches if i not in pairs)
        else:
            named |= _named_items(before, [selector], "drop")
    return named


def _effective_due(value):
    if value is None:
        return None
    due, has_time = data.parse_due(value)
    if not has_time:
        due = due.replace(hour=23, minute=59, second=59, microsecond=999999)
    return due.astimezone(timezone.utc)


def _same_text(old, item):
    return item_label(old).casefold() == item_label(item).casefold()


def _same_kind_and_due(old, item):
    return old.get("due") == item.get("due") and data.upcoming_kind(old) == data.upcoming_kind(item)


def _same_upcoming(old, item):
    return (_same_kind_and_due(old, item) and item_label(old) == item_label(item) and
            bool(old.get("done")) == bool(item.get("done")) and
            (not old.get("id") or not item.get("id") or old["id"] == item["id"]))


def _pair_upcoming(before, after):
    """Pair stored and replacement indexes by ID, unchanged content, then legacy text."""
    pairs = {}
    stored = {i: x for i, x in enumerate(before) if isinstance(x, dict)}
    remaining = {i: x for i, x in enumerate(after) if isinstance(x, dict)}
    old_ids = {x["id"] for x in stored.values() if x.get("id")}

    def pair_matches(matches):
        for old_index, item in stored.items():
            if old_index in pairs:
                continue
            index = next((i for i, x in remaining.items() if matches(item, x)), None)
            if index is not None:
                pairs[old_index] = index
                remaining.pop(index)

    pair_matches(lambda old, item: old.get("id") and old["id"] == item.get("id"))
    remaining = {i: x for i, x in remaining.items() if x.get("id") not in old_ids}
    # Reserve unchanged entries before matching edits or completion markers by text.
    pair_matches(_same_upcoming)
    pair_matches(lambda old, item: _same_text(old, item) and _same_kind_and_due(old, item)
                 and bool(old.get("done")) == bool(item.get("done")))
    pair_matches(lambda old, item: _same_text(old, item) and _same_kind_and_due(old, item))
    pair_matches(_same_text)
    return pairs


def _check_due_dates(before, after, pairs, submitted_count):
    """Require dates in the payload, except for unchanged undated items from the stored file."""
    warnings = []
    prior = {index: old_index for old_index, index in pairs.items()}
    for index, item in enumerate(after[:submitted_count]):
        if item.get("due") is not None or item.get("done"):
            continue
        old_index = prior.get(index)
        if old_index is None or not _same_upcoming(before[old_index], item):
            label = shown(item["what"], None)
            raise StatusError("bad upcoming item %r: %s" % (label, DUE_REQUIRED))
        warnings.append("upcoming item %r has no due date; add due in upcoming or finish it with "
                        "fleetwatch status todo done." % shown(item["what"], None))
    return warnings


def _reminder_items(entries):
    if not isinstance(entries, list):
        return []
    items = [{"what": _text(x, "remind entry"), "kind": "todo"} for x in entries if isinstance(x, str)]
    return [x for x in items if x["what"].strip()]     # a blank entry holds nothing to protect


def _check_reminders(submitted, prior):
    """Allow only as many copies of each reminder as the stored file already holds."""
    stored = Counter(item["what"] for item in prior)
    warnings = []
    for item in submitted:
        text = item["what"]
        label = shown(text, None)
        if not stored.get(text):
            raise StatusError("bad remind item %r: %s; use upcoming with a due date" % (label, DUE_REQUIRED))
        stored[text] -= 1
        warnings.append("remind item %r has no due date; move it to upcoming with a due date." % label)
    return warnings


def _protected_question(item):
    return isinstance(item, dict) and (item.get("moved_from") or item.get("via") == "status")


def _guard_protected_questions(old, doc, drops):
    """Refuse to omit moved or status-added questions unless --drop names them by ID or text.
    Return the unused selectors for the upcoming checks."""
    before = old.get("questions", [])
    before = [x for x in before if _protected_question(x)] if isinstance(before, list) else []
    if not before:
        return drops
    after = doc.get("questions", [])
    after = after if isinstance(after, list) else []
    kept = {x["id"] for x in after if isinstance(x, dict) and x.get("id")}
    legacy = Counter(x.get("q") for x in after if isinstance(x, dict) and _protected_question(x)
                     and not x.get("id") and isinstance(x.get("q"), str))
    named, rest = set(), []
    for selector in drops:
        matches = [i for i, x in enumerate(before) if selector == x.get("id")
                   or selector.casefold() == data.clean(x.get("q", "")).strip().casefold()]
        if len(matches) > 1:
            listing = "; ".join("%s %s" % (before[i].get("id", "(no id)"), shown(before[i].get("q", ""), None))
                                for i in matches)
            raise StatusError("--drop %r matches %d items; candidates: %s" % (selector, len(matches), listing), 2)
        if matches:
            named.add(matches[0])
        else:
            rest.append(selector)
    for index, item in enumerate(before):
        if item.get("id") in kept or index in named:
            continue
        if not item.get("id") and legacy[item.get("q")]:
            legacy[item["q"]] -= 1
            continue
        ident = item.get("id") or shown(item.get("q", ""), None)
        raise StatusError("refusing to drop protected item %r; use --drop %r or fleetwatch status question answer %s"
                          % (shown(item.get("q", ""), None), ident, ident), 2)
    return rest


def prune_cleared(doc, stamp, revives=()):
    """Keep recent clearance records, excluding IDs explicitly revived by this write."""
    if "cleared" not in doc:
        return
    records = doc["cleared"]
    cutoff = data.to_epoch(stamp) - CLEARED_RETENTION_S
    doc["cleared"] = [
        record for record in (records if isinstance(records, list) else [])
        if isinstance(record, dict) and isinstance(record.get("id"), str)
        and record["id"] not in revives and isinstance(record.get("by"), str)
        and isinstance(record.get("at"), str)
        and (at := data.to_epoch(record["at"])) is not None and at >= cutoff
    ]


def _cleared_matcher(records):
    by_id = {record["id"]: record for record in records}
    by_content = {record["content_id"]: record for record in records
                  if isinstance(record.get("content_id"), str)}
    legacy = {record["id"]: record for record in records if not isinstance(record.get("content_id"), str)}

    def match(field, item, *, check_content=False):
        if not records or not (isinstance(item, dict) or field == "questions" and isinstance(item, str)):
            return None
        ident = item.get("id") if isinstance(item, dict) else None
        if isinstance(ident, str) and ident in by_id:
            return by_id[ident]
        if ident and not check_content:
            return None
        if record := by_content.get(content_id(field, item)):
            return record
        if legacy:
            # Records without a content hash can match IDs derived from the original entry.
            content = {k: v for k, v in item.items() if k != "id"} if isinstance(item, dict) else {"q": item}
            return legacy.get(legacy_id(field, content, set()))
        return None

    return match


def _guard_cleared(submitted, records):
    """Refuse to resend a recently cleared ID or the same content without an ID."""
    find_clearance = _cleared_matcher(records)
    for field, text_key in (("upcoming", "what"), ("questions", "q")):
        for item in submitted.get(field, []):
            if record := find_clearance(field, item):
                text = item[text_key] if isinstance(item, dict) else item
                raise StatusError("refusing to revive %r (%s), cleared at %s by fleetwatch %s; use --revive %s"
                                  % (shown(text, None), record["id"], shown(record["at"]),
                                     ("" if record["by"] == "handover" else "status ") + shown(record["by"]),
                                     record["id"]), 2)


def guard_changes(old, doc, drops, changes, submitted_count, submitted_reminders):
    """Check submitted due dates and protect stored items and reminders from silent loss or weakening."""
    old = old if isinstance(old, dict) else {}
    drops = _guard_protected_questions(old, doc, drops)
    before = old.get("upcoming", [])
    before = before if isinstance(before, list) else []
    after = doc.get("upcoming", [])
    pairs = _pair_upcoming(before, after)
    upcoming_count = len(before)
    prior_reminders = _reminder_items(old.get("remind"))
    reminders = _reminder_items(doc.get("remind"))
    if prior_reminders:
        # A dated item can replace a reminder, but only if it is new to upcoming.
        used = set(pairs.values())
        available = [i for i, item in enumerate(after) if i not in used and isinstance(item, dict)
                     and (item.get("due") is not None or item.get("done"))]
        available.extend(range(len(after), len(after) + len(reminders)))
        after = after + reminders
        matches = _pair_upcoming(prior_reminders, [after[i] for i in available])
        pairs.update((len(before) + i, available[j]) for i, j in matches.items())
        before = before + prior_reminders
    warnings = _check_due_dates(before, after, pairs, submitted_count)
    if submitted_reminders:
        warnings.extend(_check_reminders(reminders, prior_reminders))
    removed = []
    named_drops = _named_drops(before, drops, upcoming_count, pairs)
    named_changes = _named_items(before, changes, "change")
    for old_index, item in enumerate(before):
        if not isinstance(item, dict):
            continue
        replacement = after[pairs[old_index]] if old_index in pairs else None
        named_drop = old_index in named_drops
        named_change = old_index in named_changes
        done = bool(replacement and replacement.get("done"))
        if replacement is None or done:
            removed.append(item)
        if done:
            continue
        try:
            due = _effective_due(item.get("due"))
        except (ValueError, OverflowError):
            if named_drop and replacement is None:
                continue
            selector = item.get("id") or repr(item_label(item))
            raise StatusError("invalid due for stored item %r. Use fleetwatch status todo done %s to remove it"
                              % (item_label(item), selector), 2)
        try:
            replacement_due = _effective_due(replacement.get("due")) if replacement else None
        except (ValueError, OverflowError):
            raise StatusError("invalid due for item %r" % item_label(replacement), 2)
        weakened = False
        if replacement:
            same_id = item.get("id") and replacement.get("id") == item["id"]
            changed_text = same_id and item_label(item) != item_label(replacement)
            # A reminder has no kind of its own, so a dated item of any kind may replace it.
            changed_kind = (old_index < upcoming_count
                            and data.upcoming_kind(item) != data.upcoming_kind(replacement))
            later_due = due is not None and (replacement_due is None or replacement_due > due)
            weakened = changed_text or changed_kind or later_due
        if (replacement is None and not named_drop) or (weakened and not named_change):
            action = "change" if weakened else "drop"
            alternative = (" or fleetwatch status todo %s" % ("done" if action == "drop" else "remove")
                           if old_index < upcoming_count else "")
            raise StatusError("refusing to %s protected item %r; use --%s %r%s"
                              % (action, item_label(item), action, item.get("id") or item_label(item), alternative), 2)
    return removed, warnings


def carry_ids(old, doc, notes=None):
    """A full write keeps IDs when the caller supplies the same item without its ID."""
    old = old if isinstance(old, dict) else {}
    upcoming, questions = doc.get("upcoming", []), doc.get("questions", [])
    used = {x["id"] for entries in (upcoming, questions) for x in entries if isinstance(x, dict) and x.get("id")}
    prior = old.get("upcoming", [])
    pairs = _pair_upcoming(prior, upcoming) if isinstance(prior, list) else {}
    for old_index, index in pairs.items():
        stored, entry = prior[old_index], upcoming[index]
        ident = stored.get("id")
        if ident and ident not in used and not entry.get("id") and _same_text(stored, entry):
            entry["id"] = ident
            used.add(ident)
    legacy_items = {index for old_index, index in pairs.items() if not prior[old_index].get("id")}
    for index, entry in enumerate(upcoming):
        if index not in legacy_items and isinstance(entry, dict) and not entry.get("id"):
            entry["id"] = new_id(used)

    prior = old.get("questions", [])
    prior = prior if isinstance(prior, list) else []
    legacy = Counter(x if isinstance(x, str) else x.get("q") for x in prior
                     if isinstance(x, str) or isinstance(x, dict) and not x.get("id") and isinstance(x.get("q"), str))
    for index, entry in enumerate(questions):
        text = entry.get("q") if isinstance(entry, dict) else entry
        if isinstance(entry, dict) and entry.get("id"):
            continue
        if not isinstance(text, str):
            continue
        ident = next((x["id"] for x in prior if isinstance(x, dict) and x.get("q") == text
                      and x.get("id") and x["id"] not in used), None)
        if ident:
            used.add(ident)
        elif legacy[text]:
            legacy[text] -= 1
            continue
        else:
            ident = new_id(used)
        questions[index] = {**(entry if isinstance(entry, dict) else {"q": text}), "id": ident}
    # A moved to-do keeps its stamp too, so a re-run after a crashed move still finishes the removal.
    prior_up = old.get("upcoming", [])
    stamps_up = {x["id"]: x["moved_from"] for x in prior_up
                 if isinstance(x, dict) and x.get("id") and x.get("moved_from")} if isinstance(prior_up, list) else {}
    for entry in upcoming:
        if isinstance(entry, dict) and entry.get("id") in stamps_up and "moved_from" not in entry:
            entry["moved_from"] = stamps_up[entry["id"]]
    held_up = {x["id"]: x for x in prior_up if isinstance(x, dict) and x.get("id")} if isinstance(prior_up, list) else {}
    for entry in upcoming:
        if isinstance(entry, dict) and entry.get("id") in held_up:
            if "since" not in entry and "since" in held_up[entry["id"]]:
                entry["since"] = held_up[entry["id"]]["since"]
            stored = held_up[entry["id"]]
            hold = data.status_item_hold(stored, time.time())
            if hold:
                field, other = ("done_at", "snoozed_until") if hold[0] == "done" else ("snoozed_until", "done_at")
                if notes is not None and (other in entry or field in entry and entry[field] != stored[field]):
                    notes.append("kept stored %s for %s, ignoring the submitted hold. "
                                 "Use fleetwatch status todo edit to change it" % (field, shown(entry["id"])))
                entry.pop(other, None)
                entry[field] = stored[field]
    # A question must keep its age and protection when the replacement supplies its ID alone.
    protected = {x["id"]: x for x in prior if _protected_question(x) and x.get("id")}
    for entry in questions:
        if isinstance(entry, dict) and entry.get("id") in protected:
            stored = protected[entry["id"]]
            for stamp in ("moved_from", "via", "since"):
                if stamp in stored:
                    entry.setdefault(stamp, stored[stamp])


def _text_of(entry, text_key):
    raw = entry.get(text_key) if isinstance(entry, dict) else entry
    return data.clean(raw).strip().casefold() if isinstance(raw, str) else ""


def keep_conversions(old, doc, drops):
    """Keep each item another writer converted (it carries `converted_at`) in its converted form when
    a full write resends it in its old form: the same ID, or the same text when the resent entry has
    no ID. The resent entry is left out and the stored item kept, as snooze and done survive a full
    write. A `--drop` that names the converted item lets the write through unchanged. Returns (the
    selectors no converted question consumed, one note per kept item)."""
    rest, notes = list(drops), []
    if not isinstance(old, dict):
        return rest, notes
    for field, other, noun, text_key, other_key, verb in (
            ("questions", "upcoming", "question", "q", "what", "answer it"),
            ("upcoming", "questions", "to-do", "what", "q", "finish it")):
        stored = old.get(field)
        for item in stored if isinstance(stored, list) else []:
            if not isinstance(item, dict) or not item.get("converted_at") or not item.get("id"):
                continue
            ident, text = item["id"], _text_of(item, text_key)
            named = [s for s in drops if s == ident or s.casefold() == text]
            if named:
                # The guards consume --drop for to-dos and protected questions.
                if field == "questions" and not _protected_question(item):
                    rest = [s for s in rest if s not in named]
                continue
            resent = doc.get(other)
            if not isinstance(resent, list):
                continue
            stale = [i for i, x in enumerate(resent) if (isinstance(x, dict) and x.get("id") == ident) or
                     (not (isinstance(x, dict) and x.get("id")) and _text_of(x, other_key) == text)]
            if not stale:
                continue
            for i in reversed(stale):
                del resent[i]
            kept = doc.setdefault(field, [])
            if not any((isinstance(x, dict) and x.get("id") == ident) or
                       (not (isinstance(x, dict) and x.get("id")) and _text_of(x, text_key) == text) for x in kept):
                kept.append(copy.deepcopy(item))
            notes.append("kept %s as a %s (converted %s); %s or convert it back with fleetwatch status"
                         % (shown(ident), noun, shown(item["converted_at"][:10]), verb))
    return rest, notes


def _holds(entries, entry):
    """True when entries already hold this upcoming item, question or reminder (by id, else by content)."""
    if isinstance(entry, dict) and entry.get("id"):
        return any(isinstance(x, dict) and x.get("id") == entry["id"] for x in entries)
    return entry in entries


def removed_questions(old, doc):
    """Questions absent from a full replacement, including duplicate legacy questions."""
    before = old.get("questions", []) if isinstance(old, dict) else []
    after = doc.get("questions", [])
    remaining = list(after) if isinstance(after, list) else []
    removed = []
    for entry in before if isinstance(before, list) else []:
        text = entry.get("q", "") if isinstance(entry, dict) else entry
        ident = entry.get("id") if isinstance(entry, dict) else None
        match = next((i for i, candidate in enumerate(remaining)
                      if (ident and isinstance(candidate, dict) and candidate.get("id") == ident) or
                      (not ident and (candidate.get("q", "") if isinstance(candidate, dict) else candidate) == text)),
                     None)
        if match is None:
            removed.append((ident or "(no id)", text))
        else:
            remaining.pop(match)
    return removed


def dropped_watches(old, doc):
    """How many watches the prior file declares that this replacement leaves out."""
    if "watches" in doc:
        return 0
    return len(old["watches"]) if isinstance(old, dict) and isinstance(old.get("watches"), list) else 0


def build_document(fields, name, session_id, now=None):
    doc = {"session": name, "sessionId": session_id,
           "updated": (now or datetime.now().astimezone()).isoformat(timespec="seconds")}
    doc.update(fields)
    return doc


def _document_json(doc):
    doc = dict(doc)
    # Reserve even IDs that occur later so a repair cannot displace another item.
    used = item_ids(doc)
    seen = set()
    for field in ("upcoming", "questions"):
        if not isinstance(doc.get(field), list):
            continue
        doc[field] = [dict(item) if isinstance(item, dict) else item for item in doc[field]]
        for entry in doc[field]:
            if not isinstance(entry, dict):
                continue
            if field == "upcoming":
                entry.pop("yours", None)
            ident = entry.get("id")
            if isinstance(ident, str):
                if ident in seen:
                    entry["id"] = new_id(used)
                seen.add(ident)
    return json.dumps(doc, indent=1, ensure_ascii=False)


def _remove_copies(folder, target, sid):
    """Remove the files other than target that hold sessionId `sid`: older copies of one session."""
    removed = []
    for path in sorted(glob.glob(os.path.join(folder, "*.json"))):
        if os.path.abspath(path) == os.path.abspath(target):
            continue
        try:
            other = data.load_json(path)
        except Exception:
            continue
        if isinstance(other, dict) and other.get("sessionId") == sid:
            os.unlink(path)
            removed.append(path)
    return removed


def write_document(folder, doc):
    """Write doc atomically as <slug>.json, then remove other files holding the same sessionId."""
    target = os.path.join(folder, slug(doc["session"]) + ".json")
    atomic_write(target, _document_json(doc) + "\n")
    return target, _remove_copies(folder, target, doc["sessionId"])


def write_document_at(path, doc, expect_sid):
    """Write another session's document back to the file it was read from. Call it holding the
    status lock. The file must still hold sessionId `expect_sid`; with expect_sid None it must not
    exist yet (a session's first status file). A file that belongs to any other session is never
    replaced or removed: a name shared by two sessions, or an empty one, must not pick the path."""
    sid = doc.get("sessionId")
    if not isinstance(doc.get("session"), str) or not data.clean(doc["session"]).strip():
        raise StatusError("a status document without a session name cannot be written", 2)
    if not isinstance(sid, str) or not sid or sid != (expect_sid or sid):
        raise StatusError("a status document must keep the sessionId of the file it was read from", 2)
    label = shown(os.path.basename(path), 200)
    try:
        found = data.load_json(path)
    except FileNotFoundError:
        found = None
    except ValueError:
        raise StatusError("status file %s is malformed; nothing written to it" % label, 2) from None
    if expect_sid is None and found is not None:
        raise StatusError("status file %s already exists; nothing written to it" % label, 2)
    if expect_sid is not None and (not isinstance(found, dict) or found.get("sessionId") != expect_sid):
        raise StatusError("status file %s no longer belongs to session %s; nothing written to it"
                          % (label, shown(expect_sid)), 2)
    # A board snapshot may still point at the file under the session's previous name.
    for other in glob.glob(os.path.join(glob.escape(os.path.dirname(path)), "*.json")):
        if os.path.abspath(other) == os.path.abspath(path):
            continue
        try:
            copy_doc = data.load_json(other)
        except (OSError, ValueError):
            continue
        if isinstance(copy_doc, dict) and copy_doc.get("sessionId") == sid:
            if found is None or (data.to_epoch(copy_doc.get("updated")) or 0) >= (data.to_epoch(found.get("updated")) or 0):
                raise StatusError("another status file for this session may be newer, refresh before editing", 2)
    atomic_write(path, _document_json(doc) + "\n")
    return path, []


def build_parser():
    p = argparse.ArgumentParser(
        prog="fleetwatch write-status",
        description="Write this session's status file from JSON on stdin (persona, cadence_min, "
                    "working_on, questions, upcoming, remind, watches, scope). "
                    "Start a full write from the live file at fleetwatch write-status --print-path. "
                    "A takeover carries the old file forward. A write that omits upcoming is refused "
                    "while a protected item is stored unless you explicitly drop it. Stored reminders and moved "
                    "questions are protected too. Questions created by status carry via=\"status\" and require "
                    "--drop or status question answer if omitted. "
                    "For single changes use fleetwatch status.")
    p.add_argument("--print-path", action="store_true", help="print the file it would write and exit")
    p.add_argument("--dry-run", action="store_true", help="print the JSON it would write and exit")
    p.add_argument("--force", action="store_true",
                   help="write even when this session looks like a helper (worktree lane or headless run)")
    p.add_argument("--drop", action="append", default=[], metavar="ID-OR-TEXT",
                   help="allow removal of this protected upcoming item, reminder or question")
    p.add_argument("--change", action="append", default=[], metavar="ID-OR-TEXT",
                   help="allow changing the text, kind, or due date of this protected upcoming item")
    p.add_argument("--revive", action="append", default=[], metavar="ID",
                   help="remove this item's recent clearance record so its ID or ID-less content can be resent")
    p.add_argument("--sessions-dir")
    p.add_argument("--status-dir")
    return p


def run(argv, stdin, out, err, paths=None, ppids=None, start_pid=None, now=None):
    args = build_parser().parse_args(argv)
    paths = dict(paths or data.default_paths())
    for key, val in (("sessions", args.sessions_dir), ("status", args.status_dir)):
        if val:
            paths[key] = val
    try:
        if ppids is None:
            ppids = data.Ancestry(paths.get("ps"))
        rec = find_record(paths["sessions"], ppids, os.getpid() if start_pid is None else start_pid)
        name, unnamed = status_name(rec)
        sid = rec["sessionId"]
        target = os.path.join(paths["status"], slug(name) + ".json")
        if args.print_path:
            print(target, file=out)
            return 0
        reason = None if args.force else helper_reason(rec)
        if reason:
            raise StatusError("%s (--force writes anyway)" % reason, 3)
        raw = stdin.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            raise StatusError("the payload is too large")
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise StatusError("stdin is not valid JSON (%s)" % data.clean(exc)[:60]) from None
        submitted = validate(payload, sid, name)
        doc = build_document(submitted, name, sid, now)
        with locked(paths["status"]):
            taken, aside = [], []
            old = current(paths["status"], name, sid, paths["sessions"], taken, aside,
                          Caller(rec, ppids, paths.get("projects")), stamp=doc["updated"],
                          replacement_watches=submitted.get("watches", []))
            managed = [item for item in old.get("questions", [])
                       if index_orphans.managed(item, old)] if isinstance(old, dict) \
                and isinstance(old.get("questions"), list) else []
            for item in managed:
                ident = item.get("id")
                if ident in args.drop or any(isinstance(entry, dict) and entry.get("id") == ident
                                             for entry in submitted.get("upcoming", [])) or any(
                        isinstance(entry, dict) and entry.get("id") == ident and entry.get("q") != item.get("q")
                        for entry in submitted.get("questions", [])):
                    raise StatusError("index ownership advisory cannot be changed; transfer the index instead", 2)
            if taken:
                doc = {**old, **doc}
            if isinstance(old, dict) and "cleared" in old:
                doc["cleared"] = old["cleared"]
                prune_cleared(doc, doc["updated"], args.revive)
                _guard_cleared(submitted, doc.get("cleared", []))
            if unnamed:
                doc["unnamed"] = True
            else:
                doc.pop("unnamed", None)
            # A rename onto a stopped session's name carries that session's open items: they are
            # already in `old` (current() merged them), and go into this write whatever its payload
            # holds, since the caller has never seen them. A watch the payload omits is still noted.
            carried = {}
            for _sid, _path, items in aside:
                for field, entries in items.items():
                    carried.setdefault(field, []).extend(entries)
            dropped = dropped_watches(old, doc)
            for field, entries in carried.items():
                doc[field] = list(doc.get(field, [])) + [x for x in entries if not _holds(doc.get(field, []), x)]
            drops, kept_notes = keep_conversions(old, doc, args.drop)
            carry_ids(old, doc, kept_notes)
            index_notes = index_orphans.sync(doc, old, taken, aside, doc["updated"])
            removed_q = removed_questions(old, doc)
            removed, warnings = guard_changes(old, doc, drops, args.change,
                                              len(payload.get("upcoming", [])), "remind" in payload)
            if "upcoming" in doc:
                doc["upcoming"] = [x for x in doc["upcoming"] if not x.get("done")]
            if "working_on" in payload and settings.untracked_wait(doc, err=err):
                print("fleetwatch write-status: warning: waiting on you, no to-do; add one with "
                      'fleetwatch status todo add "..." --kind checkin --due <date>', file=err)
            dropped_scope = "scope" not in doc and isinstance(old, dict) and bool(old.get("scope"))
            if not doc.get("scope"):
                doc.pop("scope", None)
            if "cadence_min" in payload and "working_on" not in payload:
                print("fleetwatch write-status: note: a looping session should write working_on every firing",
                      file=err)
            for warning in warnings + index_notes:
                print("fleetwatch write-status: warning: " + warning, file=err)
            for note in kept_notes:
                print("fleetwatch write-status: note: " + note, file=err)
            if args.dry_run:
                print(_document_json(doc), file=out)
                return 0
            parked = set_aside(paths["status"], aside)
            target, _ = write_document(paths["status"], doc)
            unmoved = carry_watch_state(taken + [old_sid for old_sid, _p, _c in parked], sid)
        print("wrote %s" % target, file=out)
        for old_sid, path, items in parked:
            print(aside_line(old_sid, path), file=out)
            note = carried_note(old_sid, items)
            if note:
                print(note, file=out)
        if taken:
            print(took_over_line(taken[0]), file=out)
            warn_stored_watches(doc, "write-status", err)
        for line in unmoved:
            print("fleetwatch write-status: warning: " + line, file=err)
        for item in removed:
            print("fleetwatch write-status: removed %s: %s" % (shown(item.get("id", "(no id)")),
                                                              shown(item_label(item), None)), file=err)
        for ident, question in removed_q:
            print("fleetwatch write-status: removed question %s: %s" %
                  (shown(ident), shown(question, None)), file=err)
        print("fleetwatch write-status: note: use fleetwatch status for single changes", file=err)
        if dropped:
            print("fleetwatch write-status: note: this write drops the %s the last status declared; send "
                  "\"watches\" on every write to keep them" % data.plural(dropped, "watch", "watches"), file=err)
        if dropped_scope:
            print('fleetwatch write-status: note: this write drops the scope the last status declared; send '
                  '"scope" on every write to keep it', file=err)
        return 0
    except StatusError as exc:
        print("fleetwatch write-status: %s" % exc, file=err)
        return exc.code
    except OSError as exc:
        print("fleetwatch write-status: %s" % data.clean(exc)[:100], file=err)
        return 1


def main(argv):
    return run(argv, sys.stdin, sys.stdout, sys.stderr)
