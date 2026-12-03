"""Change one part of the calling session's status file."""
import argparse
import copy
import json
import os
import sys
from datetime import datetime

from . import data, write_status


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
    for action in ("done", "remove"):
        cmd = todo_sub.add_parser(action)
        cmd.add_argument("match", help="an item ID or unique part of its text")
    question = subs.add_parser("question")
    question_sub = question.add_subparsers(dest="action", required=True)
    question_sub.add_parser("add").add_argument("text")
    question_sub.add_parser("answer").add_argument("match", help="an item ID or unique part of its text")
    subs.add_parser("working-on").add_argument("text")
    show = subs.add_parser("show")
    show.add_argument("--json", action="store_true")
    scope = subs.add_parser("scope", help="show or change which fleet lesson areas are off")
    scope.add_argument("area", nargs="?")
    scope.add_argument("setting", nargs="?", choices=("off", "on"))
    clear = subs.add_parser("clear")
    group = clear.add_mutually_exclusive_group(required=True)
    group.add_argument("--upcoming", action="store_true")
    group.add_argument("--questions", action="store_true")
    return p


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


def _show_scope(doc, out):
    scope = doc.get("scope")
    keys = sorted(data.clean(key) for key, enabled in scope.items() if enabled is False) if isinstance(scope, dict) else []
    print("Scope off: %s" % ", ".join(keys) if keys else "Scope: all areas on", file=out)


def _show(doc, out, as_json):
    if as_json:
        print(json.dumps(doc, indent=1, ensure_ascii=False), file=out)
        return
    show = write_status.shown
    print("%s: %s" % (show(doc["session"], None), show(doc.get("working_on") or "(no working-on)", None)), file=out)
    if "scope" in doc:
        _show_scope(doc, out)
    for field, label in (("upcoming", "To-dos"), ("questions", "Questions")):
        print("%s:" % label, file=out)
        for item in doc.get(field, []):
            if isinstance(item, dict):
                text = item.get("what" if field == "upcoming" else "q", "")
                due = " (due %s)" % item["due"] if field == "upcoming" and item.get("due") else ""
                ident = item.get("id", "")
            else:
                text, due, ident = str(item), "", ""
            print("  %s %s%s" % (show(ident), show(text, None), show(due, None)), file=out)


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
            taken, aside = [], []
            doc = write_status.current(paths["status"], name, sid, paths["sessions"], taken, aside)
            if not isinstance(doc, dict):
                raise write_status.StatusError("status file is not an object", 2)
            doc = dict(doc)
            doc["session"], doc["sessionId"] = name, sid
            if unnamed:
                doc["unnamed"] = True
            else:
                doc.pop("unnamed", None)
            doc.setdefault("updated", (now or datetime.now().astimezone()).isoformat(timespec="seconds"))
            if args.command == "show":
                _show(doc if args.json else write_status.ensure_ids(copy.deepcopy(doc)), out, args.json)
                return 0
            if args.command == "scope" and args.area is None:
                _show_scope(doc, out)
                return 0
            write_status.ensure_ids(doc)
            if args.command == "todo":
                entries = doc.setdefault("upcoming", [])
                if args.action == "add":
                    item = {"what": args.what, "due": args.due, "kind": args.kind}
                    item = write_status.validate({"upcoming": [item]})["upcoming"][0]
                    used = {x.get("id") for x in entries if isinstance(x, dict)}
                    item["id"] = write_status.new_id(used)
                    entries.append(item)
                    message = "added todo %s: %s" % (item["id"], item["what"])
                else:
                    index = _match(entries, args.match, "what")
                    item = entries.pop(index)
                    message = "%s todo %s: %s" % ("completed" if args.action == "done" else "removed",
                                                  write_status.shown(item.get("id", "")),
                                                  write_status.shown(item["what"], None))
            elif args.command == "question":
                entries = doc.setdefault("questions", [])
                if args.action == "add":
                    text = write_status.validate({"questions": [args.text]})["questions"][0]
                    used = {x.get("id") for x in entries if isinstance(x, dict)}
                    item = {"q": text, "id": write_status.new_id(used)}
                    entries.append(item)
                    message = "added question %s: %s" % (item["id"], text)
                else:
                    index = _match(entries, args.match, "q")
                    item = entries.pop(index)
                    message = "answered question %s: %s" % (write_status.shown(item.get("id", "")),
                                                             write_status.shown(item["q"], None))
            elif args.command == "working-on":
                doc["working_on"] = write_status.validate({"working_on": args.text})["working_on"]
                message = "working on: %s" % doc["working_on"]
            elif args.command == "scope":
                if args.setting is None:
                    raise write_status.StatusError("use fleetwatch status scope AREA off or on", 2)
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
                field = "upcoming" if args.upcoming else "questions"
                count = len(doc.get(field, []))
                doc[field] = []
                message = "cleared %d %s" % (count, field)
            doc["updated"] = (now or datetime.now().astimezone()).isoformat(timespec="seconds")
            parked = write_status.set_aside(paths["status"], aside)
            write_status.write_document(paths["status"], doc)
        print(message, file=out)
        for old_sid, path, items in parked:
            print("moved the stopped session %s's status file aside to %s"
                  % (write_status.shown(old_sid), write_status.shown(path, 500)), file=out)
            note = write_status.carried_note(old_sid, items)
            if note:
                print(note, file=out)
        if taken:
            print("took over status file from session %s (no longer running)" % write_status.shown(taken[0]),
                  file=out)
        return 0
    except (write_status.StatusError, OSError, ValueError) as exc:
        print("fleetwatch status: %s" % data.clean(str(exc))[:500], file=err)
        return exc.code if isinstance(exc, write_status.StatusError) else 1


def main(argv):
    return run(argv, sys.stdout, sys.stderr)
