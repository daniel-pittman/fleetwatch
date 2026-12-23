"""Change one part of the calling session's status file."""
import argparse
import copy
import glob
import json
import os
import sys
import time
from datetime import datetime

from . import data, holds, index_orphans, prune, settings, write_status


class _RemovedTheirs(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        raise write_status.StatusError("--theirs was removed in 1.4: every to-do is shown to you; "
                                       "keep a session's own task in its notes", 2)


def parser():
    p = argparse.ArgumentParser(prog="fleetwatch status", description="Change this session's status by intent.")
    p.add_argument("--sessions-dir")
    p.add_argument("--status-dir")
    p.add_argument("--force", action="store_true", help="allow a helper session to report status")
    subs = p.add_subparsers(dest="command", required=True)
    todo = subs.add_parser("todo")
    todo_sub = todo.add_subparsers(dest="action", required=True)
    add = todo_sub.add_parser("add")
    add.add_argument("what")
    add.add_argument("--due", required=True)
    add.add_argument("--kind", choices=sorted(data.KINDS), default="todo")
    add.add_argument("--theirs", "--not-yours", action=_RemovedTheirs, nargs=0, help=argparse.SUPPRESS)
    edit = todo_sub.add_parser("edit", help="change a to-do's due date, text or kind, keeping its ID")
    edit.add_argument("match", help="an item ID or unique part of its text")
    edit.add_argument("--due")
    edit.add_argument("--text")
    edit.add_argument("--kind", choices=sorted(data.KINDS))
    edit.add_argument("--snooze", help="snooze until a local date after today and clear done_at: "
                      "tomorrow, YYYY-MM-DD, YYYYMMDD, 3d, 2w, fri, dec 15, 15 dec, 12/15 (US), or 15 "
                      "(today is refused for a snooze; the due-date picker accepts it)")
    edit.add_argument("--unsnooze", action="store_true", help="remove this item's snoozed_until decision")
    edit.add_argument("--undone", action="store_true", help="remove this item's done_at decision")
    for action in ("done", "remove"):
        cmd = todo_sub.add_parser(action)
        cmd.add_argument("match", help="an item ID or unique part of its text")
    todo_sub.add_parser("to-question", help="raise an open to-do as a question, keeping its ID").add_argument(
        "match", help="an item ID or unique part of its text")
    _transfer_parsers(todo_sub, "to-do")
    question = subs.add_parser("question")
    question_sub = question.add_subparsers(dest="action", required=True)
    question_sub.add_parser("add").add_argument("text")
    question_sub.add_parser("answer").add_argument("match", help="an item ID or unique part of its text")
    to_todo = question_sub.add_parser("to-todo", help="defer a question to a dated to-do, keeping its ID")
    to_todo.add_argument("match", help="an item ID or unique part of its text")
    to_todo.add_argument("--due", required=True)
    to_todo.add_argument("--kind", choices=sorted(data.KINDS), default="checkin")
    q_edit = question_sub.add_parser("edit", help="reword a question, keeping its ID and since")
    q_edit.add_argument("match", help="an item ID or unique part of its text")
    q_edit.add_argument("--text", required=True)
    _transfer_parsers(question_sub, "question")
    subs.add_parser("working-on").add_argument("text")
    show = subs.add_parser("show")
    show.add_argument("--json", action="store_true")
    scope = subs.add_parser("scope", help="show or change which fleet lesson areas are off")
    scope.add_argument("area", nargs="?")
    scope.add_argument("setting", nargs="?", choices=("off", "on"))
    clear = subs.add_parser("clear", help="remove a list of items and record their clearances")
    group = clear.add_mutually_exclusive_group(required=True)
    group.add_argument("--upcoming", action="store_true")
    group.add_argument("--questions", action="store_true")
    return p


def _transfer_parsers(sub, noun):
    """The `move` and `pull` commands of one item kind."""
    for action, flag, help_text in (
            ("move", "--to", "hand a %s to another session, keeping its ID and every field" % noun),
            ("pull", "--from", "take a %s from a session that is no longer running" % noun)):
        cmd = sub.add_parser(action, help=help_text)
        cmd.add_argument("match", nargs="?", help="an item ID (or prefix of 4 or more characters) or unique part "
                                                  "of its text; omit with --all")
        cmd.add_argument("--all", action="store_true", help="every %s instead of one" % noun)
        cmd.add_argument(flag, required=True, dest="other", metavar="SESSION", help="a session name or session ID")


def _match(entries, query, field):
    if not query.strip():
        raise write_status.StatusError("match must not be empty", 2)
    if len(query) < 4 and any(isinstance(item, dict) and item.get("id", "").startswith(query.lower())
                              for item in entries):
        raise write_status.StatusError("an item ID prefix needs at least 4 characters", 2)
    choices = []
    for index, item in enumerate(entries):
        label = item.get(field, "") if isinstance(item, dict) else str(item)
        ident = item.get("id", "") if isinstance(item, dict) else ""
        if query.casefold() in label.casefold() or ident.startswith(query.lower()):
            choices.append((index, ident, label))
    if len(choices) == 1:
        return choices[0][0]
    candidates = choices if choices else [
        (i, x.get("id", ""), x.get(field, "")) for i, x in enumerate(entries) if isinstance(x, dict)]
    listing = "; ".join("%s %s" % (write_status.shown(ident), write_status.shown(label, None))
                        for _, ident, label in candidates) or "(none)"
    raise write_status.StatusError("%s match %r; candidates: %s" % (
        "ambiguous" if choices else "no", query, listing), 2)


def convert_item(doc, source, query, due=None, kind="checkin", now=None):
    """Convert the one item `query` matches; see convert_at."""
    field, text_key = ("questions", "q") if source == "question" else ("upcoming", "what")
    return convert_at(doc, source, _match(doc.setdefault(field, []), query, text_key), due, kind, now)


def convert_at(doc, source, index, due=None, kind="checkin", now=None):
    """Convert the item at `index` of its list in place. Call it holding the status lock, after
    write_status.ensure_ids. A refusal raises before anything changes. The moved item carries
    `converted_at`, which lets a later full write from the owner keep this form (write_status)."""
    now = now or datetime.now().astimezone()
    stamp = now.isoformat(timespec="seconds")
    field, destination = ("questions", "upcoming") if source == "question" else ("upcoming", "questions")
    old = doc[field][index]
    ident = write_status.shown(old.get("id", ""))
    if source == "question":
        item = {"id": old["id"], "what": old["q"], "due": due, "kind": kind}
        if "since" in old:
            item["since"] = old["since"]
        noun, message = "to-do", "deferred question %s to a to-do due %s" % (ident, due)
    else:
        if old.get("done") or old.get("done_at"):
            raise write_status.StatusError("to-do %s is done; undo it before raising it as a question" % ident, 2)
        hold = data.status_item_hold(old, now.timestamp())
        if hold and hold[0] == "snoozed":
            raise write_status.StatusError("%s is snoozed until %s; unsnooze it first"
                                           % (ident, write_status.shown(old["snoozed_until"])), 2)
        item = {"id": old["id"], "q": old["what"], "since": old.get("since") or stamp, "via": "status"}
        noun, message = "question", "raised to-do %s as a question" % ident
    if "moved_from" in old:
        item["moved_from"] = old["moved_from"]
    item["converted_at"] = stamp
    item = write_status.validate({destination: [item]})[destination][0]
    if any(isinstance(x, dict) and x.get("id") == item["id"] for x in doc.get(destination) or []):
        raise write_status.StatusError("this file already holds a %s with id %s; nothing converted"
                                       % (noun, ident), 2)
    del doc[field][index]
    doc.setdefault(destination, []).append(item)
    return message


def _registry(folder):
    """The session records in the registry folder that name a session."""
    rows = []
    for path in sorted(glob.glob(os.path.join(folder, "*.json"))):
        try:
            rec = data.load_json(path)
        except Exception:
            continue
        if isinstance(rec, dict) and isinstance(rec.get("name"), str) and rec["name"].strip() \
                and isinstance(rec.get("sessionId"), str) and rec["sessionId"]:
            rows.append(rec)
    return rows


def _status_files(folder):
    """(path, document) for each readable status file."""
    out = []
    for path in sorted(glob.glob(os.path.join(folder, "*.json"))):
        try:
            doc = data.load_json(path)
        except Exception:
            continue
        if isinstance(doc, dict):
            out.append((path, doc))
    return out


def _alive(paths, sid, name):
    """Whether the session is running. A known session ID decides alone: matching by name too would
    count a stopped session as live whenever a running session shares its name."""
    return prune.live_now({"sessions": paths["sessions"]}, time.time(), sid, "" if sid else name)


class UnknownSession(write_status.StatusError):
    """No session record or status file matches the query."""


def _resolve(query, paths):
    """The session a name or session ID refers to: {name, sid, path, doc} (path and doc are None
    when it has never reported status). Registry records and status files are both consulted.
    Two sessions answering to one name are told apart by which is running; otherwise it is refused."""
    found, registered = {}, set()
    for rec in _registry(paths["sessions"]):
        registered.add(rec["sessionId"])
        entry = found.setdefault(rec["sessionId"], {"names": [], "path": None, "doc": None})
        entry["names"] += [data.clean(rec["name"]).strip(), write_status.status_name(rec)[0]]
    for path, doc in _status_files(paths["status"]):
        sid = doc.get("sessionId") if isinstance(doc.get("sessionId"), str) and doc["sessionId"] else None
        registered.update([sid] if sid else [])
        entry = found.setdefault(sid or path, {"names": [], "path": None, "doc": None})
        if isinstance(doc.get("session"), str):
            entry["names"].insert(0, data.clean(doc["session"]).strip())
        newer = entry["doc"] is None or (data.to_epoch(doc.get("updated")) or 0) >= \
            (data.to_epoch(entry["doc"].get("updated")) or 0)
        if newer:
            entry["path"], entry["doc"] = path, doc
    wanted = write_status.slug(query)
    hits = [(sid, e) for sid, e in found.items()
            if query == sid or (e["names"] and wanted in {write_status.slug(n) for n in e["names"] if n})]
    if len(hits) > 1:
        running = [(sid, e) for sid, e in hits
                   if _alive(paths, sid if sid in registered else "", e["names"][0] if e["names"] else "")]
        hits = running if len(running) == 1 else hits
    if not hits:
        raise UnknownSession("unknown session %s; give a session name or session ID"
                             % write_status.shown(query, 80), 2)
    if len(hits) > 1:
        raise write_status.StatusError(
            "ambiguous session %s; give the session ID (candidates: %s)" % (
                write_status.shown(query, 80),
                "; ".join("%s %s" % (write_status.shown(e["names"][0] if e["names"] else "(unnamed)"),
                                     write_status.shown(sid)) for sid, e in hits)), 2)
    sid, entry = hits[0]
    name = entry["names"][0] if entry["names"] else query
    return {"name": name, "sid": sid if sid in registered else None, "path": entry["path"], "doc": entry["doc"]}


def _content(item):
    """An item without the fields that differ between two copies of the same thing."""
    return {k: v for k, v in item.items() if k not in ("moved_from", "yours")}


class PartialTransfer(write_status.StatusError):
    """A later step of transfer_items failed after an earlier step had written: `counts` and `lines`
    describe what did move."""

    def __init__(self, cause, counts, lines):
        super().__init__(str(cause), cause.code if isinstance(cause, write_status.StatusError) else 1)
        self.counts, self.lines = counts, lines


def _other_doc(other, args, label, paths, stamp):
    """The other session's document to change and where it goes back: (doc, path, sessionId the file
    must still hold, None for a file to create), or None when it has no file and nothing can be pulled.
    A session with a record but no status file gets a new document from the record when items move to it."""
    if other["doc"] is None:
        if args.action == "pull":
            return None
        if not other["sid"]:
            raise write_status.StatusError("%s has neither a session record nor a status file" % label, 2)
        doc = write_status.build_document({}, other["name"], other["sid"])
        doc["updated"] = stamp
        return doc, os.path.join(paths["status"], write_status.slug(other["name"]) + ".json"), None
    doc = copy.deepcopy(other["doc"])
    if not isinstance(doc.get("session"), str) or not data.clean(doc["session"]).strip():
        raise write_status.StatusError("%s's status file has no session name, so it cannot be changed" % label, 2)
    if not isinstance(doc.get("sessionId"), str) or not doc["sessionId"]:
        raise write_status.StatusError("%s's status file has no sessionId, so it cannot be changed" % label, 2)
    return doc, other["path"], doc["sessionId"]


def _transfer(args, doc, name, sid, paths, stamp):
    """Plan `todo|question move|pull`. Mutates the caller's `doc` and the other session's document in
    place; returns (message, writes in order), each write (document, None) for the caller's own file
    or (document, (path, sessionId the file must still hold)) for the other session's. The receiver's
    file comes first, so a crash between the writes leaves the item on both boards, never on neither."""
    field, text_key, noun = ("upcoming", "what", "todo") if args.command == "todo" else ("questions", "q", "question")
    if args.all == bool(args.match):
        raise write_status.StatusError("give an item to %s, or --all for every %s" % (args.action, noun), 2)
    other = _resolve(args.other, paths)
    if other["sid"] == sid or write_status.slug(other["name"]) == write_status.slug(name):
        raise write_status.StatusError("%s is this session; name another session" % write_status.shown(other["name"]), 2)
    label = write_status.shown(other["name"], 80) or "(unnamed session)"
    if args.action == "pull" and _alive(paths, other["sid"] or "", other["name"]):
        raise write_status.StatusError(
            "%s is still running; ask that session to move it (fleetwatch status %s move ... --to %s)"
            % (label, args.command, write_status.shown(name, 80)), 2)
    found = _other_doc(other, args, label, paths, stamp)
    if found is None:
        if args.all and getattr(args, "allow_empty", False):
            return "", []
        raise write_status.StatusError(
            "%s has never reported status (it has no status file), so there is nothing to pull from it" % label, 2)
    theirs, their_path, their_sid = found
    for side in (doc, theirs):
        if not isinstance(side.get(field, []), list):
            raise write_status.StatusError("a status file's %s is not a list" % field, 2)
    write_status.ensure_ids(theirs)
    holder, receiver = (doc, theirs) if args.action == "move" else (theirs, doc)
    holder_name = name if args.action == "move" else write_status.shown(theirs["session"], 200)
    holder_sid = sid if args.action == "move" else theirs["sessionId"]
    receiver_label = label if args.action == "move" else write_status.shown(name, 80)
    held, kept = holder.setdefault(field, []), receiver.setdefault(field, [])
    visible = [i for i, item in enumerate(held)
               if isinstance(item, dict) and (field != "questions" or
                                              data.public_questions([item], holder_sid))]
    if args.all:
        picked = visible
        if not picked and getattr(args, "allow_empty", False):
            return "", []
        if not picked:
            raise write_status.StatusError("no %ss to %s" % (noun, args.action), 2)
    else:
        picked = [visible[_match([held[i] for i in visible], args.match, text_key)]]
    if field == "questions":
        managed = [i for i in picked if index_orphans.managed(held[i], holder)]
        if managed and getattr(args, "handover", False):
            picked = [i for i in picked if i not in managed]
            if not picked:
                return "", []
        elif managed:
            raise write_status.StatusError("index ownership advisories stay with their session; transfer the index instead", 2)
    stamped = {"session": holder_name, "sessionId": holder_sid, "at": stamp}
    verb, direction = ("moved", "to") if args.action == "move" else ("pulled", "from")
    lines, arriving = [], []
    for index in picked:
        item = held[index]
        ident = write_status.shown(item.get("id", ""))
        text = write_status.shown(item.get(text_key, ""), None)
        clash = next((x for x in kept if isinstance(x, dict) and x.get("id") == item.get("id")), None)
        came_from = clash.get("moved_from") if isinstance(clash, dict) else None
        if clash is None:
            arriving.append(dict(item, moved_from=stamped))
            lines.append("%s %s %s %s %s: %s" % (verb, noun, ident, direction, label, text))
        elif _content(clash) == _content(item) and isinstance(came_from, dict) \
                and came_from.get("sessionId") == holder_sid:
            # An earlier run wrote the receiver and stopped before the holder: finish its removal.
            lines.append("%s %s was already on %s; removed it from %s" % (
                noun, ident, receiver_label, write_status.shown(holder_name, 80)))
        elif _content(clash) == _content(item):
            # Same content without this holder's stamp: two independent items (identical legacy
            # questions get the same content-derived id), so removing the holder's would lose one.
            raise write_status.StatusError(
                "%s already holds its own %s with id %s (it was not moved from %s); nothing moved: %s" % (
                    receiver_label, noun, ident, write_status.shown(holder_name, 80), text), 2)
        else:
            raise write_status.StatusError(
                "%s already holds a different %s with id %s; nothing moved. Theirs: %s. Yours: %s" % (
                    receiver_label, noun, ident,
                    write_status.shown(clash.get(text_key, ""), None), text), 2)
    transferred_ids = {held[index]["id"] for index in picked}
    for index in sorted(picked, reverse=True):
        _record_clear(holder, held[index], noun, ("handover" if getattr(args, "handover", False) else f"{noun} {args.action}"), stamp)
        del held[index]
    kept.extend(arriving)
    previous_cleared = receiver.get("cleared")
    write_status.prune_cleared(receiver, stamp, transferred_ids)
    place = (their_path, their_sid)
    ordered = ([receiver] if arriving or receiver.get("cleared") != previous_cleared else []) + [holder]
    return "\n".join(lines), [(d, None if d is doc else place) for d in ordered]


def _write(paths, writes, doc, aside, stamp, parked, *, on_write=None):
    """Write the documents _transfer planned, in order; the caller's own file goes through
    write_document (after the stopped files current() found are set aside), the other session's
    back to the exact path it was read from. Returns the files set aside, or `parked` if none were."""
    for out_doc, place in writes:
        out_doc["updated"] = stamp
        write_status.prune_cleared(out_doc, stamp)
        if place is None:
            if parked is None:
                parked = write_status.set_aside(paths["status"], aside)
            write_status.write_document(paths["status"], out_doc)
            if on_write:
                on_write(out_doc)
        else:
            write_status.write_document_at(place[0], out_doc, place[1])
    return parked


def _my_doc(paths, name, unnamed, sid, stamp, caller=None):
    """The caller's own status document, ready to change: (doc, took over from, files to set aside).
    Call it holding the status lock."""
    taken, aside = [], []
    doc = write_status.current(paths["status"], name, sid, paths["sessions"], taken, aside, caller, stamp=stamp)
    if not isinstance(doc, dict):
        raise write_status.StatusError("status file is not an object", 2)
    doc = dict(doc)
    doc["session"], doc["sessionId"] = name, sid
    if unnamed:
        doc["unnamed"] = True
    else:
        doc.pop("unnamed", None)
    doc.setdefault("updated", stamp)
    return doc, taken, aside


def transfer_items(paths, name, unnamed, sid, other, action, now=None, dry_run=False, caller=None, *, on_takeover=None):
    """Move (action "move") or pull (action "pull") every to-do and question between the caller and
    the session `other` (a name or session ID): the same code as `status todo|question move|pull
    --all`, except that an empty list is not an error. Returns ({"todo": n, "question": n}, lines),
    one line per item. Call on_takeover once the caller's takeover is on disk, even if a later
    write fails. With dry_run nothing is written."""
    stamp = (now or datetime.now().astimezone()).isoformat(timespec="seconds")
    counts, lines, index_notes = {}, [], []

    def notes(parked):
        # parked is None until the caller's own file is written; only then did a takeover happen
        if parked is None:
            return []
        out = [write_status.aside_line(old_sid, path) for old_sid, path, _ in parked]
        out += [write_status.took_over_line(old_sid) for old_sid in taken]
        return out + index_notes + write_status.carry_watch_state(taken + [old_sid for old_sid, _p, _c in parked], sid)

    with write_status.locked(paths["status"]):
        doc, taken, aside = _my_doc(paths, name, unnamed, sid, stamp, caller)
        write_status.ensure_ids(doc)
        parked = None
        for command in ("todo", "question"):
            args = argparse.Namespace(command=command, action=action, all=True, match=None, other=other,
                                      allow_empty=True, handover=True)
            try:
                message, writes = _transfer(args, doc, name, sid, paths, stamp)
                if not dry_run:
                    if parked is None and any(place is None for _, place in writes):
                        index_notes.extend(index_orphans.sync(doc, doc, taken, aside, stamp))
                    parked = _write(paths, writes, doc, aside, stamp, parked,
                                    on_write=on_takeover if taken and parked is None else None)
            except (write_status.StatusError, OSError, ValueError) as exc:
                if dry_run or not any(counts.values()):
                    raise
                raise PartialTransfer(exc, counts, lines + notes(parked)) from exc
            counts[command] = len(message.splitlines())
            lines += message.splitlines()
        return counts, lines + notes(parked)


_NOTHING = "nothing to change"


def _question_text(raw):
    """The cleaned text of a question, which must say something."""
    text = write_status.validate({"questions": [raw]})["questions"][0]
    if not text:
        raise write_status.StatusError("question text must not be empty", 2)
    return text


def _edit_message(item, changes):
    return "changed %s: %s" % (write_status.shown(item.get("id", "")), "; ".join(changes))


def _edit_todo(entries, args, now=None):
    """Apply the given fields to one to-do in place; returns the message to print."""
    if args.snooze is not None and args.unsnooze:
        raise write_status.StatusError("use either --snooze or --unsnooze", 2)
    if (args.due is None and args.text is None and args.kind is None and args.snooze is None
            and not args.unsnooze and not args.undone):
        raise write_status.StatusError("give --due, --text, --kind, --snooze, --unsnooze or --undone", 2)
    index = _match(entries, args.match, "what")
    # The `yours` key was removed in 1.5; an item stored before that still carries it.
    old = {k: v for k, v in entries[index].items() if k != "yours"}
    if old.get("due") is None and args.due is None and (args.text is not None or args.kind is not None):
        raise write_status.StatusError(
            "to-do %s has no due date; give --due (YYYY-MM-DD or an ISO date-time, local if no offset)"
            % write_status.shown(old.get("id", "")), 2)
    candidate = dict(old)
    for key, value in (("due", args.due), ("what", args.text), ("kind", args.kind)):
        if value is not None:
            candidate[key] = value
    if args.unsnooze:
        candidate.pop("snoozed_until", None)
    if args.snooze is not None:
        candidate.pop("done_at", None)
        try:
            candidate["snoozed_until"] = holds.parse_date(
                args.snooze, now.timestamp() if now is not None else time.time()).isoformat()
        except ValueError as exc:
            raise write_status.StatusError(str(exc), 2) from None
    if args.undone:
        candidate.pop("done_at", None)
    new = write_status.validate({"upcoming": [candidate]})["upcoming"][0]
    show = write_status.shown
    was = data.upcoming_kind(old)
    changes = []
    if new.get("due") != old.get("due"):
        changes.append("due %s -> %s" % (show(old.get("due") or "(none)", None), show(new.get("due"), None)))
    if new["kind"] != was:
        changes.append("kind %s -> %s" % (show(was, None), show(new["kind"], None)))
    if new["what"] != old["what"]:
        changes.append("text %s -> %s" % (show(old["what"], None), show(new["what"], None)))
    if args.unsnooze and "snoozed_until" in old:
        changes.append("unsnoozed")
    if new.get("snoozed_until") != old.get("snoozed_until") and args.snooze is not None:
        changes.append("snoozed until %s" % new["snoozed_until"])
    if (args.undone or args.snooze is not None) and "done_at" in old:
        changes.append("undone")
    if not changes:
        return _NOTHING
    entries[index] = new
    return _edit_message(old, changes)


def _edit_question(entries, args):
    """Reword one question in place, keeping its ID and since."""
    index = _match(entries, args.match, "q")
    old = entries[index]
    text = _question_text(args.text)
    if text == old["q"]:
        return _NOTHING
    entries[index] = dict(old, q=text)
    return _edit_message(old, ["text %s -> %s" % (write_status.shown(old["q"], None),
                                                  write_status.shown(text, None))])


def _show_scope(doc, out):
    scope = doc.get("scope")
    keys = sorted(data.clean(key) for key, enabled in scope.items() if enabled is False) if isinstance(scope, dict) else []
    print("Scope off: %s" % ", ".join(keys) if keys else "Scope: all areas on", file=out)


def _hold_note(item):
    status_hold = data.status_item_hold(item, time.time())
    if status_hold and status_hold[0] == "done":
        return "marked done %s" % item["done_at"][:10]
    if status_hold and status_hold[0] == "snoozed":
        return "snoozed until %s" % item["snoozed_until"]
    return ""


def _record_clear(doc, item, kind, by, stamp):
    if not isinstance(doc.get("cleared"), list):
        doc["cleared"] = []
    field = "upcoming" if kind == "todo" else "questions"
    doc["cleared"].append({"id": item["id"], "content_id": write_status.content_id(field, item),
                           "kind": kind, "at": stamp, "by": by})


def _show(doc, out, as_json):
    if as_json:
        shown_doc = dict(doc)
        shown_doc.pop("cleared", None)
        shown_doc.pop(index_orphans.HISTORY, None)
        if "questions" in shown_doc:
            shown_doc["questions"] = data.public_questions(shown_doc["questions"], doc.get("sessionId"))
        notes = []
        if isinstance(shown_doc.get("upcoming"), list):
            shown_doc["upcoming"] = copy.deepcopy(shown_doc["upcoming"])
        for item in shown_doc.get("upcoming") or []:
            if isinstance(item, dict):
                if "snoozed_until" in item and not data.status_item_hold(
                        {"snoozed_until": item["snoozed_until"]}, time.time()):
                    del item["snoozed_until"]
                if note := _hold_note(item):
                    notes.append({"id": item.get("id"), "note": note})
        if notes:
            shown_doc["hold_notes"] = notes
        print(json.dumps(shown_doc, indent=1, ensure_ascii=False), file=out)
        return
    show = write_status.shown
    print("%s: %s" % (show(doc["session"], None), show(doc.get("working_on") or "(no working-on)", None)), file=out)
    if "scope" in doc:
        _show_scope(doc, out)
    for field, label in (("upcoming", "To-dos"), ("questions", "Questions")):
        print("%s:" % label, file=out)
        items = data.public_questions(doc.get(field), doc.get("sessionId")) if field == "questions" else doc.get(field)
        for item in items or []:
            if isinstance(item, dict):
                text = item.get("what" if field == "upcoming" else "q", "")
                due = " (due %s)" % item["due"] if field == "upcoming" and item.get("due") else ""
                ident = item.get("id", "")
                note = _hold_note(item) if field == "upcoming" else ""
                hold_note = "; " + note if note else ""
            else:
                text, due, ident, hold_note = str(item), "", "", ""
            print("  %s %s%s%s" % (show(ident), show(text, None), show(due, None), show(hold_note, None)), file=out)


def run(argv, out, err, paths=None, ppids=None, start_pid=None, now=None):
    try:
        args = parser().parse_args(argv)
        paths = dict(paths or data.default_paths())
        for key, value in (("sessions", args.sessions_dir), ("status", args.status_dir)):
            if value:
                paths[key] = value
        if ppids is None:
            ppids = data.Ancestry(paths.get("ps"))
        rec = write_status.find_record(paths["sessions"], ppids,
                                       os.getpid() if start_pid is None else start_pid)
        reason = None if args.force else write_status.helper_reason(rec)
        if reason:
            raise write_status.StatusError("%s (--force writes anyway)" % reason, 3)
        name, unnamed = write_status.status_name(rec)
        sid = rec["sessionId"]
        with write_status.locked(paths["status"]):
            stamp = (now or datetime.now().astimezone()).isoformat(timespec="seconds")
            doc, taken, aside = _my_doc(paths, name, unnamed, sid, stamp,
                                        write_status.Caller(rec, ppids, paths.get("projects")))
            if args.command == "show":
                shown = copy.deepcopy(doc)
                if not args.json:
                    if shown.get("upcoming") is None:
                        shown["upcoming"] = []
                    write_status.ensure_ids(shown)
                _show(shown, out, args.json)
                return 0
            if args.command == "scope" and args.area is None:
                _show_scope(doc, out)
                return 0
            write_status.ensure_ids(doc)
            if args.command == "question" and args.action in ("answer", "edit", "to-todo"):
                items = doc.get("questions", [])
                item = items[_match(items, args.match, "q")]
                if index_orphans.managed(item, doc):
                    raise write_status.StatusError("index ownership advisory cannot be changed; transfer the index instead", 2)
            if args.command == "clear" and args.questions and any(
                    index_orphans.managed(item, doc) for item in doc.get("questions", [])):
                raise write_status.StatusError("index ownership advisory cannot be cleared; transfer the index instead", 2)
            writes = [(doc, None)]
            if args.command in ("todo", "question") and args.action in ("move", "pull"):
                message, writes = _transfer(args, doc, name, sid, paths, stamp)
            elif args.command == "todo":
                entries = doc.setdefault("upcoming", [])
                if args.action == "add":
                    item = {"what": args.what, "due": args.due, "kind": args.kind}
                    item = write_status.validate({"upcoming": [item]})["upcoming"][0]
                    item["id"] = write_status.new_id(write_status.item_ids(doc))
                    entries.append(item)
                    message = "added todo %s: %s" % (item["id"], item["what"])
                elif args.action == "edit":
                    message = _edit_todo(entries, args, now)
                elif args.action == "to-question":
                    message = convert_item(doc, "todo", args.match, now=now)
                else:
                    index = _match(entries, args.match, "what")
                    item = entries.pop(index)
                    _record_clear(doc, item, "todo", f"todo {args.action}", stamp)
                    message = "%s todo %s: %s" % ("completed" if args.action == "done" else "removed",
                                                  write_status.shown(item.get("id", "")),
                                                  write_status.shown(item["what"], None))
            elif args.command == "question":
                entries = doc.setdefault("questions", [])
                if args.action == "add":
                    text = _question_text(args.text)
                    used = write_status.item_ids(doc)
                    item = {"q": text, "id": write_status.new_id(used), "via": "status", "since": stamp}
                    entries.append(item)
                    message = "added question %s: %s" % (item["id"], text)
                elif args.action == "edit":
                    message = _edit_question(entries, args)
                elif args.action == "to-todo":
                    message = convert_item(doc, "question", args.match, args.due, args.kind, now)
                else:
                    index = _match(entries, args.match, "q")
                    item = entries.pop(index)
                    _record_clear(doc, item, "question", "question answer", stamp)
                    message = "answered question %s: %s" % (write_status.shown(item.get("id", "")),
                                                             write_status.shown(item["q"], None))
            elif args.command == "working-on":
                doc["working_on"] = write_status.validate({"working_on": args.text})["working_on"]
                message = "working on: %s" % doc["working_on"]
            elif args.command == "scope":
                if args.setting is None:
                    raise write_status.StatusError("use fleetwatch status scope AREA off or on", 2)
                if args.setting == "on" and args.area.strip().casefold() == "everyone":
                    print("scope: everyone is always on", file=out)
                    return 0
                key = write_status.scope_key(args.area)
                scope = write_status.validate_scope(doc.get("scope", {}))
                if args.setting == "off":
                    scope[key] = False
                else:
                    scope.pop(key, None)
                if scope:
                    doc["scope"] = write_status.validate_scope(scope)
                else:
                    doc.pop("scope", None)
                message = "scope: %s %s" % (key, args.setting)
            else:
                field, kind = ("upcoming", "todo") if args.upcoming else ("questions", "question")
                entries = doc.get(field, [])
                for item in entries:
                    if isinstance(item, dict):
                        _record_clear(doc, item, kind, f"clear --{field}", stamp)
                doc[field] = []
                message = "cleared %d %s" % (len(entries), field)
            if message is _NOTHING:
                # No write, and no stopped session's file moved aside for a write that never happens.
                print(message, file=out)
                return 0
            index_notes = []
            if any(place is None for _, place in writes):
                index_notes = index_orphans.sync(doc, doc, taken, aside, stamp)
            else:
                taken = []
            waiting_warning = args.command == "working-on" and settings.untracked_wait(doc, err=err)
            parked = _write(paths, writes, doc, aside, stamp, None) or []
            unmoved = write_status.carry_watch_state(taken + [old_sid for old_sid, _p, _c in parked], sid)
        print(message, file=out)
        if waiting_warning:
            print("fleetwatch status: warning: waiting on you, no to-do; add one with "
                  'fleetwatch status todo add "..." --kind checkin --due <date>', file=err)
        for old_sid, path, items in parked:
            print(write_status.aside_line(old_sid, path), file=out)
            note = write_status.carried_note(old_sid, items)
            if note:
                print(note, file=out)
        if taken:
            print(write_status.took_over_line(taken[0]), file=out)
            write_status.warn_stored_watches(doc, "status", err)
        for line in index_notes + unmoved:
            print("fleetwatch status: warning: " + line, file=err)
        return 0
    except (write_status.StatusError, OSError, ValueError) as exc:
        print("fleetwatch status: %s" % data.clean(str(exc))[:500], file=err)
        return exc.code if isinstance(exc, write_status.StatusError) else 1


def main(argv):
    return run(argv, sys.stdout, sys.stderr)
