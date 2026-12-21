"""`fleetwatch prune`: park finished sessions' status files in .pruned/, and bring them back on return.

Nothing here deletes a status file. A file is a candidate only when its session is not live, has
been quiet past the window, holds nothing waiting on the user, declares no watches, and is not on the
keep list.
"""
import argparse
import glob
import os
import re
import sys
import time

from . import config, data

PRUNED = ".pruned"
SAFE_ID = re.compile(r"[A-Za-z0-9_-]+")
COLLIDED = re.compile(r"^(.*)\.\d{9,}\.json$")


def pruned_dir(status):
    return os.path.join(status, PRUNED)


def transcript_mtime(projects, sid):
    """Newest mtime of ~/.claude/projects/*/<sid>.jsonl, or None."""
    if not projects or not isinstance(sid, str) or not SAFE_ID.fullmatch(sid):
        return None
    best = None
    for path in glob.glob(os.path.join(glob.escape(projects), "*", sid + ".jsonl")):
        try:
            best = max(best or 0.0, os.path.getmtime(path))
        except OSError:
            continue
    return best


def transcript_paths(paths, sid):
    """Every transcript of a session: the projects folder first, then the archive that mirrors it."""
    if not isinstance(sid, str) or not SAFE_ID.fullmatch(sid):
        return []
    out = []
    for root in (paths.get("projects"), paths.get("archive")):
        if root:
            out += sorted(glob.glob(os.path.join(glob.escape(root), "*", sid + ".jsonl")))
    return out


def named_state(paths, d):
    """True when the user named the session, False when not, None when it cannot be told.

    The transcript decides: a session is named when its newest custom-title record holds a title
    (what /rename and `claude -n` write), exactly as the Resume tab reads it. With no transcript in
    the projects folder or the archive, only a generated name (a helper's wt-, run- or t1- prefix,
    or a bare ID) shows the session unnamed; any other name could be a title the user chose, so the
    session stays unclassified, and so does one whose transcript cannot be read.
    """
    from . import resume
    found = transcript_paths(paths, sid_of(d))
    if not found:
        return False if data.HELPER_NAME.search(d["session"]) else None
    try:
        return any(resume.last_title(p, 0, os.path.getsize(p)) for p in found)
    except (OSError, ValueError):
        return None


def read_folder(folder):
    """[(path, parsed status dict)] for each readable status file directly in folder."""
    out = []
    for path in sorted(glob.glob(os.path.join(glob.escape(folder), "*.json"))):
        if not os.path.isfile(path):
            continue
        try:
            d = data.load_json(path)
        except Exception:
            continue
        if isinstance(d, dict) and isinstance(d.get("session"), str) \
                and data.to_epoch(d.get("updated")) is not None:
            out.append((path, d))
    return out


def sid_of(d):
    sid = d.get("sessionId")
    return sid if isinstance(sid, str) and sid else None


def open_items(d):
    """(questions, upcoming + remind) counts: everything that may be waiting on the user."""
    ups = d.get("upcoming")
    return (len(data.items_of(d.get("questions"))),
            (len(ups) if isinstance(ups, list) else 0) + len(data.items_of(d.get("remind"))))


def kept(name, keep):
    return name.strip().casefold() in {k.strip().casefold() for k in keep}


def last_activity(d, projects):
    return max(x for x in (data.to_epoch(d.get("updated")),
                           transcript_mtime(projects, sid_of(d))) if x is not None)


class Plan:
    """What a prune would do right now: candidates, files kept for open items, counts left alone.

    Unnamed sessions are the candidates. Named ones wait in `kept_named` (they join the candidates when
    `include_named` is set), and sessions that could not be classified wait in `kept_unknown`, always.
    """

    def __init__(self, paths, now, settings, candidates=(), kept_open=(), left=None, kept_named=(),
                 kept_unknown=(), include_named=False):
        self.paths, self.now, self.settings = paths, now, settings
        self.candidates, self.kept_open = list(candidates), list(kept_open)
        self.kept_named, self.kept_unknown = list(kept_named), list(kept_unknown)
        self.include_named = include_named
        self.left = dict(left or {"live": 0, "recent": 0, "keep": 0, "watches": 0})

    def include(self, named):
        """The same plan with named sessions counted as candidates, or not. Reads nothing again."""
        if named == self.include_named:
            return self
        both = sorted(self.candidates + self.kept_named, key=lambda e: e["last"])
        if named:
            cands, kept = both, []
        else:
            cands, kept = [e for e in both if not e["named"]], [e for e in both if e["named"]]
        return Plan(self.paths, self.now, self.settings, cands, self.kept_open, self.left, kept,
                    self.kept_unknown, named)


def make_plan(paths, now, records, settings, include_named=False):
    """Classify every status file. `records` come from data.build_records."""
    live_ids = {sid for r in records if r["live"]
                for sid in (r["sessionId"], r.get("terminal_session_id")) if sid}
    live_names = {r["name"] for r in records if r["live"]}
    quiet_s, keep = settings["quiet_s"], settings["keep"]
    plan = Plan(paths, now, settings, include_named=include_named)
    for path, d in read_folder(paths["status"]):
        name = d["session"]
        if sid_of(d) in live_ids or name in live_names:
            plan.left["live"] += 1
            continue
        if kept(name, keep):
            plan.left["keep"] += 1
            continue
        if d.get("watches"):
            # `fleetwatch watch run` reads a stopped session's watches from this file
            plan.left["watches"] += 1
            continue
        last = last_activity(d, paths.get("projects"))
        if now - last <= quiet_s:
            plan.left["recent"] += 1
            continue
        q, u = open_items(d)
        entry = {"name": data.clean(name), "path": path, "sessionId": sid_of(d), "last": last,
                 "questions": q, "upcoming": u, "named": False,
                 "reason": "not live, quiet for %s" % data.human(now - last)}
        if q or u:
            plan.kept_open.append(entry)
            continue
        named = named_state(paths, d)
        if named is None:
            plan.kept_unknown.append(entry)
            continue
        entry["named"] = named
        (plan.kept_named if named and not include_named else plan.candidates).append(entry)
    for lst in (plan.candidates, plan.kept_open, plan.kept_named, plan.kept_unknown):
        lst.sort(key=lambda e: e["last"])
    return plan


def live_now(paths, now, sid, name):
    """Cheap fresh liveness for one session straight from the registry, right before a move."""
    for g in data.read_registry(paths["sessions"]):
        if (sid and g.get("sessionId") == sid) or (isinstance(name, str) and name and g.get("name") == name):
            if data.pid_alive(g.get("pid")):
                return True
            acts = [data.to_epoch(g.get("statusUpdatedAt")), data.to_epoch(g.get("updatedAt"))]
            acts = [a for a in acts if a]
            if g.get("status") == "busy" and acts and now - max(acts) <= data.BUSY_RECENT_S:
                return True
    return False


def apply(plan, now=None):
    """Move the listed candidates that are still candidates. Returns (moved names, [(name, why skipped)]).

    The plan is re-derived from fresh records first, so a session that came back since the
    listing drops out, and only files the user was shown are moved. Each file is then checked
    once more, against the registry and its own contents, immediately before its move.
    """
    now = time.time() if now is None else now
    paths, settings = plan.paths, plan.settings
    warnings = []
    fresh = make_plan(paths, now, data.build_records(paths, now, warnings), settings, plan.include_named)
    fresh_paths = {c["path"] for c in fresh.candidates}
    moved, skipped = [], []
    for c in plan.candidates:
        if c["path"] not in fresh_paths:
            skipped.append((c["name"], "no longer a candidate"))
            continue
        if live_now(paths, now, c["sessionId"], c["name"]):
            skipped.append((c["name"], "went live"))
            continue
        try:
            d = data.load_json(c["path"])
            if open_items(d) != (0, 0) or now - last_activity(d, paths.get("projects")) <= settings["quiet_s"]:
                raise ValueError("changed")
        except Exception:
            skipped.append((c["name"], "changed since the listing"))
            continue
        try:
            park(paths["status"], c["path"], now)
        except OSError as exc:
            skipped.append((c["name"], "could not move (%s)" % type(exc).__name__))
            continue
        moved.append(c["name"])
    return moved, skipped


def park(status, path, now):
    """Move one status file into .pruned/, never over a file already parked there. Returns its new path."""
    dest = pruned_dir(status)
    os.makedirs(dest, exist_ok=True)
    target = os.path.join(dest, os.path.basename(path))
    if os.path.exists(target):
        target = os.path.join(dest, "%s.%d.json" % (os.path.basename(path)[:-5], int(now)))
    os.replace(path, target)
    return target


def original_name(fname):
    m = COLLIDED.match(fname)
    return (m.group(1) + ".json") if m else fname


def read_pruned(status):
    """[(path, dict)] for the parked files."""
    return read_folder(pruned_dir(status))


def _newer_exists(status, d):
    """True when the folder already holds a file for this session at least as new as d."""
    sid, mine = sid_of(d), data.to_epoch(d["updated"])
    for _path, other in read_folder(status):
        same = (sid_of(other) == sid) if sid else (other["session"] == d["session"])
        if same and data.to_epoch(other["updated"]) >= mine:
            return True
    return False


def _put_back(status, path, d):
    """Move one parked file back unless a file for the session is as new. True when moved."""
    target = os.path.join(status, original_name(os.path.basename(path)))
    if _newer_exists(status, d):
        return False
    if os.path.exists(target):
        try:
            old = data.load_json(target)
            # A different session's file under the same name is never overwritten.
            if not isinstance(old, dict) or old.get("session") != d["session"] \
                    or sid_of(old) != sid_of(d):
                return False
        except Exception:
            return False
    os.replace(path, target)
    return True


def restore_returned(status, records):
    """Move back the parked file of every session that is live again; returns one note per file."""
    notes = []
    live = [r for r in records if r["live"]]
    for path, d in read_pruned(status):
        sid = sid_of(d)
        back = any(r["sessionId"] == sid for r in live) if sid \
            else any(r["name"] == d["session"] for r in live)
        if back and _put_back(status, path, d):
            notes.append("restored status file for %s (session is live again)" % data.clean(d["session"]))
    return notes


def restore_named(status, name):
    """Hand restore. Returns (message, ok)."""
    want = name.strip().casefold()
    found = [(p, d) for p, d in read_pruned(status)
             if d["session"].casefold() == want
             or os.path.basename(original_name(os.path.basename(p)))[:-5].casefold() == want]
    if not found:
        return "no pruned status file for %s" % name, False
    path, d = max(found, key=lambda x: data.to_epoch(x[1]["updated"]))
    if _put_back(status, path, d):
        return "restored %s" % data.clean(d["session"]), True
    return "%s already has a status file that is as new; the parked copy stays in %s" % (
        data.clean(d["session"]), PRUNED), False


# ---------------------------------------------------------------- the command line

def why(c):
    """The reason line of a candidate, marking a named session."""
    return ("named session, " if c.get("named") else "") + c["reason"]


def _kept_lines(entries, heading):
    lines = ["", heading]
    for c in entries:
        lines.append("  %-42s last active %-7s %s" % (data.trunc(c["name"], 42, True), data.day(c["last"]),
                                                      c["reason"]))
    return lines


def listing(plan, quiet_label):
    kind = "sessions" if plan.include_named else "unnamed sessions"
    lines = ["Ready to prune (%d), %s not live and quiet for over %s:" % (len(plan.candidates), kind, quiet_label)]
    for c in plan.candidates:
        lines.append("  %-42s last active %-7s %s" % (data.trunc(c["name"], 42, True), data.day(c["last"]),
                                                      why(c)))
    if not plan.candidates:
        lines.append("  none")
    if plan.kept_open:
        lines += ["", "Kept: has open items (%d), never pruned:" % len(plan.kept_open)]
        for c in plan.kept_open:
            lines.append("  %-42s last active %-7s %s" % (
                data.trunc(c["name"], 42, True), data.day(c["last"]),
                ", ".join(x for x in (data.plural(c["questions"], "question") if c["questions"] else "",
                                      data.plural(c["upcoming"], "upcoming item") if c["upcoming"] else "") if x)))
    if plan.kept_named:
        lines += _kept_lines(plan.kept_named, "Kept: named session (%d), pruned only with --include-named:"
                             % len(plan.kept_named))
    if plan.kept_unknown:
        lines += _kept_lines(plan.kept_unknown, "Kept: could not tell if named (%d), never pruned:"
                             % len(plan.kept_unknown))
    left = plan.left
    lines += ["", "Left alone: %d live, %d recent, %d on the keep list%s" % (
        left["live"], left["recent"], left["keep"],
        ", %d with watches" % left["watches"] if left.get("watches") else "")]
    return "\n".join(lines)


def build_parser():
    p = argparse.ArgumentParser(prog="fleetwatch prune", description="Move finished sessions' status files "
                                "to .pruned/. A dry run unless --yes is given; nothing is ever deleted.")
    p.add_argument("--yes", action="store_true", help="move the candidates")
    p.add_argument("--restore", metavar="NAME", help="move one pruned file back")
    p.add_argument("--include-named", action="store_true",
                   help="also prune sessions you named (/rename or claude -n); by default only unnamed ones")
    p.add_argument("--quiet", type=data.parse_window, metavar="WINDOW",
                   help="how long a session must be quiet, e.g. 24h or 3d (default from prune.toml, else 24h)")
    p.add_argument("--command")
    p.add_argument("--sessions-dir")
    p.add_argument("--jobs-dir")
    p.add_argument("--status-dir")
    return p


def main(argv):
    args = build_parser().parse_args(argv)
    paths = data.default_paths()
    for key, val in (("command", args.command), ("sessions", args.sessions_dir),
                     ("jobs", args.jobs_dir), ("status", args.status_dir)):
        if val:
            paths[key] = val
    if args.restore:
        msg, ok = restore_named(paths["status"], args.restore)
        print(msg)
        return 0 if ok else 1
    settings, warning = config.load_prune()
    if warning:
        print("warning: " + warning, file=sys.stderr)
    if args.quiet:
        settings["quiet_s"] = args.quiet
    now, warnings = time.time(), []
    records = data.build_records(paths, now, warnings)
    for w in warnings:
        print(w, file=sys.stderr)
    plan = make_plan(paths, now, records, settings, args.include_named)
    print(listing(plan, data.human(settings["quiet_s"])))
    if not args.yes:
        print("\nDry run: nothing moved. Add --yes to move the %d to %s/" % (
            len(plan.candidates), os.path.join(paths["status"], PRUNED)))
        return 0
    moved, skipped = apply(plan, now)
    print("\nMoved %d to %s/. `fleetwatch prune --restore NAME` brings one back." % (
        len(moved), os.path.join(paths["status"], PRUNED)))
    for name, why in skipped:
        print("  skipped %s: %s" % (name, why))
    return 0
