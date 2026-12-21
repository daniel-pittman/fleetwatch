"""`fleetwatch resume`: find a custom-named main session by name and bring it back in its own folder.

Transcripts are only read here. The writes under the projects folder are copying back a transcript
that survives only in the archive, and the per-session resume locks in their own folder (LOCK_FOLDER).
Everything in this module runs off the UI thread, because a first scan reads whole files.
"""
import argparse
import fcntl
import json
import math
import os
import re
import shlex
import shutil
import signal
import stat
import sys
import time

from . import config, data, find, iterm, park, prune, runner

SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
SESSION_FILE = re.compile(SESSION_ID.pattern + r"\.jsonl")
WORKTREE = re.compile(r"/(\.claude/)?worktrees?/|-worktrees?(/|$)|/wt-[^/]*(/|$)")
SID_QUERY = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{0,4}(?:-[0-9a-f]{0,4}(?:-[0-9a-f]{0,4}"
                       r"(?:-[0-9a-f]{0,12})?)?)?)?", re.IGNORECASE)
TITLE_MARK = b'"type":"custom-title"'
CHUNK = 1 << 20
HEAD_LINES = 2000
CACHE_VERSION = 1
# A transcript written this recently may belong to a process fleetwatch cannot see yet.
IN_USE_S = 60
RETRY_MARGIN_S = 2
MAX_RETRIES = 2
MAX_WAIT_S = 180
INTERRUPTED = 130         # the shell's code for a command stopped by Control-C; a refusal is 1 or 3
# One lock file per session ID, in a folder at the root of the projects folder. The lock lives with the
# transcripts, not in fleetwatch's state folder, so every fleetwatch that reaches a transcript shares one
# lock for it whatever its own state or config folder. Claude Code writes each resumed session's transcript
# under the projects folder, so a resume can always create it there; the archive copies only transcripts
# and session folders, never this one.
LOCK_FOLDER = ".fleetwatch-resume-locks"
TAKEOVER_LOCK = ".takeover"   # in LOCK_FOLDER: serializes stale-lock removal with holder registration
# The guard covers only lock-file reads and writes, so a longer wait means its holder is stopped or stuck.
TAKEOVER_WAIT_S = 2
HOLDER_SETTLE_S = 0.2     # far longer than a new holder takes between its flock and writing its pid
MAX_EPOCH = 4e10          # year 3000; parked.json is hand-editable and date_label must not overflow
LOOP_NOTE = "%s ran on a scheduled loop. A cron does not survive a session ending, so start its loop " \
            "again once it is back."
# Claude Code's -p and SDK runs record this entrypoint. Nearly every transcript is one, and none is a
# session someone would want back by name, so these are never read past their first records.
HELPER_ENTRYPOINT = "sdk-"


# ---------------------------------------------------------------- reading one transcript

def read_head(path):
    """(first cwd, entrypoint, sidechain). The first cwd is the launch folder: later records follow
    the session when its working folder moves or when it is resumed somewhere else."""
    with open(path, "rb") as fh:
        for i, line in enumerate(fh):
            if i >= HEAD_LINES:
                break
            if b'"cwd"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if isinstance(d, dict) and isinstance(d.get("cwd"), str):
                return d["cwd"], d.get("entrypoint"), bool(d.get("isSidechain"))
    return None, None, False


def _title_in(line):
    try:
        d = json.loads(line)
    except ValueError:
        return None
    if isinstance(d, dict) and d.get("type") == "custom-title" and isinstance(d.get("customTitle"), str):
        return data.clean(d["customTitle"]).strip() or None
    return None


def last_title(path, start, end):
    """The newest custom title in bytes [start, end), searching backward from the end.

    Claude Code repeats the title through a named transcript, so a named file stops within a chunk or
    two; only a file with no title is read in full. The mark can sit inside a nested object, so each
    hit is parsed and must be a whole top-level record.
    """
    with open(path, "rb") as fh:
        pos, carry = end, b""
        while pos > start:
            at = max(start, pos - CHUNK)
            fh.seek(at)
            buf = fh.read(pos - at) + carry
            if at > start:
                cut = buf.find(b"\n")
                carry, buf = (buf, b"") if cut < 0 else (buf[:cut], buf[cut + 1:])
            hit = buf.rfind(TITLE_MARK)
            while hit >= 0:
                head = buf.rfind(b"\n", 0, hit) + 1
                tail = buf.find(b"\n", hit)
                title = _title_in(buf[head:tail if tail >= 0 else len(buf)])
                if title:
                    return title
                hit = buf.rfind(TITLE_MARK, 0, head)
            pos = at
    return None


def read_transcript(path, size, mtime, prev):
    """What the index keeps for one transcript, reading as little as the cache allows."""
    if prev and prev.get("size") == size and prev.get("mtime") == mtime:
        return prev
    if prev and prev.get("helper"):
        return dict(prev, size=size, mtime=mtime)
    if prev and prev.get("cwd") and prev.get("size", size + 1) <= size:
        # Transcripts only grow, so only what was added can hold a newer title.
        return dict(prev, size=size, mtime=mtime, title=last_title(path, prev["size"], size) or prev.get("title"))
    cwd, entry, side = read_head(path)
    if side or (isinstance(entry, str) and entry.startswith(HELPER_ENTRYPOINT)):
        return {"size": size, "mtime": mtime, "helper": True}
    return {"size": size, "mtime": mtime, "cwd": cwd, "title": last_title(path, 0, size)}


# ---------------------------------------------------------------- the index

def _transcripts(root):
    """(path, sessionId, size, mtime) for each session file one level under root."""
    try:
        folders = list(os.scandir(root))
    except OSError:
        return
    for folder in folders:
        try:
            if not folder.is_dir():
                continue
            with os.scandir(folder.path) as it:
                for f in it:
                    if SESSION_FILE.fullmatch(f.name):
                        st = f.stat()
                        yield f.path, f.name[:-6], st.st_size, st.st_mtime
        except OSError:
            continue


def _load_cache(path):
    try:
        doc = data.load_json(path)
    except (OSError, ValueError):
        return {}
    if isinstance(doc, dict) and doc.get("version") == CACHE_VERSION and isinstance(doc.get("files"), dict):
        return {k: v for k, v in doc["files"].items() if _cache_entry_ok(v)}
    return {}


def _number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _cache_entry_ok(v):
    """A hand-edited entry of the wrong shape is a miss: the file is read again."""
    return (isinstance(v, dict) and _number(v.get("size")) and _number(v.get("mtime"))
            and all(isinstance(v.get(k), (str, type(None))) for k in ("cwd", "title")))


def scan(paths, cache_path=None, write_cache=True):
    """{sessionId: {path, archived, mtime, cwd, title}} for every main session, helpers left out.

    The archive mirrors the projects folder, so a transcript counts from it only when the projects
    folder no longer has that session. The cache is keyed by file; an unchanged file costs one stat.
    """
    cache_path = cache_path or config.resume_cache_path()
    old = _load_cache(cache_path)
    new, sessions = {}, {}
    for root, archived in ((paths["projects"], False), (paths.get("archive"), True)):
        if not root:
            continue
        for path, sid, size, mtime in _transcripts(root):
            if archived and sid in sessions:
                continue
            try:
                info = read_transcript(path, size, mtime, old.get(path))
            except OSError:
                continue
            new[path] = info
            if info.get("helper") or (sid in sessions and sessions[sid]["mtime"] >= mtime):
                continue
            sessions[sid] = dict(info, path=path, archived=archived)
    for s in sessions.values():
        s["folder_ok"] = bool(s.get("cwd")) and os.path.isdir(s["cwd"])
    if write_cache and new != old:
        try:
            config.atomic_write(cache_path, json.dumps({"version": CACHE_VERSION, "files": new}))
        except OSError:
            pass
    return sessions


def _newer(table, key, d):
    cur = table.get(key)
    if cur is None or data.to_epoch(d.get("updated")) >= data.to_epoch(cur.get("updated")):
        table[key] = d


def read_personas(paths):
    """(persona by sessionId, persona by name, status by sessionId, status by name) from status files,
    parked ones included, since a finished session's file has usually been pruned. A name counts only
    for a file with no sessionId. Of several files for one key the newest `updated` wins."""
    by_id, by_name, file_id, file_name = {}, {}, {}, {}
    status = paths.get("status")
    if status:
        for _path, d in prune.read_folder(status) + prune.read_pruned(status):
            sid = prune.sid_of(d)
            _newer(file_id, sid, d) if sid else _newer(file_name, d["session"], d)
            if d.get("persona"):
                if sid:
                    by_id[sid] = data.clean(d["persona"])
                else:
                    by_name[d["session"]] = data.clean(d["persona"])
    return by_id, by_name, file_id, file_name


def left_of(d):
    """What a status file says about where its session left off: working_on, the first of its
    upcoming items (earliest dated, else an undated one), the question count and when it was written."""
    if not d:
        return None
    items = data.session_upcoming(d, "", [])
    dated = sorted((i for i in items if i["due"]), key=lambda i: i["due"])
    nxt = (dated or items or [None])[0]
    return {"was": data.clean(d.get("working_on") or "").strip(), "updated": data.to_epoch(d.get("updated")),
            "questions": len(data.items_of(d.get("questions"))),
            "next": None if nxt is None else (nxt["due"].strftime("%b %-d") if nxt["due"] else "(no date)",
                                              nxt["what"])}


def left_off(e, now):
    """The one line a stopped session's row shows, or None without a status file."""
    left = e.get("left")
    if not left:
        return None
    parts = []
    if left["was"]:
        parts.append("was: " + data.trunc(left["was"], 90, True))
    if left["next"]:
        parts.append("next: %s %s" % (left["next"][0], data.trunc(left["next"][1], 50, True)))
    if left["questions"]:
        parts.append(data.plural(left["questions"], "question"))
    if left["updated"]:
        parts.append("status %s ago" % data.human(now - left["updated"]))
    return " · ".join(parts) or None


class Loaded:
    """One scan: main sessions and personas, plus the parked table, which changes on its own."""

    def __init__(self, sessions, personas, parked):
        self.sessions, self.personas, self.parked = sessions, personas, parked

    def entries(self, include_unnamed=False, include_all=False):
        return build_entries(self.sessions, self.parked, self.personas, include_unnamed, include_all)


def load(paths, cache_path=None, parked_path=None, write_cache=True):
    """A fresh Loaded. A corrupt parked file raises park.ParkedError."""
    return Loaded(scan(paths, cache_path, write_cache), read_personas(paths), park.load(parked_path))


def build_entries(sessions, parked, personas, include_unnamed=False, include_all=False):
    """Rows to offer: custom-named main sessions, plus anything parked by hand. Parked first, then
    newest first. Worktree lanes and helper-style names are left out even when they carry a title."""
    by_id, by_name, file_id, file_name = tuple(personas) + ({}, {})[len(personas) - 2:]
    # parked.json can be edited by hand, so nothing from it reaches a terminal or claude unchecked.
    parked = {sid: p for sid, p in parked.items() if SESSION_ID.fullmatch(sid)}
    out = []

    def entry(sid, name, s):
        p = parked.get(sid) or {}
        when = p.get("parked_at")
        return {"sid": sid, "name": name, "cwd": s.get("cwd"), "last": s.get("mtime"),
                "named": bool(s.get("title") or p.get("name")), "source_named": bool(s.get("title")),
                "path": s.get("path"), "archived": bool(s.get("archived")),
                "folder_ok": bool(s.get("folder_ok")),
                "persona": by_id.get(sid) or by_name.get(name),
                "left": left_of(file_id.get(sid) or file_name.get(name)),
                "parked": sid in parked, "note": data.clean(p.get("note") or ""),
                "parked_at": when if _number(when) and 0 < when < MAX_EPOCH else None,
                "held": None, "job": None}

    for sid, s in sessions.items():
        title, cwd, p = s.get("title"), s.get("cwd") or "", parked.get(sid)
        named = title and cwd and not data.HELPER_NAME.search(title) and not WORKTREE.search(cwd)
        if named or p or include_all or (include_unnamed and not title and cwd and not WORKTREE.search(cwd)):
            out.append(entry(sid, title or data.clean((p or {}).get("name") or sid), s))
    for sid, p in parked.items():
        if sid not in sessions:
            out.append(entry(sid, data.clean(p.get("name") or sid), {}))
    out.sort(key=lambda e: (not e["parked"], -(e["last"] or 0), e["name"].casefold()))
    return out


def is_hidden(entry, hidden=None):
    """Whether a Resume entry is hidden in fleetwatch's state."""
    if hidden is None:
        hidden = config.load_state()[0]["resume_hidden"]
    return entry["sid"] in hidden


def visible_entries(entries, hidden, show_hidden=False):
    """Exclude hidden entries before callers sort or group them."""
    return [dict(e, hidden=is_hidden(e, hidden)) for e in entries
            if show_hidden or not is_hidden(e, hidden)]


def held_map(records):
    """{sessionId: record} for sessions a process or the background daemon still holds.

    Live is what the rest of fleetwatch counts as live. A background session that `claude agents` lists is
    held even with no pid.
    """
    held = {}
    for r in records:
        if r["sessionId"] and (r["live"] or (r["agent_kind"] == "background" and r.get("job_id"))):
            held[r["sessionId"]] = r
            if r["live"] and r.get("terminal_session_id"):
                held[r["terminal_session_id"]] = r
    return held


def mark_held(entries, held):
    """Copies of the entries with who holds each one, from held_map."""
    out = []
    for e in entries:
        r = held.get(e["sid"])
        how = None if r is None else "live" if r["live"] else "background"
        out.append(dict(e, held=how, job=(r or {}).get("job_id")))
    return out


def offered(entries):
    """What a list of things to resume shows: running sessions only when parked."""
    return [e for e in entries if e["parked"] or not e["held"]]


def match(query, entries, id_entries=None):
    """ID first, then loose name match in the best band: exact, word-start,
    (prefix and initials count the same, so `grant` finds every Grant session), then substrings,
    then subsequences. A subsequence must not widen a list that has a real match in it."""
    q = query.strip()
    if SID_QUERY.fullmatch(q):
        found = [e for e in (entries if id_entries is None else id_entries)
                 if e["sid"].casefold().startswith(q.casefold())]
        if found:
            return found
        return [e for e in entries if e.get("source_named", True) and e["name"].casefold() == q.casefold()]
    exact = [e for e in entries if e["name"].casefold() == q.casefold()]
    if exact:
        return exact
    scored = []
    for e in entries:
        s = find.score(q, [e["name"], e["persona"] or ""])
        if s is not None:
            scored.append((max(s[0], 1), e))
    if not scored:
        return []
    band = min(s for s, _ in scored)
    return [e for s, e in scored if s == band]


# ---------------------------------------------------------------- showing them

_CLOUD = re.compile(r"^~/Library/CloudStorage/(?:OneDrive-[^/]*|GoogleDrive-[^/]*/My Drive|(Dropbox))(?=/|$)")


def home_folder(cwd):
    """cwd with the home folder written as ~. FLEETWATCH_DISPLAY_HOME names the folder shown as ~
    instead: the demo sets it so its temporary folder reads as a home folder on screen."""
    home = os.environ.get("FLEETWATCH_DISPLAY_HOME") or data.HOME
    if cwd == home or cwd.startswith(home + "/"):
        return "~" + cwd[len(home):]
    return cwd


def short_folder(cwd, width=64):
    """A folder for a row: cloud-storage prefixes folded and the tail kept, since the last folders
    are what tell two sessions of one name apart."""
    if not cwd:
        return "folder unknown"
    p = home_folder(cwd)
    m = _CLOUD.match(p)
    if m:
        label = "Dropbox" if m.group(1) else "OneDrive" if "OneDrive-" in m.group(0) else "Drive"
        p = label + p[m.end():]
    p = data.clean(p)
    return p if len(p) <= width else "…" + p[-(width - 1):]


def usable_folder(cwd):
    """True for an absolute path with no control characters. Anything else is refused rather than
    escaped: a folder name comes from a transcript, and it reaches terminals and shell lines. A clean
    that changes the path found a control character, newlines and tabs included."""
    return isinstance(cwd, str) and os.path.isabs(cwd) and cwd == data.clean(cwd)


def tags(e):
    out = []
    if e.get("hidden"):
        out.append("hidden")
    if e["held"] == "live":
        out.append("running")
    elif e["held"] == "background":
        out.append("background session")
    if not e["path"]:
        out.append("no transcript")
    elif e["cwd"] and not usable_folder(e["cwd"]):
        out.append("folder unusable")
    elif not e["folder_ok"]:
        out.append("folder gone")
    if e["archived"]:
        out.append("archived")
    return out


def listing(entries, now):
    """Numbered rows for a terminal: name, last-active date, folder, any parked note, then where it left off."""
    lines = []
    width = len(str(len(entries)))
    for i, e in enumerate(entries, 1):
        name = e["name"] + (" (%s)" % e["persona"] if e["persona"] else "")
        lines.append("%*d. %s  %s  %s%s" % (width, i, name, data.date_label(e["last"], now),
                                            short_folder(e["cwd"]),
                                            "".join("  [%s]" % t for t in tags(e))))
        if e["parked"]:
            lines.append("%*s  parked %s%s" % (width, "", data.date_label(e["parked_at"], now),
                                               ": " + e["note"] if e["note"] else ""))
        line = left_off(e, now)
        if line:
            lines.append("%*s  %s" % (width, "", line))
    return "\n".join(lines)


def choose(entries, out, now=None, ask=input):
    """Show numbered rows and ask for one. Without a terminal, list them and return None."""
    print(listing(entries, time.time() if now is None else now), file=out)
    if not (sys.stdin.isatty() and sys.stdout.isatty()) and ask is input:
        return None
    try:
        answer = ask("Which one? 1-%d, Enter cancels: " % len(entries)).strip()
    except (EOFError, KeyboardInterrupt):
        print(file=out)
        return None
    if answer.isascii() and answer.isdigit() and 1 <= int(answer) <= len(entries):
        return entries[int(answer) - 1]
    if answer:
        print("no such row", file=out)
    return None


# ---------------------------------------------------------------- bringing one back

class Blocked(Exception):
    """Why a session cannot be resumed now. kind: live, background, resuming, unknown, recent, unsafe, gone
    or missing."""

    def __init__(self, kind, message, record=None):
        super().__init__(message)
        self.kind, self.record = kind, record


def claude_argv(sid):
    return shlex.split(os.environ.get("FLEETWATCH_CLAUDE_CMD", "claude")) + ["--resume", sid]


def shell_line(entry):
    """A line to paste by hand when fleetwatch cannot start claude itself. shlex quotes the folder, which
    comes from data; the session name never enters it."""
    return "cd %s && %s" % (shlex.quote(entry["cwd"]), shlex.join(claude_argv(entry["sid"])))


def window_command(entry):
    """What a new window runs: fleetwatch again, by session ID, through an interactive login shell for PATH
    as the hotkey profile does. The ID is the only data in the string, and the second fleetwatch repeats
    the gate and does the chdir and exec. A refusal waits for a key, or the window would vanish with
    the reason in it."""
    inner = "%s || { echo Press Enter to close; read; }" % resume_here_line(entry)
    return shlex.join([os.environ.get("SHELL") or "/bin/bash", "-ilc", inner])


def resume_here_line(entry):
    """`fleetwatch resume <id> --here`: what a new window runs, and the line to paste when no window can be
    opened. It goes through fleetwatch again, so it takes the session's lock and repeats the gate."""
    return "%s resume %s --here" % (os.environ.get("FLEETWATCH_SELF_CMD", "fleetwatch"), shlex.quote(entry["sid"]))


def _copy_new(src, dest):
    """Copy src to dest through a temp file and a hard link: dest is never overwritten and never seen
    half-written. Returns False, copying nothing, when dest already exists."""
    temp = "%s.fleetwatch-restore-%d" % (dest, os.getpid())
    shutil.copy2(src, temp)
    try:
        os.link(temp, dest)
        return True
    except FileExistsError:
        return False
    finally:
        os.unlink(temp)


def copy_back(src, sid, paths):
    """Copy an archived transcript into the projects folder so Claude Code can find it, with the files of
    its folder of subagents and tool results. Returns (dest, copied); copied is False when the projects
    folder already had the transcript, which is left as it is. The archive keeps its copy, no file is
    ever overwritten, and a side file the projects folder already has is left alone. `fleetwatch resume`
    and `fleetwatch restore` both copy through here."""
    slug = os.path.basename(os.path.dirname(src))
    folder = os.path.join(paths["projects"], slug)
    os.makedirs(folder, exist_ok=True)
    dest = os.path.join(folder, sid + ".jsonl")
    copied = _copy_new(src, dest)
    side_src, side_dest = src[:-len(".jsonl")], dest[:-len(".jsonl")]
    if os.path.isdir(side_src) and not os.path.islink(side_src):
        for top, _dirs, files in os.walk(side_src):
            here = os.path.join(side_dest, os.path.relpath(top, side_src))
            os.makedirs(here, exist_ok=True)
            for name in files:
                s, d = os.path.join(top, name), os.path.join(here, name)
                if os.path.isfile(s) and not os.path.islink(s) and not os.path.lexists(d):
                    _copy_new(s, d)
    return dest, copied


def restore_from_archive(entry, paths):
    """The entry with its archive-only transcript copied back (see copy_back)."""
    dest, _copied = copy_back(entry["path"], entry["sid"], paths)
    return dict(entry, path=dest, archived=False)


def lock_path(paths, sid):
    return os.path.join(paths["projects"], LOCK_FOLDER, sid + ".lock")


def reserve(entry, paths):
    """Take the session's resume lock. Returns the fd that holds it, or None when there is no lock to take.
    Raises Blocked when another process holds it.

    The gate alone cannot keep two resumes of one session apart: a new claude takes seconds to appear in
    the registry, so two resumes started together both find nothing running. The lock is an flock, which
    belongs to the open file description, so a claude that inherits the fd (exec_here) keeps the session
    reserved while it runs, and the kernel drops the lock when the last holder exits.
    """
    sid = entry["sid"]
    if not isinstance(sid, str) or not SESSION_ID.fullmatch(sid):
        return None                     # the gate refuses it as missing; it never becomes part of a path
    path = lock_path(paths, sid)
    # Fails open: a read-only or broken lock folder would otherwise stop every resume, and the race the
    # lock closes needs two resumes of one session within seconds of each other.
    folder = os.path.dirname(path)
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        untrusted = _untrusted_folder(folder)
    except OSError as exc:
        return _unlocked(folder, exc)
    if untrusted:
        return _unlocked(folder, untrusted)
    taken_over = None
    # A second try follows only a takeover, or a file that a takeover replaced under this one; two resumes
    # over one stale lock then contend for the new file and one of them is refused.
    for last in (False, True):
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        except OSError as exc:
            return _unlocked(path, exc)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
                os.close(fd)
                return _unlocked(path, "it is not a regular file of yours")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                pid, why = _busy(entry, paths, path, fd)    # raises Blocked unless the holder has moved on
                if last or not _take_over(fd, path, pid):
                    raise _resuming(entry, path) from None
            finally:
                os.close(fd)
            taken_over = why
            continue
        except OSError as exc:
            os.close(fd)
            return _unlocked(path, exc)       # a filesystem without flock support
        try:
            registered = _register_holder(fd, path, entry)
        except BaseException:
            os.close(fd)
            raise
        if not registered:
            os.close(fd)
            if last:
                raise _resuming(entry, path)
            continue
        break
    if taken_over:
        print("warning: took over the resume lock %s: %s." % (data.clean(path), taken_over), file=sys.stderr)
    return fd


def _same_file(fd, path):
    """True when path still names the file open on fd."""
    try:
        a, b = os.fstat(fd), os.stat(path, follow_symlinks=False)
    except OSError:
        return False
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


def _lock_takeover_guard(path, operation):
    """Lock the guard briefly and return its fd, or None if it cannot be acquired."""
    try:
        guard = os.open(os.path.join(os.path.dirname(path), TAKEOVER_LOCK),
                        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError:
        return None
    locked = False
    try:
        end = time.monotonic() + TAKEOVER_WAIT_S
        while True:
            try:
                fcntl.flock(guard, operation | fcntl.LOCK_NB)
                locked = True
                return guard
            except BlockingIOError:
                if time.monotonic() >= end:
                    return None
                time.sleep(0.01)
    except OSError:
        return None
    finally:
        if not locked:
            os.close(guard)


def _take_over(fd, path, pid):
    """Unlink the stale lock only while its inode and recorded holder still match."""
    guard = _lock_takeover_guard(path, fcntl.LOCK_EX)
    if guard is None:
        return False
    try:
        if not _same_file(fd, path) or _holder_pid(fd) != pid:
            return False
        os.unlink(path)
        return True
    except OSError:
        return False
    finally:
        os.close(guard)


def _register_holder(fd, path, entry):
    # Serialize the inode check and pid write with takeover, so a resume that takes the flock after
    # an old holder exits either records its pid first or sees that a takeover removed its file.
    guard = _lock_takeover_guard(path, fcntl.LOCK_SH)
    if guard is None:
        raise _resuming(entry, path)
    try:
        if not _same_file(fd, path):
            return False
        try:
            os.ftruncate(fd, 0)
            os.pwrite(fd, b"%d\n" % os.getpid(), 0)  # also claude's pid after exec_here
        except OSError:
            pass   # an unreadable pid keeps the plain refusal
        return True
    finally:
        os.close(guard)


def _untrusted_folder(folder):
    """Why an existing lock folder cannot be trusted, or None. Anyone who can write to it could swap a
    session's lock file and let two resumes through, so it must be a real folder (not a link) that this
    user owns and that no group or other user can write."""
    st = os.lstat(folder)
    if not stat.S_ISDIR(st.st_mode):
        return "it is not a folder of its own"
    if st.st_uid != os.geteuid():
        return "another user owns it"
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return "others can write to it"
    return None


def _unlocked(what, why):
    """Say in one line that the resume goes ahead without a lock, naming the folder or file at fault in
    full; only the reason is cut. Returns None, reserve's "no lock"."""
    if isinstance(why, OSError):
        why = why.strerror or str(why)
    print("warning: resuming without a lock, as %s cannot be used: %s" % (
        data.clean(what), data.clean(str(why))[:80]), file=sys.stderr)
    return None


def release(fd):
    if fd is not None:
        os.close(fd)


def _holder_pid(fd):
    """The pid recorded in a lock file, or None when it is empty or unreadable."""
    try:
        raw = os.pread(fd, 32, 0)
    except OSError:
        return None
    m = re.fullmatch(rb"\s*([1-9][0-9]{0,9})\s*", raw)
    return int(m.group(1)) if m else None


def _moved_on(pid, sid, records):
    """Why the lock's recorded holder is no longer resuming session sid, or None when it may still be.
    Only an exited pid, or a live one the registry shows on another session, counts as moved on."""
    if pid is None:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "its holder (pid %d) has exited" % pid
    except OSError:
        pass
    others = {r["sessionId"] for r in records if r.get("pid") == pid and r.get("sessionId")}
    if others and sid not in others:
        return "its holder (pid %d) is now on another session" % pid
    return None


def _busy(entry, paths, path, fd):
    """The busy lock holder's pid and why it has moved on, so the lock may be taken over. Raises the
    refusal when it may still be resuming the session.

    A claude that fleetwatch started holds the lock for as long as it runs, so a session the registry shows
    running gets that refusal and its jump; so do a background session and liveness that cannot be read,
    each with its own message. The lock follows the open file, not the session: a claude that switches to
    another session keeps it, and so does a child that outlives the claude. Such a lock is judged by the
    pid its holder recorded.
    """
    records = _refuse_if_held(entry, paths)
    pid = _holder_pid(fd)
    why = _moved_on(pid, entry["sid"], records)
    # A new holder writes its pid just after taking the lock, so the previous holder's pid can be read in
    # between. It counts only when it is still there a moment later.
    if why:
        _settle()
        if _holder_pid(fd) == pid:
            return pid, why
    raise _resuming(entry, path)


def _settle():
    """The pause before a recorded pid counts as its holder's; tests replace it to act inside the pause."""
    time.sleep(HOLDER_SETTLE_S)


def _resuming(entry, path):
    return Blocked("resuming", "%s is being resumed in another window.\n(lock: %s; `lsof %s` shows what "
                               "holds it)" % (entry["name"], data.clean(path), shlex.quote(data.clean(path))))


def _refuse_if_held(entry, paths):
    """Raise Blocked when the session is running, or when fleetwatch cannot tell. Read fresh every time.
    Returns the records it read."""
    name = entry["name"]
    failed = []
    records = data.build_records(paths, time.time(), [], failed=failed)
    # Without both sources a running session looks stopped, so nothing is started.
    if failed or not os.path.isdir(paths["sessions"]):
        raise Blocked("unknown", "fleetwatch can't tell whether %s is running (%s could not be read), so "
                                 "claude was not started." % (
                                     name, "`claude agents`" if failed else "the sessions folder"))
    record = held_map(records).get(entry["sid"])
    if record is not None:
        if record["live"]:
            raise Blocked("live", "%s is still running. A second process on one transcript would "
                                  "corrupt it." % name, record)
        short = record.get("job_id") or entry["sid"]
        raise Blocked("background", "%s is a background session. Use `claude attach %s`. If it is a "
                                    "leftover record with nothing running, moving ~/.claude/jobs/%s "
                                    "aside clears it." % (name, short, short), record)
    return records


def prepare(entry, paths):
    """The gate every resume passes, right before starting claude. Returns the entry to start.

    Liveness is read fresh here, not from the list on screen: two processes on one transcript corrupt
    it, and a session can have started since the list was drawn. exec_here, open_new_window and the
    shell_line fallbacks must only ever see an entry this returned, because this is what keeps a
    folder's control characters away from a terminal. The gate does not reserve the session; go()
    holds the session's lock around it (reserve).
    """
    name = entry["name"]
    _refuse_if_held(entry, paths)
    if not entry["path"] or not SESSION_ID.fullmatch(entry["sid"]):
        raise Blocked("missing", "%s has no transcript in the projects folder or the archive." % name)
    # A transcript that cannot be stat'ed has been removed or cannot be reached: there is nothing to resume and
    # no age to judge. The `--here` wait widens the window for this from milliseconds to minutes.
    try:
        age = time.time() - os.stat(entry["path"]).st_mtime
    except OSError as exc:
        raise Blocked("missing", "%s: its transcript %s can no longer be read (%s), so claude was not started." % (
            name, data.clean(entry["path"]), data.clean(exc.strerror or exc)[:80])) from None
    if age < IN_USE_S:
        raise Blocked("recent", "%s looks in use: its transcript was written in the last minute. Try again "
                                "in a minute." % name)
    # A control byte would be acted on by a terminal when the fallback prints the line to paste, and a
    # relative path would land wherever fleetwatch happened to run, so neither is ever started.
    cwd = entry["cwd"]
    if cwd and not usable_folder(cwd):
        raise Blocked("unsafe", "%s: its recorded folder can't be used, so claude was not started. It was %s" % (
            name, data.clean(cwd)))
    if not entry["cwd"] or not os.path.isdir(entry["cwd"]):
        raise Blocked("gone", "%s: its folder no longer exists, so claude was not started. It was %s" % (
            name, data.clean(entry["cwd"] or "unknown")))
    if entry["archived"]:
        try:
            return restore_from_archive(entry, paths)
        except OSError as exc:
            raise Blocked("missing", "could not copy %s back from the archive: %s" % (
                name, data.clean(exc)[:100])) from None
    return entry


def notes_for(entry, now=None):
    """Lines worth saying as a session comes back."""
    out = []
    if entry["parked"]:
        out.append("It was parked%s." % (": " + entry["note"] if entry["note"] else ""))
    line = left_off(entry, time.time() if now is None else now)
    if line:
        out.append("Where it left off: " + line)
    if entry["persona"]:
        out.append(LOOP_NOTE % entry["persona"])
    return out


def _unpark_quietly(entry):
    # The session is back, so "finished for now" no longer holds. Its note has already been shown.
    if entry["parked"]:
        try:
            park.unpark(entry["sid"])
        except (park.ParkedError, OSError):
            pass


def open_new_window(entry):
    """(ok, window id or reason). The fleetwatch in the new window unparks at its exec: this one must not,
    or that one could no longer find a session that is listed only because it is parked."""
    return iterm.open_window(window_command(entry))


def in_hotkey_window():
    """True inside fleetwatch's own iTerm2 hotkey profile, which must stay fleetwatch: a resume there goes to a
    new window instead of turning the floating window into a session."""
    return os.environ.get("ITERM_PROFILE") == "fleetwatch"


def exec_here(entry, out=None, hold=None):
    """Become the session: chdir, then exec, so nothing is left wrapping it. Returns only on failure.
    hold is the session's lock fd from reserve, which claude inherits and holds for as long as it runs."""
    out = out or sys.stdout
    argv = claude_argv(entry["sid"])
    if shutil.which(argv[0]) is None:
        print("%s is not on PATH; run this yourself:\n  %s" % (argv[0], shell_line(entry)), file=out)
        return 1
    print("Resuming %s in %s" % (data.clean(entry["name"]), data.clean(entry["cwd"])), file=out)
    for line in notes_for(entry):
        print(line, file=out)
    out.flush()
    try:
        os.chdir(entry["cwd"])
    except OSError as exc:
        print("could not enter the folder: %s" % data.clean(exc)[:100], file=out)
        return 1
    _unpark_quietly(entry)
    # Python starts with these ignored, and an ignored signal stays ignored across exec.
    for name in ("SIGPIPE", "SIGXFSZ"):
        signal.signal(getattr(signal, name), signal.SIG_DFL)
    if hold is not None:
        os.set_inheritable(hold, True)
    try:
        runner.execvp(argv[0], argv)
    except OSError as exc:
        print("could not start %s: %s" % (argv[0], data.clean(exc)[:100]), file=out)
        return 1


def _offer_jump(blocked, out, ask=input):
    """Offer the iTerm jump for a running session. The exit code says it was not resumed."""
    ctx = iterm.jump_context()
    record = blocked.record or {}
    tty = ctx["ttys"].get(record.get("terminal_pid") or record.get("pid"))
    if ctx["iterm"] is None or tty not in ctx["iterm"]:
        print("It is not in an iTerm2 tab fleetwatch can jump to.", file=out)
        return 3
    if not (sys.stdin.isatty() and sys.stdout.isatty()) and ask is input:
        return 3
    try:
        answer = ask("Jump to its iTerm tab? [Y/n] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print(file=out)
        return 3
    if answer in ("", "y", "yes"):
        ok, reason = iterm.jump_to_tty(tty)
        print("jumped" if ok else "could not reach iTerm2: %s" % reason, file=out)
    return 3


def _sleep(seconds):
    """The one place a retry waits; tests replace it so they never really sleep."""
    time.sleep(seconds)


def _retry_wait(entry):
    """Seconds until the transcript is IN_USE_S old plus a margin, or None when it cannot be read."""
    try:
        age = time.time() - os.stat(entry["path"]).st_mtime
    except (OSError, TypeError):
        return None
    return max(IN_USE_S + RETRY_MARGIN_S - age, 1)


def prepare_waiting(entry, paths, here, out):
    """prepare(), and with `here` wait out a `recent` refusal and prepare again.

    Every resume in this terminal waits: `--here`, which is what a restored window runs, where the session
    quit moments ago and its transcript settles on its own, and Enter on the board's Resume tab, which
    resumes in place through the same call, so a transcript written between the board's check and the
    launch is waited out too. A resume that opens a new window does not wait; its person is told at once.
    The gate runs in full on every try so the live-session check is read fresh. A transcript still being
    written after the bound means something really is writing it, so the refusal stands.
    """
    waited = 0
    for attempt in range(MAX_RETRIES + 1):
        try:
            return prepare(entry, paths)
        except Blocked as b:
            wait = _retry_wait(entry) if here and b.kind == "recent" else None
            if wait is None or attempt == MAX_RETRIES or waited + wait > MAX_WAIT_S:
                raise
            print("%s was written moments ago; waiting %d seconds, then will retry." % (
                data.clean(entry["name"]), math.ceil(wait)), file=out)
            out.flush()
            waited += wait
            _sleep(wait)


def go(entry, paths, here, out=None):
    """Run one resume from the command line. Returns the exit code."""
    out = out or sys.stdout
    hold = None
    try:
        # Taken before the gate and kept through its retries, so a second resume is refused at once
        # instead of waiting out the same transcript and passing the gate beside this one.
        hold = reserve(entry, paths)
        entry = prepare_waiting(entry, paths, here, out)
        if here:
            return exec_here(entry, out, hold)
    except KeyboardInterrupt:
        print("\nInterrupted; claude was not started.", file=out)
        return INTERRUPTED
    except Blocked as b:
        # Freed before anything that can wait on a person, such as the jump prompt: if the session's
        # claude exits meanwhile, a resume in another window must not be refused for this one.
        release(hold)
        hold = None
        print(b, file=out)
        if b.kind == "live":
            return _offer_jump(b, out)
        return 3 if b.kind in ("background", "resuming") else 1
    finally:
        release(hold)
    # The lock is free again before the window opens: the fleetwatch in it takes it, then repeats the gate.
    ok, info = open_new_window(entry)
    if not ok:
        print("could not reach iTerm2: %s\nRun this yourself:\n  %s" % (info, resume_here_line(entry)), file=out)
        return 1
    print("Opened %s in a new iTerm window (window %s), in %s" % (
        data.clean(entry["name"]), data.clean(info), data.clean(entry["cwd"])), file=out)
    for line in notes_for(entry):
        print(line, file=out)
    return 0


def build_parser():
    p = argparse.ArgumentParser(
        prog="fleetwatch resume",
        description="Find a custom-named session by name and resume it in its original folder, in a new "
                    "iTerm window. No name lists what can be resumed, newest first.")
    p.add_argument("name", nargs="*", help="part of a session name, or a session ID prefix")
    p.add_argument("--hidden", action="store_true", help="list hidden sessions")
    p.add_argument("--older-than", type=data.parse_window, metavar="AGE",
                   help="with hide, select sessions older than an age such as 30d")
    p.add_argument("--unnamed", action="store_true", help="with --older-than, include unnamed sessions")
    p.add_argument("--dry-run", action="store_true", help="with --older-than, print without hiding")
    p.add_argument("--here", action="store_true", help="resume in this terminal instead of a new window")
    p.add_argument("--command", help="override the `claude agents --json` command")
    p.add_argument("--sessions-dir")
    p.add_argument("--jobs-dir")
    p.add_argument("--status-dir")
    p.add_argument("--projects-dir")
    p.add_argument("--archive-dir")
    return p


def main(argv):
    args = build_parser().parse_args(argv)
    verb = args.name.pop(0) if args.name and args.name[0] in ("hide", "unhide") else None
    if (args.older_than is not None or args.unnamed or args.dry_run) and verb != "hide":
        build_parser().error("--older-than, --unnamed and --dry-run require hide")
    if (args.unnamed or args.dry_run) and args.older_than is None:
        build_parser().error("--unnamed and --dry-run require --older-than")
    if args.hidden and (verb or args.name):
        build_parser().error("--hidden only lists hidden sessions")
    if verb and not args.name and args.older_than is None:
        build_parser().error("%s needs a name, ID or --older-than" % verb)
    if verb and args.name and args.older_than is not None:
        build_parser().error("use names or --older-than, not both")
    paths = data.default_paths()
    for key, val in (("command", args.command), ("sessions", args.sessions_dir), ("jobs", args.jobs_dir),
                     ("status", args.status_dir), ("projects", args.projects_dir),
                     ("archive", args.archive_dir)):
        if val:
            paths[key] = val
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:  # pragma: no cover
        pass
    try:
        loaded = load(paths, write_cache=not args.dry_run)
    except park.ParkedError as exc:
        print("warning: %s" % exc, file=sys.stderr)
        loaded = Loaded(scan(paths, write_cache=not args.dry_run), read_personas(paths), {})
    warnings = []
    now = time.time()
    failed = []
    held = held_map(data.build_records(paths, now, warnings, failed=failed))
    entries = mark_held(loaded.entries(), held)
    state, warning = config.load_state()
    if warning and verb:
        print(warning, file=sys.stderr)
        return 1
    hidden = state["resume_hidden"]
    id_entries = visible_entries(mark_held(loaded.entries(include_all=True), held), hidden, True)
    for w in warnings:
        print(w, file=sys.stderr)
    if args.older_than is not None and (failed or not os.path.isdir(paths["sessions"])):
        source = "`claude agents`" if failed else "the sessions folder"
        print("liveness could not be checked (%s could not be read); no sessions were hidden" % source,
              file=sys.stderr)
        return 1
    if verb:
        all_entries = visible_entries(mark_held(loaded.entries(include_unnamed=True), held), hidden, True)
        skipped = []
        if args.older_than is not None:
            eligible = [e for e in all_entries if e["last"] and e["last"] < now - args.older_than
                        and (args.unnamed or e["source_named"]) and not e["hidden"]]
            matches = [e for e in eligible if not e["held"]]
            skipped = [e for e in eligible if e["held"]]
        else:
            matches = []
            for query in args.name:
                pool = all_entries if SID_QUERY.fullmatch(query) else [e for e in all_entries
                                                                        if e["named"] or e["parked"]]
                found = match(query, pool, id_entries)
                if len(found) != 1:
                    print(("ambiguous %r; candidates:\n%s" % (query, listing(found, now))) if found else
                          "no custom-named session matches %r" % query, file=sys.stderr)
                    return 2 if found else 1
                matches.append(found[0])
        matches = list({e["sid"]: e for e in matches}.values())
        changed = [e for e in matches if e["hidden"] != (verb == "hide")]
        if matches:
            print(listing(matches, now))
        if args.dry_run and skipped:
            print("skipped running or background sessions:")
            print(listing(skipped, now))
        count = len(changed)
        if not args.dry_run and matches:
            try:
                _hidden_ids, count = config.change_resume_hidden(
                    [e["sid"] for e in matches], verb == "hide", with_count=True)
            except (OSError, ValueError) as exc:
                print("could not update hidden sessions: %s" % data.clean(exc), file=sys.stderr)
                return 1
        noun = "session" if count == 1 else "sessions"
        if args.dry_run:
            print("would change %d %s (dry run)" % (count, noun))
        else:
            print("%d %s changed%s" % (count, noun,
                                      "; already %s" % ("hidden" if verb == "hide" else "visible")
                                      if count == 0 else ""))
        return 0
    if args.hidden:
        pool = visible_entries(mark_held(loaded.entries(include_unnamed=True), held), hidden, True)
        pool = [e for e in pool if e["hidden"]]
        print(listing(pool, now) if pool else "no hidden sessions")
        return 0
    entries = visible_entries(entries, hidden)
    query = " ".join(args.name).strip()
    if not query:
        pool = offered(entries)
        if not pool:
            print("nothing to resume: no custom-named session is parked or stopped")
            return 0
        chosen = choose(pool, sys.stdout, now)
        return go(chosen, paths, args.here) if chosen else 0
    # An explicit ID can reopen a hidden session without changing its visibility.
    if SID_QUERY.fullmatch(query):
        entries = visible_entries(mark_held(loaded.entries(include_unnamed=True), held), hidden, True)
    matches = match(query, entries, id_entries)
    if not matches:
        print("no custom-named session matches %r. `fleetwatch resume` lists them; sessions you never named "
              "are not listed." % query, file=sys.stderr)
        return 1
    if len(matches) > 1:
        if SID_QUERY.fullmatch(query) and any(e["sid"].casefold().startswith(query.casefold()) for e in matches):
            print("ambiguous %r; candidates:\n%s" % (query, listing(matches, now)), file=sys.stderr)
            return 2
        chosen = choose(matches, sys.stdout, now)
        if chosen is None:
            return 2 if not sys.stdin.isatty() else 0
        return go(chosen, paths, args.here)
    if matches[0].get("hidden"):
        print("%s is hidden in fleetwatch; resuming it." % data.clean(matches[0]["name"]))
    return go(matches[0], paths, args.here)
