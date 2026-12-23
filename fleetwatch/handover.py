"""`fleetwatch handover`: fold one session's open work into another session.

`--to SESSION` (run from the session handing over) moves every to-do and question, then
transfers the indexes the caller owns. `--from SESSION` (run from the receiving session, after
SESSION has ended) pulls the same things and claims the indexes through the orphan rule. Items
move first; an index refused by the transfer rules is reported and never undoes them."""
import argparse
import os
import sys

from . import data, index_orphans, status, write_status


def parser():
    p = argparse.ArgumentParser(
        prog="fleetwatch handover",
        description="Fold this session's open work into another session: every to-do and question, "
                    "then the indexes it owns. Items move first; an index that the transfer rules "
                    "refuse is reported and does not undo the items already moved.")
    side = p.add_mutually_exclusive_group(required=True)
    side.add_argument("--to", dest="to", metavar="SESSION",
                      help="hand this session's work to SESSION (a session name or session ID)")
    side.add_argument("--from", dest="source", metavar="SESSION",
                      help="take over an ended session's work. If its records are gone, only a session "
                           "whose status file records the takeover can use the full old ID for indexes only")
    p.add_argument("--index", action="append", default=[], metavar="NAME",
                   help="transfer only this index, which the holder must own (repeatable); default: every index the holder owns")
    p.add_argument("--no-index", action="store_true", help="move the to-dos and questions only")
    p.add_argument("--dry-run", action="store_true", help="show what would move and change nothing")
    p.add_argument("--sessions-dir", help=argparse.SUPPRESS)
    p.add_argument("--status-dir", help=argparse.SUPPRESS)
    return p


def _plural(count, noun):
    return "%d %s%s" % (count, noun, "" if count == 1 else "s")


def _summary(done, refused, handing, other_label, dry_run, notes=()):
    parts = [_plural(done["todo"], "to-do"), _plural(done["question"], "question"),
             _plural(done["index"], "index").replace("indexs", "indexes")]
    parts = [p for p, n in zip(parts, (done["todo"], done["question"], done["index"])) if n]
    if not parts:
        text = "nothing to hand over"
    else:
        listed = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
        text = "%s %s %s %s" % (("would hand" if handing else "would pull") if dry_run
                                else ("handed" if handing else "pulled"),
                                listed, "to" if handing else "from", other_label)
    if refused:
        text += "; %s refused" % _plural(refused, "index").replace("indexs", "indexes")
    return "".join([text] + ["; " + note for note in notes])


def _move_indexes(args, caller, other, handing, sessions_dir, out, err):
    """The index half. Returns (indexes moved, indexes refused, why the whole step was refused or
    None); prints one line each. Only indexes the holder owns move: with --to the caller, with
    --from the ended session. `sessions_dir` is the session records folder the caller named, or None."""
    try:
        from . import index_cli, indexes, presence
    except ImportError as exc:
        reason = "indexes need the optional dependencies (%s)" % exc
        if args.index:
            raise write_status.StatusError(reason + "; install fleetwatch[search,memory]", 2)
        print("indexes refused: %s; install fleetwatch[search,memory], or pass --no-index" % reason, file=err)
        return 0, 0, "the index step was refused: " + reason
    boundary_caller = indexes.classify_caller()
    if "unknown" in other and not (boundary_caller.kind == "session" and boundary_caller.session
                                   and boundary_caller.session[1] == caller["sid"]):
        raise other["unknown"]
    holder_sid = caller["sid"] if handing else other["sid"]
    holder_label = "this session" if handing else write_status.shown(other["name"], 80)
    target = (other["sid"] if handing else caller["sid"]) or ""
    try:
        owned = index_cli.owned_indexes(holder_sid) if holder_sid else []
    except Exception as exc:
        reason = "the registry could not be read (%s)" % data.clean(str(exc))[:200]
        # Print the cause once (here); the summary note only says the step was refused.
        print("indexes refused: %s" % reason, file=err)
        return 0, 0, "the index step was refused"
    if not owned and other.get("unknown"):
        raise other["unknown"]
    names = list(dict.fromkeys(args.index)) or owned
    extra = {"sessions_dir": sessions_dir} if sessions_dir else {}
    blocked = {}
    protected = {}
    enforced = []
    for name in names:
        if name not in owned:
            continue
        reg = indexes.load_registry()
        group = (reg["indexes"].get(name) or {}).get("group")
        if not handing and indexes.is_protected(group, indexes.refresh().SETTINGS.protected_groups):
            protected[name] = group
        if indexes.is_enforced(name, group):
            why = indexes.enforced_refusal(reg, boundary_caller, name, "handover")
            if why == indexes.NEEDS_PRESENCE:
                enforced.append(name)
            elif why:
                blocked[name] = why
    if enforced and not args.dry_run:
        try:
            presence.require("handover", ", ".join(enforced), boundary_caller)
        except presence.PresenceRefused as exc:
            blocked.update({name: str(exc) for name in enforced})

    def refusal(name, why):
        print("index %s: %s" % (name, data.clean(str(why))), file=err)
        if name in protected:
            print(index_orphans._instruction(name, protected[name], holder_sid, target), file=err)

    moved = refused = 0
    for name in names:
        if name not in owned:
            print("index %s: refused: %s does not own it" % (write_status.shown(name, 80), holder_label), file=err)
            refused += 1
            continue
        if name in blocked:
            refusal(name, blocked[name])
            refused += 1
            continue
        try:
            kwargs = dict(extra)
            if name in enforced and not args.dry_run:
                kwargs["presence_checked"] = True
            line = index_cli.transfer_index(name, target, [holder_sid], args.dry_run, **kwargs)
        except (index_cli.Refused, index_cli.IndexesError) as exc:
            refusal(name, exc)
            refused += 1
            continue
        except Exception as exc:
            print("index %s: refused: cannot verify or write the transfer (%s)"
                  % (name, data.clean(str(exc))[:200]), file=err)
            refused += 1
            continue
        print(line, file=out)
        moved += 1
    return moved, refused, None


def _print_items(lines, dry_run, out):
    for line in lines:
        verb, _, rest = line.partition(" ")
        print("would %s %s" % ({"moved": "move", "pulled": "pull"}[verb], rest)
              if dry_run and verb in ("moved", "pulled") else line, file=out)


def run(argv, out, err, paths=None, ppids=None, start_pid=None, now=None):
    try:
        try:
            args = parser().parse_args(argv)
        except SystemExit as exc:
            return exc.code if isinstance(exc.code, int) else 2
        if args.no_index and args.index:
            raise write_status.StatusError("--index and --no-index cannot be combined", 2)
        sessions_given = bool(args.sessions_dir) or paths is not None
        paths = dict(paths or data.default_paths())
        for key, value in (("sessions", args.sessions_dir), ("status", args.status_dir)):
            if value:
                paths[key] = value
        if ppids is None:
            ppids = data.Ancestry(paths.get("ps"))
        rec = write_status.find_record(paths["sessions"], ppids,
                                       os.getpid() if start_pid is None else start_pid)
        reason = write_status.helper_reason(rec)
        if reason:
            raise write_status.StatusError(reason, 3)
        name, unnamed = write_status.status_name(rec)
        sid = rec["sessionId"]
        handing = args.to is not None
        query = args.to if handing else args.source
        try:
            other = status._resolve(query, paths)
        except status.UnknownSession as exc:
            if (handing or args.no_index or not query
                    or not index_orphans.recorded_successor(paths["status"], sid, query)):
                raise
            # Only an exact owner ID found by owned_indexes can stand in for a missing session.
            other = {"name": query, "sid": query, "unknown": exc}
        if other["sid"] == sid or ("unknown" not in other
                                   and write_status.slug(other["name"]) == write_status.slug(name)):
            raise write_status.StatusError("%s is this session; name another session"
                                           % write_status.shown(other["name"]), 2)
        other_label = write_status.shown(other["name"], 80)
        try:
            if "unknown" in other:
                counts, lines = {"todo": 0, "question": 0}, []
            else:
                counts, lines = status.transfer_items(paths, name, unnamed, sid, query,
                                                      "move" if handing else "pull", now, args.dry_run,
                                                      write_status.Caller(rec, ppids, paths.get("projects")),
                                                      on_takeover=lambda doc: write_status.warn_stored_watches(
                                                          doc, "handover", err))
        except status.PartialTransfer as exc:
            # The to-dos are written; say so before the error, and never claim the rest moved.
            _print_items(exc.lines, False, out)
            # The error text may say "nothing moved"; the to-dos did move, so word it to match.
            why = data.clean(str(exc)).replace("nothing moved", "the questions did not move")
            print("fleetwatch handover: %s" % why[:500], file=err)
            done = {"todo": exc.counts.get("todo", 0), "question": exc.counts.get("question", 0), "index": 0}
            print(_summary(done, 0, handing, other_label, False,
                           ["the questions did not move" + ("" if args.no_index else " and no index was tried")]),
                  file=out)
            return exc.code
        _print_items(lines, args.dry_run, out)
        done = {"todo": counts["todo"], "question": counts["question"], "index": 0}
        refused, problem = 0, None
        if not args.no_index:
            done["index"], refused, problem = _move_indexes(
                args, {"name": name, "sid": sid}, other, handing, paths["sessions"] if sessions_given else None,
                out, err)
        print(_summary(done, refused, handing, other_label, args.dry_run, [problem] if problem else []), file=out)
        return 3 if refused or problem else 0
    except (write_status.StatusError, OSError, ValueError) as exc:
        print("fleetwatch handover: %s" % data.clean(str(exc))[:500], file=err)
        return exc.code if isinstance(exc, write_status.StatusError) else 1


def main(argv):
    return run(argv, sys.stdout, sys.stderr)
