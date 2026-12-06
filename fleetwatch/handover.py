"""`fleetwatch handover`: fold one session's open work into another session.

`--to SESSION` (run from the session handing over) moves every to-do and question, then
transfers the indexes the caller owns. `--from SESSION` (run from the receiving session, after
SESSION has ended) pulls the same things and claims the indexes through the orphan rule. Items
move first; an index refused by the transfer rules is reported and never undoes them."""
import argparse
import os
import sys

from . import data, status, write_status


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
                      help="take over the work of SESSION, which has ended, from this session")
    p.add_argument("--index", action="append", default=[], metavar="NAME",
                   help="transfer only this index (repeatable); default: every index the holder owns")
    p.add_argument("--no-index", action="store_true", help="move the to-dos and questions only")
    p.add_argument("--dry-run", action="store_true", help="show what would move and change nothing")
    p.add_argument("--sessions-dir", help=argparse.SUPPRESS)
    p.add_argument("--status-dir", help=argparse.SUPPRESS)
    return p


def _plural(count, noun):
    return "%d %s%s" % (count, noun, "" if count == 1 else "s")


def _summary(done, refused, handing, other_label, dry_run):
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
    return text


def _move_indexes(args, caller, other, handing, out, err):
    """The index half. Returns (indexes moved, indexes refused); prints one line each."""
    try:
        from . import index_cli
    except ImportError as exc:
        if args.index:
            raise write_status.StatusError(
                "indexes need the optional dependencies (%s); install fleetwatch[search,memory]" % exc, 2)
        print("indexes skipped: they need the optional dependencies (%s)" % exc, file=err)
        return 0, 0
    holder_sid = caller["sid"] if handing else other["sid"]
    target = (other["sid"] if handing else caller["sid"]) or ""
    names = list(dict.fromkeys(args.index))
    try:
        if not names and holder_sid:
            names = index_cli.owned_indexes(holder_sid)
    except Exception as exc:
        print("indexes skipped: the registry could not be read (%s)" % data.clean(str(exc))[:200], file=err)
        return 0, 0
    moved = refused = 0
    for name in names:
        try:
            line = index_cli.transfer_index(name, target, [holder_sid] if holder_sid else [], args.dry_run)
        except (index_cli.Refused, index_cli.IndexesError) as exc:
            print("index %s: %s" % (name, data.clean(str(exc))), file=err)
            refused += 1
            continue
        except Exception as exc:
            print("index %s: refused: cannot verify or write the transfer (%s)"
                  % (name, data.clean(str(exc))[:200]), file=err)
            refused += 1
            continue
        print(line, file=out)
        moved += 1
    return moved, refused


def run(argv, out, err, paths=None, ppids=None, start_pid=None, now=None):
    try:
        try:
            args = parser().parse_args(argv)
        except SystemExit as exc:
            return exc.code if isinstance(exc.code, int) else 2
        if args.no_index and args.index:
            raise write_status.StatusError("--index and --no-index cannot be combined", 2)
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
        other = status._resolve(query, paths)
        if other["sid"] == sid or write_status.slug(other["name"]) == write_status.slug(name):
            raise write_status.StatusError("%s is this session; name another session"
                                           % write_status.shown(other["name"]), 2)
        counts, lines = status.transfer_items(paths, name, unnamed, sid, query,
                                              "move" if handing else "pull", now, args.dry_run)
        for line in lines:
            verb, _, rest = line.partition(" ")
            print("would %s %s" % ({"moved": "move", "pulled": "pull"}[verb], rest)
                  if args.dry_run and verb in ("moved", "pulled") else line, file=out)
        done = {"todo": counts["todo"], "question": counts["question"], "index": 0}
        refused = 0
        if not args.no_index:
            done["index"], refused = _move_indexes(args, {"name": name, "sid": sid}, other, handing, out, err)
        print(_summary(done, refused, handing, write_status.shown(other["name"], 80), args.dry_run), file=out)
        return 3 if refused else 0
    except (write_status.StatusError, OSError, ValueError) as exc:
        print("fleetwatch handover: %s" % data.clean(str(exc))[:500], file=err)
        return exc.code if isinstance(exc, write_status.StatusError) else 1


def main(argv):
    return run(argv, sys.stdout, sys.stderr)
