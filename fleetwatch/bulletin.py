"""`fleetwatch bulletin`: the fleet lessons bulletin, a Markdown file of dated sections grouped by area.

    # Title and intro (never touched)

    ## 2026-11-30            newest date first

    **Everyone**             an area: a bold line on its own
    - One lesson per line. (Session that found it)

`add` creates the bulletin when missing and appends one line under today's date and the named area,
creating either when missing and changing no other byte. `pending` lists the lines no pointer has covered
yet and remembers what it listed; `sent` records that a pointer for that listing went out. `new` lists
unseen lessons for the calling session, respecting its status file's `scope`, and records all current
lines as seen unless `--peek` is passed. Lines are told apart by their text, so a line added by hand is
pending too, and a line added after `pending` stays pending after `sent`.
"""
import argparse
import fcntl
import hashlib
import json
import os
import re
import sys
from contextlib import contextmanager
from datetime import datetime

from . import data, settings
from .config import atomic_write

DATE_HEADER = re.compile(r"^## (\d{4}-\d{2}-\d{2})\s*$")
ANY_HEADER = re.compile(r"^#{1,2} ")
AREA_HEADER = re.compile(r"^\*\*([^*]+)\*\*\s*$")
EVERYONE = "everyone"
TITLE = "# Lessons bulletin\n"
QUIET, PENDING, FAILED = 0, 10, 2
# Every C0 and C1 control, DEL and the Unicode line and paragraph separators. str.splitlines() breaks on
# several of these, so a lesson holding one would be written as one line and read back as two.
UNSAFE = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")


class BulletinError(Exception):
    pass


def default_file():
    """Bulletin path when --file is omitted: FLEETWATCH_BULLETIN, else [bulletin] file in
    settings.toml (relative to the config folder, ~ expands), else <data dir>/bulletin.md."""
    env = os.environ.get("FLEETWATCH_BULLETIN")
    if env:
        return _resolve(env)
    raw = settings.load()
    table = raw.get("bulletin")
    configured = table.get("file") if isinstance(table, dict) else None
    if isinstance(configured, str) and configured.strip():
        path = os.path.expanduser(configured.strip())
        if not os.path.isabs(path):
            path = os.path.join(settings.config_dir(), path)
        return _resolve(path)
    paths = raw.get("paths")
    ddir = paths.get("data_dir") if isinstance(paths, dict) else None
    base = os.path.expanduser(ddir.strip()) if isinstance(ddir, str) and ddir.strip() else settings.data_dir()
    return _resolve(os.path.join(base, "bulletin.md"))


def _resolve(path):
    """An absolute path: a bare name has no folder for atomic_write's temp file.
    An existing path or symlink resolves with realpath so atomic_write replaces the target."""
    full = os.path.abspath(os.path.expanduser(path))
    return os.path.realpath(full) if os.path.lexists(full) else full


def _lines(text):
    """The file's lines split on newline alone, the only separator `add` writes. splitlines() would also
    split on separators a hand edit can leave inside a line, letting one line pose as a header or a bullet."""
    lines = text.split("\n")
    return lines[:-1] if text.endswith("\n") else lines


def _show(text):
    """Text from the file made safe to print: no terminal controls, no line separators."""
    return UNSAFE.sub(" ", data.clean(text))


def _key(text):
    return " ".join(text.split()).casefold()


def _line_id(line):
    return hashlib.sha256(" ".join(line.split()).encode("utf-8")).hexdigest()[:20]


def entries(text):
    """Every lesson line under a dated section, in file order: dicts of date, area and line."""
    out, day, area = [], None, ""
    for line in _lines(text):
        m = DATE_HEADER.match(line)
        if m:
            day, area = m.group(1), ""
            continue
        if ANY_HEADER.match(line):
            day = None
            continue
        a = AREA_HEADER.match(line)
        if a and day:
            area = a.group(1).strip()
            continue
        if day and line.startswith("- "):
            out.append({"date": day, "area": area, "line": line.rstrip()})
    return out


def _bullet(lesson, by):
    if not isinstance(lesson, str) or UNSAFE.search(lesson) or not lesson.strip():
        raise BulletinError("a lesson is one non-empty line, with no tabs, control characters or line separators")
    text = lesson.strip()
    if text.startswith("- "):
        text = text[2:].strip()
    if by and not text.endswith("(%s)" % by):
        text = "%s (%s)" % (text, by)
    return "- " + text


def _check_area(area):
    if not isinstance(area, str) or not area.strip() or "*" in area or UNSAFE.search(area):
        raise BulletinError("an area is one line of plain words, such as Everyone, Chat or Reviews")
    return " ".join(area.split())


def _spelling(lines, area):
    """The area as the file already spells it (the newest use wins), else as given."""
    want = _key(area)
    for line in lines:
        m = AREA_HEADER.match(line)
        if m and _key(m.group(1)) == want:
            return m.group(1).strip()
    return area


def _last_text(lines, start, end):
    """Index of the last non-blank line in lines[start:end], or start - 1 when there is none."""
    for i in range(end - 1, start - 1, -1):
        if lines[i].strip():
            return i
    return start - 1


def add_line(text, area, bullet, today):
    """(new text, date, area as written) with bullet under today's section and area; None as the text when
    that exact line is already there."""
    lines = _lines(text)
    area = _spelling(lines, area)
    day = today.isoformat()
    dated = [i for i, x in enumerate(lines) if DATE_HEADER.match(x)]
    head = next((i for i in dated if DATE_HEADER.match(lines[i]).group(1) == day), None)
    if head is None:
        block = ["## " + day, "", "**%s**" % area, bullet, ""]
        if dated:
            lines[dated[0]:dated[0]] = block
        else:
            if lines and lines[-1].strip():
                lines.append("")
            lines.extend(block[:-1])
        return _join(lines, text), day, area
    end = next((i for i in range(head + 1, len(lines)) if ANY_HEADER.match(lines[i])), len(lines))
    areas = [i for i in range(head + 1, end) if AREA_HEADER.match(lines[i])]
    mine = next((i for i in areas if _key(AREA_HEADER.match(lines[i]).group(1)) == _key(area)), None)
    if mine is not None:
        stop = next((i for i in areas if i > mine), end)
        if any(lines[i].rstrip() == bullet for i in range(mine + 1, stop)):
            return None, day, area
        at = _last_text(lines, mine + 1, stop) + 1
        lines[at:at] = [bullet]
    elif _key(area) == EVERYONE:
        lines[head + 1:head + 1] = ["", "**%s**" % area, bullet]
    else:
        at = _last_text(lines, head + 1, end) + 1
        lines[at:at] = ["", "**%s**" % area, bullet]
        if at + 3 < len(lines) and lines[at + 3].strip():
            lines.insert(at + 3, "")
    return _join(lines, text), day, area


def _join(lines, original):
    return "\n".join(lines) + ("\n" if original.endswith("\n") or not original else "")


# ------------------------------------------------------------------ state: one file per bulletin

def _state_base(state_dir, path):
    tag = hashlib.sha256(os.path.realpath(path).encode("utf-8")).hexdigest()[:16]
    return os.path.join(state_dir, "bulletin-" + tag)


def _state_paths(state_dir, path):
    base = _state_base(state_dir, path)
    return base + ".json", base + ".lock"


def _reader_path(state_dir, path, reader_name):
    from . import write_status
    return os.path.join(_state_base(state_dir, path) + ".read", write_status.slug(reader_name) + ".json")


@contextmanager
def _locked(lock_path):
    """Serialize writers of one bulletin, so two sessions adding at once never drop a line."""
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    with open(lock_path, "a") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _load_state(path, label="pointer record"):
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise BulletinError("cannot read the %s %s (%s); fix or remove it"
                            % (label, path, data.clean(exc)[:80])) from None
    return d if isinstance(d, dict) else {}


def _read_or_none(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except FileNotFoundError:
        return None


def _report_missing(path, out, err=None, as_json=False):
    msg = "no bulletin yet at %s" % _show(path)
    if as_json:
        print("[]", file=out)
        if err is not None:
            print(msg, file=err)
    else:
        print(msg, file=out)
    return QUIET


# ------------------------------------------------------------------ commands

def _print_grouped(items, out):
    day = area = None
    for e in items:
        if e["date"] != day:
            if day is not None:
                print("", file=out)
            print("## " + _show(e["date"]), file=out)
            day, area = e["date"], None
        if e["area"] != area and e["area"]:
            print("**%s**" % _show(e["area"]), file=out)
        area = e["area"]
        print(_show(e["line"]), file=out)


def cmd_add(args, path, state_dir, today, session_name, out):
    area = _check_area(args.area)
    by = args.by if args.by is not None else session_name()
    if not by or not by.strip():
        raise BulletinError("no session found to credit; pass --by \"<session name>\"")
    if UNSAFE.search(by):    # before strip(), which would quietly drop a trailing separator
        raise BulletinError("--by is one line, with no tabs, control characters or line separators")
    bullet = _bullet(args.lesson, by.strip())
    _, lock = _state_paths(state_dir, path)
    with _locked(lock):
        text = _read_or_none(path)
        if text is None:
            text = TITLE
        new, day, area = add_line(text, area, bullet, today)
        if new is None:
            print("already in the bulletin under %s, %s: %s" % (day, _show(area), _show(bullet)), file=out)
            return 0
        atomic_write(path, new)
    print("added under %s, %s: %s" % (day, _show(area), _show(bullet)), file=out)
    print("then run `fleetwatch bulletin pending` (or tell whoever sends the pointer)", file=out)
    return 0


def cmd_pending(args, path, state_dir, now, out, err):
    if not os.path.exists(path):
        return _report_missing(path, out, err, as_json=args.json)
    state_path, lock = _state_paths(state_dir, path)
    with _locked(lock):
        text = _read_or_none(path)
        if text is None:
            return _report_missing(path, out, err, as_json=args.json)
        items = entries(text)
        state = _load_state(state_path)
        if "sent" in state:
            sent = set(state["sent"])
            new = [e for e in items if _line_id(e["line"]) not in sent]
        else:
            newest = items[0]["date"] if items else None
            new = [e for e in items if e["date"] == newest]
            print("fleetwatch bulletin: no pointer recorded yet for %s; showing the newest dated section"
                  % _show(path), file=err)
        state["file"] = os.path.realpath(path)
        state["pending"] = {"listed_at": now.isoformat(timespec="seconds"),
                            "ids": sorted({_line_id(e["line"]) for e in items}), "count": len(new)}
        atomic_write(state_path, json.dumps(state, indent=1) + "\n")
    if args.json:
        shown = [{k: _show(v) for k, v in e.items()} for e in new]
        print(json.dumps(shown, ensure_ascii=True, indent=1), file=out)
    elif new:
        _print_grouped(new, out)
        print("\n%s since the last pointer; after sending it, run `fleetwatch bulletin sent`"
              % data.plural(len(new), "lesson", "lessons"), file=out)
    else:
        print("no new lessons since the last pointer (%s)" % state.get("sent_at", "never"), file=out)
    return PENDING if new else QUIET


def cmd_sent(path, state_dir, now, out):
    if not os.path.exists(path):
        return _report_missing(path, out)
    state_path, lock = _state_paths(state_dir, path)
    with _locked(lock):
        state = _load_state(state_path)
        pending = state.get("pending")
        if not isinstance(pending, dict) or not isinstance(pending.get("ids"), list):
            raise BulletinError("nothing listed to record: run `fleetwatch bulletin pending`, send the pointer, "
                                "then `fleetwatch bulletin sent`")
        state["sent"] = pending["ids"]
        state["sent_at"] = now.isoformat(timespec="seconds")
        del state["pending"]
        atomic_write(state_path, json.dumps(state, indent=1) + "\n")
    print("recorded a pointer for %s (listed %s)"
          % (data.plural(pending.get("count", 0), "lesson", "lessons"), pending.get("listed_at")), file=out)
    return 0


def _caller_reader(paths=None, ppids=None, start_pid=None):
    """(reader_name, turned_off_area_keys) for the calling session; BulletinError outside a session."""
    from . import write_status
    paths = paths or data.default_paths()
    if ppids is None:
        ppids = data.Ancestry(paths.get("ps"))
    try:
        rec = write_status.find_record(paths["sessions"], ppids,
                                       os.getpid() if start_pid is None else start_pid)
    except write_status.StatusError as exc:
        raise BulletinError(str(exc)) from None
    reg_name = data.clean(rec["name"]).strip()
    doc = data.session_status_file(paths["status"], rec["sessionId"])
    status_name = doc.get("session") if isinstance(doc, dict) else None
    cleaned = data.clean(status_name).strip() if isinstance(status_name, str) else ""
    name = cleaned or reg_name
    if doc is None:
        # No file holds this session ID yet (a /clear keeps the name but starts a new ID): the
        # scope is the one the session's first status write would start from, a stopped
        # session's file under the name. Another live session's file there gives no scope.
        try:
            doc = write_status.current(paths["status"], reg_name, rec["sessionId"], paths["sessions"],
                                        caller=write_status.Caller(rec, ppids, paths.get("projects")))
        except write_status.StatusError:
            doc = None
    raw_scope = doc.get("scope") if isinstance(doc, dict) else None
    off = {_key(k) for k, v in raw_scope.items() if isinstance(k, str) and v is False} if isinstance(raw_scope, dict) else set()
    return name, off


def _area_off(area, off):
    key = _key(area)
    return bool(key) and key != EVERYONE and key in off


def cmd_new(args, path, state_dir, now, out, err, paths=None, ppids=None, start_pid=None):
    reader_name, off = _caller_reader(paths=paths, ppids=ppids, start_pid=start_pid)
    if not os.path.exists(path):
        return _report_missing(path, out, err, as_json=args.json)
    _, lock = _state_paths(state_dir, path)
    reader_path = _reader_path(state_dir, path, reader_name)
    with _locked(lock):
        text = _read_or_none(path)
        if text is None:
            return _report_missing(path, out, err, as_json=args.json)
        items = entries(text)
        state = _load_state(reader_path, label="read record")
        if isinstance(state.get("seen"), list):
            seen = set(state["seen"])
            unseen = [e for e in items if _line_id(e["line"]) not in seen]
        else:
            newest = items[0]["date"] if items else None
            unseen = [e for e in items if e["date"] == newest]
            print("fleetwatch bulletin: no read record yet for %s on %s; showing the newest dated section"
                  % (_show(reader_name), _show(path)), file=err)
        shown = [e for e in unseen if not _area_off(e["area"], off)]
        skipped = len(unseen) - len(shown)
        if not args.peek:
            state["file"] = os.path.realpath(path)
            state["reader"] = reader_name
            state["seen"] = sorted({_line_id(e["line"]) for e in items})
            state["seen_at"] = now.isoformat(timespec="seconds")
            atomic_write(reader_path, json.dumps(state, indent=1) + "\n")
    if args.json:
        cleaned = [{k: _show(v) for k, v in e.items()} for e in shown]
        print(json.dumps(cleaned, ensure_ascii=True, indent=1), file=out)
    elif shown:
        _print_grouped(shown, out)
        print("\n%s shown, %d left out by scope" % (data.plural(len(shown), "lesson", "lessons"), skipped),
              file=out)
    else:
        print("0 lessons shown, %d left out by scope" % skipped, file=out)
    return PENDING if shown else QUIET


def _session_name():
    """The calling Claude session's name, or None outside one."""
    from . import write_status
    try:
        paths = data.default_paths()
        return write_status.find_session(paths["sessions"], data.Ancestry(paths.get("ps")), os.getpid())[0]
    except Exception:
        return None


def build_parser():
    p = argparse.ArgumentParser(
        prog="fleetwatch bulletin",
        description="The fleet lessons bulletin: add a lesson under today's date, list what no pointer has "
                    "covered yet, record that a pointer went out, or read unseen lessons for this session. "
                    "File order: --file, FLEETWATCH_BULLETIN, [bulletin] file in settings.toml (relative to "
                    "the config folder), else <data dir>/bulletin.md.")
    p.add_argument("--file", help="the bulletin to read and write")
    sub = p.add_subparsers(dest="verb", required=True)
    a = sub.add_parser("add", help="append one lesson under today's date and an area")
    a.add_argument("--area", required=True, help="the area heading, such as Everyone, Chat or Reviews")
    a.add_argument("--by", help="the session credited (default: the calling session's name)")
    a.add_argument("lesson", help="the lesson, one line")
    pe = sub.add_parser(
        "pending",
        help="list lessons no pointer has covered (exit 10 when any); with no pointer yet, shows only the "
             "newest dated section and `sent` then records every line")
    pe.add_argument("--json", action="store_true")
    sub.add_parser(
        "sent",
        help="record that the pointer for the last `pending` listing went out (records every line in the "
             "file after the first `pending`)")
    nw = sub.add_parser(
        "new",
        help="list unseen lessons for the calling session, respecting its scope (exit 10 when any); with no "
             "record yet, shows only the newest dated section and records every line")
    nw.add_argument("--peek", action="store_true", help="show unseen lessons without recording them as seen")
    nw.add_argument("--json", action="store_true")
    return p


def run(argv, out, err, today=None, now=None, state_dir=None, session_name=None,
        paths=None, ppids=None, start_pid=None):
    args = build_parser().parse_args(argv)
    path = _resolve(args.file) if args.file else default_file()
    now = now or datetime.now(settings.LOCAL_TZ)
    today = today or now.date()
    state_dir = state_dir or settings.config_dir()
    try:
        if args.verb == "add":
            return cmd_add(args, path, state_dir, today, session_name or _session_name, out)
        if args.verb == "pending":
            return cmd_pending(args, path, state_dir, now, out, err)
        if args.verb == "new":
            return cmd_new(args, path, state_dir, now, out, err,
                           paths=paths, ppids=ppids, start_pid=start_pid)
        return cmd_sent(path, state_dir, now, out)
    except BulletinError as exc:
        print("fleetwatch bulletin: %s" % exc, file=err)
        return FAILED
    except OSError as exc:
        print("fleetwatch bulletin: %s" % data.clean(exc)[:120], file=err)
        return FAILED


def main(argv):
    return run(argv, sys.stdout, sys.stderr)
