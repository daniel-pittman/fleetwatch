"""`fleetwatch watch`: GitHub checks and source copies declared in a session status file.

A session lists watches in its status file (`fleetwatch write-status`, field `watches`).
GitHub kinds name one repo and use read-only `gh api` calls while the session is quiet;
source kinds name a file copy and are checked when due for every session. Results live
in one state file per session under fleetwatch's state folder. The board reads those
files without fetching. `fleetwatch watch report` and `ack` expose and clear flags.

Safety rule: the state holds item numbers, advisory ids, states, counts and times, never a title, body,
branch name, check name, login or message. That text is written by people outside the team and must not
reach the board, a prompt or a session.

Source entries in the per-session ``watches`` state map have a stable board-facing shape:
``label``, ``state``, ``changed_at``, ``fetched_at``, ``due`` (bool), and ``flag``
(new, changed, gone, blocked, needs-signin, stale, due, failed, invalid, retargeted,
collision, or null). The state contains no fetched page content or titles. Other bookkeeping
fields are private to the watch runner.
"""
import argparse
import contextlib
import fcntl
import glob
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlencode

from . import config, data, runner, settings

# kind -> the options it takes beyond kind and repo. New kinds are added here, in code, never by a session.
KINDS = {
    "external_activity": (),
    "pr_checks_failed": (),
    "pr_stale": ("days",),
    "security_advisory": (),
}
SOURCE_KEYS = ("label", "url", "every", "method", "dest", "text", "expect", "extract", "ignore",
               "index", "follow", "from", "until", "hours", "days", "rows_key", "sheet",
               "sensitive")
FORMAT = '{"kind": K, "repo": "owner/name"}'
EXAMPLE_REPO = "example-org/widget"
DEFAULT_DAYS = 3
MAX_DAYS = 60
MAX_WATCHES = 50
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")
SID = re.compile(r"[A-Za-z0-9_-]{1,100}")
SHA = re.compile(r"[0-9a-f]{40}")
GHSA = re.compile(r"GHSA(-[23456789cfghjmpqrvwx]{4}){3}")
LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")
ISSUE_URL = re.compile(r"/(?:issues|pulls)/(\d+)$")

GH_TIMEOUT_S = 30
RUN_BUDGET_S = 600         # a run stops starting lookups after this; the next run takes the rest first
UNREACHABLE_AFTER = 3      # this many lookups in a row failing to connect ends the run: GitHub is unreachable
PER_PAGE = 100
MAX_PAGES = 3              # up to 300 items per listing per run
MAX_PRS = 30               # per-PR lookups stop after the 30 newest open PRs
ACTIVE_FACTOR = 1.5        # a session is active while its status is newer than 1.5 x its cadence
DEFAULT_CADENCE_MIN = 30
LOOKBACK_S = 14 * 86400    # external_activity never looks further back than this
STALE_RUN_S = 3600         # four missed 15-minute runs: the board says the watches are not running
# gh's own words for a request that never reached GitHub; matched, never stored
NETWORK = re.compile(r"connection reset|connection refused|i/o timeout|TLS handshake|no such host|"
                     r"network is unreachable|dial tcp|unexpected EOF|context deadline exceeded", re.I)
MAX_SEEN = 2000
TEAM = {"admin", "maintain", "write"}
FAILED = {"failure", "cancelled", "timed_out", "startup_failure"}
# flag kind -> (one, many), in the order a row lists them
WHAT = {
    "issue": ("external issue", "external issues"),
    "pr": ("external PR", "external PRs"),
    "comment": ("external comment", "external comments"),
    "failed_check": ("failed check", "failed checks"),
    "stale_pr": ("stale PR", "stale PRs"),
    "dismissed": ("dismissed approval", "dismissed approvals"),
    "advisory": ("security report", "security reports"),
}
MAX_REFS = 5


class WatchError(ValueError):
    """A watches declaration that does not follow the format."""


# ---------------------------------------------------------------------------- the declaration


def valid_repo(repo):
    return isinstance(repo, str) and REPO.fullmatch(repo) is not None and repo.split("/")[1] not in (".", "..")


def validate(value):
    """The watches list as given, or WatchError with a message that teaches the format."""
    if not isinstance(value, list):
        raise WatchError("watches must be a list of %s objects" % FORMAT)
    if len(value) > MAX_WATCHES:
        raise WatchError("at most %d watches per session" % MAX_WATCHES)
    menu = ", ".join((*KINDS, "source"))
    out, seen = [], set()
    for x in value:
        if not isinstance(x, dict):
            raise WatchError("bad watch: each entry is an object, %s" % FORMAT)
        if "kind" not in x:
            raise WatchError("bad watch: no kind; each entry is %s with kind one of %s" % (FORMAT, menu))
        kind = x["kind"]
        if not isinstance(kind, str) or kind not in (*KINDS, "source"):
            raise WatchError("bad watch: kind %r is not one of %s" % (data.clean(str(kind))[:40], menu))
        allowed = ("kind",) + SOURCE_KEYS if kind == "source" else ("kind", "repo") + KINDS[kind]
        for key in sorted(set(x) - set(allowed), key=str):
            raise WatchError("bad watch: unknown key %r for %s (allowed: %s)"
                             % (data.clean(str(key))[:40], kind, ", ".join(allowed)))
        if kind == "source":
            from . import sources
            if "downloads_approved" in x:
                raise WatchError("bad watch: downloads_approved belongs in settings.toml [watch.downloads]")
            try:
                sources.validate(x)
            except ValueError as e:
                raise WatchError(str(e)) from None
            ident = (kind, x["label"].lower())
            if ident in seen:
                raise WatchError("bad watch: source label %r is listed twice" % x["label"])
            seen.add(ident)
            out.append(dict(x))
            continue
        repo = x.get("repo")
        if not valid_repo(repo):
            raise WatchError("bad watch: repo %s must be owner/name, for example %s"
                             % (data.clean(repr(repo))[:60], EXAMPLE_REPO))
        if "days" in x:
            days = x["days"]
            if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_DAYS:
                raise WatchError("bad watch: days must be a whole number of working days from 1 to %d" % MAX_DAYS)
        ident = (kind, repo.lower())
        if ident in seen:
            raise WatchError("bad watch: %s on %s is listed twice" % ident)
        seen.add(ident)
        out.append(dict(x))
    labels = {w["label"].lower() for w in out if w["kind"] == "source"}
    for w in out:
        if w["kind"] == "source" and w.get("follow") and w["label"][:92].lower() + "-follow" in labels:
            raise WatchError("bad watch: follow child label collides with another source label")
    return out


def validate_for_run(value):
    """Keep a bad source from preventing the other declared watches from running."""
    try:
        return validate(value)
    except WatchError:
        if not isinstance(value, list) or len(value) > MAX_WATCHES:
            raise
    out, seen = [], set()
    for number, item in enumerate(value, 1):
        if isinstance(item, dict) and item.get("kind") == "source":
            try:
                watch = validate([item])[0]
            except WatchError as error:
                from . import sources
                label = item.get("label")
                if not isinstance(label, str) or not sources.LABEL.fullmatch(label):
                    label = "invalid-%d" % number
                watch = {"kind": "source", "label": label, "_invalid_reason": str(error)}
        else:
            watch = validate([item])[0]
        ident = watch_key(watch).lower()
        if ident in seen:
            raise WatchError("bad watch: %s is listed twice" % ident)
        seen.add(ident)
        out.append(watch)
    return out


def watch_key(w):
    return "%s:%s" % (w["kind"], w["label"] if w["kind"] == "source" else w["repo"])


# ---------------------------------------------------------------------------- state


def state_dir():
    return os.path.join(settings.state_dir(), "watches")


def state_path(sid):
    if not isinstance(sid, str) or not SID.fullmatch(sid):
        raise WatchError("not a usable session id")
    return os.path.join(state_dir(), sid + ".json")


def empty_state(sid):
    return {"version": 1, "sessionId": sid, "session": "", "owner_state": None, "checked": None, "watches": {}}


def load_state(sid):
    try:
        doc = data.load_json(state_path(sid))
    except (OSError, ValueError):
        return empty_state(sid)
    if not isinstance(doc, dict) or not isinstance(doc.get("watches"), dict):
        return empty_state(sid)
    migrated = False
    for ws in doc["watches"].values():
        if isinstance(ws, dict) and ws.get("kind") == "source":
            migrated |= "last_key" in ws or "rows_past" in ws
            ws.pop("last_key", None)
            ws.pop("rows_past", None)
            if isinstance(ws.get("child"), dict):
                migrated |= "last_key" in ws["child"] or "rows_past" in ws["child"]
                ws["child"].pop("last_key", None)
                ws["child"].pop("rows_past", None)
    if migrated:
        save_state(doc)
    return doc


def save_state(doc):
    config.atomic_write(state_path(doc["sessionId"]), json.dumps(doc, indent=1, sort_keys=True) + "\n")


@contextlib.contextmanager
def locked(name, block=True):
    """An exclusive lock on <state>/<name>.lock; yields False when block is False and another holds it."""
    os.makedirs(state_dir(), exist_ok=True)
    with open(os.path.join(state_dir(), name + ".lock"), "w", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | (0 if block else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True


def move_state(old_sid, new_sid):
    """Give a session's watch state (flags not yet acknowledged, what was seen, check times) to the
    session id that took its status file over. Nothing moves when the old session has no state or
    the new one already has its own; the old file is then left for the watch run's cleanup.
    Returns True when the state moved. Call it after the status file naming new_sid is written:
    the run's cleanup keeps a state file only while a status file declares its session's watches."""
    src, dest = state_path(old_sid), state_path(new_sid)
    if old_sid == new_sid or not os.path.isfile(src):
        return False
    first, second = sorted((old_sid, new_sid))
    with locked(first), locked(second):
        if os.path.exists(dest):
            return False
        try:
            doc = data.load_json(src)
        except FileNotFoundError:
            return False
        if not isinstance(doc, dict):
            return False
        old_history = Path(settings.state_dir()) / "sources" / old_sid
        new_history = Path(settings.state_dir()) / "sources" / new_sid
        if new_history.exists():
            return False
        if old_history.exists():
            new_history.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(old_history), str(new_history))
        doc["sessionId"] = new_sid
        try:
            save_state(doc)
        except Exception:
            if new_history.exists():
                shutil.move(str(new_history), str(old_history))
            raise
        os.unlink(src)
    return True


def _declaring(paths):
    """Session ids whose status file declares at least one usable watch, read now."""
    out = set()
    for sf in data.read_status_files(paths["status"], []):
        sid = sf.get("sessionId")
        if not isinstance(sid, str) or not SID.fullmatch(sid):
            continue
        try:
            if validate(sf.get("watches") or []):
                out.add(sid)
        except WatchError:
            continue
    return out


def new_watch_state(w):
    if w["kind"] == "source":
        return {"kind": "source", "label": w["label"], "state": None, "changed_at": None,
                "fetched_at": None, "due": False, "flag": None, "flags": [], "hash": None}
    return {"kind": w["kind"], "repo": w["repo"], "last_checked": None, "error": None, "available": True,
            "seen": [], "flags": []}


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def gh_time(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------- the hand-off


def live_sids(sessions_dir):
    """Session ids that have a registry file whose process is alive."""
    return {g["sessionId"] for g in data.read_registry(sessions_dir)
            if isinstance(g.get("sessionId"), str) and data.pid_alive(g.get("pid"))}


def owner_state(sf, live, parked, now):
    """"active" (the session keeps its own watches), else why fleetwatch covers them: parked, stopped or quiet."""
    sid = sf.get("sessionId")
    if sid in parked:
        return "parked"
    if sid not in live:
        return "stopped"
    cadence = sf.get("cadence_min")
    if isinstance(cadence, bool) or not isinstance(cadence, (int, float)) or cadence <= 0:
        cadence = DEFAULT_CADENCE_MIN
    updated = data.to_epoch(sf.get("updated"))
    if updated is not None and now - updated <= ACTIVE_FACTOR * cadence * 60:
        return "active"
    return "quiet"


# ---------------------------------------------------------------------------- gh


class GhError(Exception):
    """A failed lookup. reason is fixed wording (an HTTP code, "timed out"); never gh's own message."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason

    @property
    def scope(self):
        """"gh": gh itself cannot run, so no lookup can; "retry": the request did not get an answer (no
        connection, a timeout, a GitHub-side failure), so the next run tries again; "watch": GitHub answered
        and refused or garbled this lookup."""
        r = self.reason
        if r in ("gh not found", "gh not logged in", "HTTP 401"):
            return "gh"
        if r in ("timed out", "network error", "HTTP 429") or r.startswith(("HTTP 5", "gh exited")):
            return "retry"
        return "watch"


class Gh:
    """Read-only `gh api` GETs, memoised for one run so kinds that share a listing fetch it once."""

    def __init__(self, command=None):
        self.argv = shlex.split(command or os.environ.get("FLEETWATCH_GH_CMD") or "gh")
        self.cache = {}

    def get(self, path, **params):
        url = path + ("?" + urlencode(params, safe=":") if params else "")
        if url in self.cache:
            return self.cache[url]
        cmd = self.argv + ["api", "--method", "GET", "-H", "Accept: application/vnd.github+json", url]
        try:
            p = runner.run(cmd, capture_output=True, text=True, timeout=GH_TIMEOUT_S, stdin=subprocess.DEVNULL)
        except (FileNotFoundError, PermissionError, NotADirectoryError):
            raise GhError("gh not found") from None
        except subprocess.TimeoutExpired:
            raise GhError("timed out") from None
        if p.returncode != 0:
            m = re.search(r"\(HTTP (\d{3})\)", p.stderr or "")
            if m:
                raise GhError("HTTP %s" % m.group(1))
            if NETWORK.search(p.stderr or ""):
                raise GhError("network error")
            # gh exits 4 when it has no login for the host
            raise GhError("gh not logged in" if p.returncode == 4 else "gh exited %d" % p.returncode)
        try:
            body = json.loads(p.stdout)
        except ValueError:
            raise GhError("bad response") from None
        self.cache[url] = body
        return body

    def list(self, path, **params):
        out = []
        for page in range(1, MAX_PAGES + 1):
            body = self.get(path, per_page=PER_PAGE, page=page, **params)
            if not isinstance(body, list):
                raise GhError("bad response")
            out += body
            if len(body) < PER_PAGE:
                break
        return out


def _bad():
    return GhError("bad response")


def _number(value):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise _bad()
    return value


def _when(value):
    t = data.to_epoch(value) if isinstance(value, str) else None
    if t is None:
        raise _bad()
    return t


def _ref_of(item):
    """The issue or PR number a comment belongs to, from its API URL."""
    url = item.get("issue_url") or item.get("pull_request_url")
    m = ISSUE_URL.search(url) if isinstance(url, str) else None
    if m is None:
        raise _bad()
    return int(m.group(1))


def is_bot(u):
    """A bot account (dependabot, the workflow bots, review apps), or a deleted user with no account."""
    if not isinstance(u, dict) or not isinstance(u.get("login"), str):
        return True
    return u.get("type") == "Bot" or u["login"].endswith("[bot]")


def _dicts(items):
    if not all(isinstance(x, dict) for x in items):
        raise _bad()
    return items


# ---------------------------------------------------------------------------- the kinds


@dataclass
class Result:
    flags: list = field(default_factory=list)
    snapshot: bool = True      # flags is everything that holds now; else new events plus the refs to clear
    clear: set = field(default_factory=set)
    available: bool = True


@dataclass
class Context:
    now: float
    since: float
    team: dict                 # (repo, login) -> bool, shared by every watch in one run


def flag(what, ref, key):
    return {"what": what, "ref": ref, "key": key}


def on_team(gh, repo, login, ctx):
    """Whether login has write access to repo (admin, maintain or write); a failed lookup raises."""
    key = (repo.lower(), login)
    if key not in ctx.team:
        if not LOGIN.fullmatch(login):
            ctx.team[key] = False
        else:
            try:
                body = gh.get("repos/%s/collaborators/%s/permission" % (repo, login))
            except GhError as e:
                # GitHub does not know the login (deleted or renamed): it cannot be on the team. Raising
                # here would hold the window on this item at every run, so it is flagged as outside.
                if e.reason != "HTTP 404":
                    raise
                body = {}
            if not isinstance(body, dict):
                raise _bad()
            ctx.team[key] = body.get("permission") in TEAM or body.get("role_name") in TEAM
    return ctx.team[key]


def external_activity(gh, repo, opts, ctx):
    """Issues, PRs and comments opened since the last check by authors without write access."""
    since = gh_time(ctx.since)
    issues = _dicts(gh.list("repos/%s/issues" % repo, state="all", since=since, sort="updated", direction="desc"))
    # newest first: a listing stops after MAX_PAGES, and what it drops should be the oldest
    comments = _dicts(gh.list("repos/%s/issues/comments" % repo, since=since, sort="updated", direction="desc"))
    last_team, last_out, closed, found = {}, {}, set(), []
    events = [(it, _number(it.get("number")), "pr" if "pull_request" in it else "issue", None) for it in issues]
    events += [(c, _ref_of(c), "comment", _number(c.get("id"))) for c in comments]
    for item, n, what, cid in events:
        if what != "comment" and item.get("state") == "closed":
            closed.add(n)
        created = _when(item.get("created_at"))
        if created < ctx.since or is_bot(item.get("user")):
            continue
        if on_team(gh, repo, item["user"]["login"], ctx):
            last_team[n] = max(last_team.get(n, 0), created)
            continue
        last_out[n] = max(last_out.get(n, 0), created)
        found.append(flag(what, n, "comment:%d" % cid if cid else "%s:%d" % (what, n)))
    # An item is answered once it is closed or someone on the team spoke after the last outside word.
    clear = closed | {n for n, t in last_team.items() if t >= last_out.get(n, 0)}
    return Result([f for f in found if f["ref"] not in clear], snapshot=False, clear=clear)


def _repo_info(gh, repo):
    info = gh.get("repos/%s" % repo)
    if not isinstance(info, dict) or not isinstance(info.get("default_branch"), str):
        raise _bad()
    return info


def _open_pulls(gh, repo):
    return _dicts(gh.list("repos/%s/pulls" % repo, state="open"))[:MAX_PRS]


def _sha(value):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise _bad()
    return value


def _failed_runs(gh, repo, sha):
    body = gh.get("repos/%s/commits/%s/check-runs" % (repo, sha), per_page=PER_PAGE)
    runs = body.get("check_runs") if isinstance(body, dict) else None
    if not isinstance(runs, list):
        raise _bad()
    return sum(1 for r in runs if isinstance(r, dict) and r.get("conclusion") in FAILED)


def pr_checks_failed(gh, repo, opts, ctx):
    """A failed, canceled or timed-out check run on an open PR's head or the default branch's latest commit.
    Drafts are skipped: their checks are the author's work in progress, and a gated review workflow
    fails review-gate on every draft push by design."""
    branch = _repo_info(gh, repo)["default_branch"]
    found = []
    for p in _open_pulls(gh, repo):
        if p.get("draft"):
            continue
        n, sha = _number(p.get("number")), _sha((p.get("head") or {}).get("sha"))
        if _failed_runs(gh, repo, sha):
            found.append(flag("failed_check", n, "check:%d@%s" % (n, sha)))
    head = gh.get("repos/%s/commits" % repo, sha=branch, per_page=1)
    if not isinstance(head, list) or not head or not isinstance(head[0], dict):
        raise _bad()
    sha = _sha(head[0].get("sha"))
    if _failed_runs(gh, repo, sha):
        found.append(flag("failed_check", None, "check:default@%s" % sha))
    return Result(found)


def working_days(start, end):
    """Monday-to-Friday days after start's date, up to and including end's date, in the local zone."""
    a = datetime.fromtimestamp(start, data.LOCAL_TZ).date()
    b = datetime.fromtimestamp(end, data.LOCAL_TZ).date()
    days = (b - a).days
    if days <= 0:
        return 0
    weeks, rest = divmod(days, 7)
    return weeks * 5 + sum(1 for i in range(1, rest + 1) if (a.weekday() + i) % 7 < 5)


def pr_stale(gh, repo, opts, ctx):
    """An open PR with no push, review or comment from a person for `days` working days, or a dismissed
    approval with no approval since. Drafts are never stale."""
    days = opts.get("days", DEFAULT_DAYS)
    # wide enough to hold `days` working days across weekends and a holiday or two
    since = gh_time(ctx.now - (2 * days + 4) * 86400)
    talk = {}
    for path in ("repos/%s/issues/comments", "repos/%s/pulls/comments"):
        for c in _dicts(gh.list(path % repo, since=since, sort="updated", direction="desc")):
            if not is_bot(c.get("user")):
                n = _ref_of(c)
                talk[n] = max(talk.get(n, 0), _when(c.get("created_at")))
    found = []
    for p in _open_pulls(gh, repo):
        n = _number(p.get("number"))
        reviews = _dicts(gh.list("repos/%s/pulls/%d/reviews" % (repo, n)))
        stamped = [(r, _when(r.get("submitted_at"))) for r in reviews if r.get("submitted_at")]
        approved = [t for r, t in stamped if r.get("state") == "APPROVED"]
        dismissed = [(t, _number(r.get("id"))) for r, t in stamped if r.get("state") == "DISMISSED"]
        if dismissed:
            t, rid = max(dismissed)
            if not any(a > t for a in approved):
                found.append(flag("dismissed", n, "dismissed:%d@%d" % (n, rid)))
        if p.get("draft"):
            continue
        times = [_when(p.get("created_at")), talk.get(n, 0)]
        times += [t for r, t in stamped if not is_bot(r.get("user"))]
        for c in _dicts(gh.list("repos/%s/pulls/%d/commits" % (repo, n))):
            when = ((c.get("commit") or {}).get("committer") or {}).get("date")
            if when:
                times.append(_when(when))
        last = max(times)
        if working_days(last, ctx.now) >= days:
            found.append(flag("stale_pr", n, "stale:%d@%d" % (n, int(last))))
    return Result(found)


def security_advisory(gh, repo, opts, ctx):
    """A repository security advisory in draft or a private vulnerability report waiting in triage. Only an
    admin of the repo can list those; for anyone else the watch is not available rather than quiet."""
    perms = _repo_info(gh, repo).get("permissions")
    if not isinstance(perms, dict) or perms.get("admin") is not True:
        return Result(available=False)
    try:
        # this listing pages by cursor, not by page number: one page of 100 is the budget
        body = gh.get("repos/%s/security-advisories" % repo, per_page=PER_PAGE)
    except GhError as e:
        if e.reason in ("HTTP 403", "HTTP 404"):
            return Result(available=False)
        raise
    if not isinstance(body, list):
        raise _bad()
    found = []
    for a in _dicts(body):
        ghsa = a.get("ghsa_id")
        if a.get("state") in ("triage", "draft") and isinstance(ghsa, str) and GHSA.fullmatch(ghsa):
            found.append(flag("advisory", ghsa, "advisory:" + ghsa))
    return Result(found)


CHECKS = {"external_activity": external_activity, "pr_checks_failed": pr_checks_failed,
          "pr_stale": pr_stale, "security_advisory": security_advisory}


# ---------------------------------------------------------------------------- a run


def merge(ws, result, now):
    """Fold a successful check into a watch's state: dedupe against what was already raised, clear what no
    longer holds."""
    ws.update(error=None, last_checked=iso(now))
    ws.pop("retrying", None)
    ws.pop("failing_since", None)
    if not result.available:
        ws["available"] = False
        return 0
    ws["available"] = True
    old, seen = ws.get("flags") or [], ws.get("seen") or []
    if result.snapshot:
        holds = {f["key"] for f in result.flags}
        keep = [f for f in old if f["key"] in holds]
        # a condition that stopped holding is forgotten, so it is raised again if it comes back
        seen = [k for k in seen if k in holds]
    else:
        keep = [f for f in old if f["ref"] not in result.clear]
    known = set(seen) | {f["key"] for f in keep}
    new = []
    for f in result.flags:
        if f["key"] not in known:
            known.add(f["key"])
            new.append(f)
    ws["flags"] = keep + new
    ws["seen"] = (seen + [f["key"] for f in new])[-MAX_SEEN:]
    return len(new)


def evaluate(gh, w, ws, sf, now, team):
    """(Result, None) or (None, GhError) for one watch."""
    last = data.to_epoch(ws.get("last_checked")) or 0
    # the session covered its own repos until it last wrote its status
    since = max(last, data.to_epoch(sf.get("updated")) or 0, now - LOOKBACK_S)
    try:
        return CHECKS[w["kind"]](gh, w["repo"], w, Context(now, since, team)), None
    except GhError as e:
        return None, e


def _status_files(paths, out):
    warnings = []
    files = [sf for sf in data.read_status_files(paths["status"], warnings)
             if isinstance(sf.get("sessionId"), str) and SID.fullmatch(sf["sessionId"])]
    for w in warnings:
        print(w, file=out)
    return files


def _parked(parked_path, out):
    from . import park
    try:
        return set(park.load(parked_path))
    except park.ParkedError as e:
        print("warning: %s; parked sessions count as stopped" % e, file=out)
        return set()


def run_path():
    return os.path.join(state_dir(), "run.json")


def load_run():
    """The last run's record, or None before the first run."""
    try:
        doc = data.load_json(run_path())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _save_run(doc):
    config.atomic_write(run_path(), json.dumps(doc, indent=1, sort_keys=True) + "\n")


def _say(out, text):
    # the scheduled run's output is a file; flush each line so the log shows a run that is still going
    print(text, file=out, flush=True)


def _local(ts):
    return datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def run(paths=None, now=None, out=None, parked_path=None, gh=None, clock=time.time,
        now_labels=None, caller_sid=None, fetcher=None, indexer=None):
    """Check GitHub first, then fetch sources without holding a session lock."""
    from . import sources
    paths = paths or data.default_paths()
    out = out or sys.stdout
    with locked("run", block=False) as got:
        if not got:
            _say(out, "another watch run is in progress")
            return 0
        t0 = clock()
        now = t0 if now is None else now
        scheduled = now_labels is None
        prev = load_run() or {}
        record = {"version": 1, "started": iso(now), "ended": None,
                  "last_ended": prev.get("ended") or prev.get("last_ended"),
                  "outcome": prev.get("outcome"), "reason": prev.get("reason"), "since": prev.get("since")}
        if scheduled:
            _save_run(record)
        _say(out, "watch run started %s" % _local(now))
        live, parked = live_sids(paths["sessions"]), _parked(parked_path, out)
        gh, team, declared = gh or Gh(), {}, set()
        sessions = []
        for sf in _status_files(paths, out):
            try:
                wl = validate_for_run(sf.get("watches") or [])
            except WatchError as e:
                _say(out, "%s: watches ignored, %s" % (data.clean(sf.get("session", "")).strip(), e))
                continue
            if wl:
                declared.add(sf["sessionId"])
                sessions.append((sf, wl, load_state(sf["sessionId"])))
        sessions.sort(key=lambda t: data.to_epoch(t[2].get("checked")) or 0)
        outcome, reason, misses, done, left, source_left = "ok", None, 0, 0, 0, 0
        # GitHub gets the existing budget before any source can use time.
        if scheduled:
            for sf, wl, before_doc in sessions:
                sid, name = sf["sessionId"], data.clean(sf["session"]).strip()
                who = owner_state(sf, live, parked, now)
                if who == "active" and not any(w["kind"] == "source" for w in wl):
                    _say(out, "%s: active, its watches are its own" % name)
                results, complete = {}, True
                for w in wl:
                    if w["kind"] == "source" or who == "active":
                        continue
                    if outcome != "ok" or clock() - t0 > RUN_BUDGET_S:
                        if outcome == "ok":
                            outcome = "budget"
                        complete = False
                        left += 1
                        continue
                    result, error = evaluate(gh, w, before_doc["watches"].get(watch_key(w)) or {}, sf, now, team)
                    results[watch_key(w)] = (result, error)
                    done += 1
                    if error is None or error.scope == "watch":
                        misses = 0
                    elif error.scope == "gh":
                        outcome, reason = "gh", error.reason
                    else:
                        misses += 1
                        if misses >= UNREACHABLE_AFTER:
                            outcome, reason = "unreachable", error.reason
                with locked(sid):
                    doc = load_state(sid)
                    doc.update(session=name, owner_state=who)
                    if complete:
                        doc["checked"] = iso(now)
                    doc["watches"] = {watch_key(w): doc["watches"].get(watch_key(w)) or new_watch_state(w)
                                      for w in wl}
                    for key, (result, error) in results.items():
                        ws = doc["watches"][key]
                        if error is None:
                            n_new = merge(ws, result, now)
                            state = "not available" if not ws["available"] else "%d open, %d new" % (len(ws["flags"]), n_new)
                            _say(out, "%s · %s · %s" % (name, key, state))
                        elif error.scope == "gh":
                            continue
                        elif error.scope == "watch":
                            ws["error"] = "lookup failed (%s)" % error.reason
                            _say(out, "%s · %s · watch error: %s" % (name, key, ws["error"]))
                        else:
                            ws["retrying"] = "lookup failed (%s)" % error.reason
                            ws.setdefault("failing_since", iso(now))
                            _say(out, "%s · %s · no answer, will retry: %s" % (name, key, ws["retrying"]))
                    save_state(doc)
        source_start = clock()
        for sf, wl, _before_doc in sessions:
            sid, name = sf["sessionId"], data.clean(sf["session"]).strip()
            if not scheduled and sid != caller_sid:
                continue
            who = owner_state(sf, live, parked, now)
            ready = []
            for w in wl:
                if w["kind"] != "source" or not scheduled and now_labels and w["label"] not in now_labels:
                    continue
                key = watch_key(w)
                if clock() - source_start > 300:
                    source_left += 1
                    continue
                try:
                    if w.get("_invalid_reason"):
                        raise ValueError(w["_invalid_reason"])
                    sources.validate(w, sid, name)
                except Exception as e:
                    with locked(sid):
                        doc = load_state(sid)
                        ws = doc["watches"].get(key) or new_watch_state(w)
                        ws.update(state="invalid", flag="invalid", reason=str(e),
                                  retry_at=iso(now + min(sources.interval(w), 3600)))
                        doc["watches"][key] = ws
                        doc.update(session=name, owner_state=who)
                        save_state(doc)
                    _say(out, "%s · %s · invalid" % (name, key))
                    done += 1
                    continue
                before = load_state(sid)["watches"].get(key) or new_watch_state(w)
                if not sources.due(w, before, now, force=not scheduled):
                    continue
                payload = None
                source_error = None
                link = None
                if w.get("method", "curl") != "browser":
                    try:
                        payload = sources.fetch(w, fetcher)
                        if w.get("follow") and payload[0] == 200:
                            link = sources.follow_candidate(w, payload[1])
                    except Exception as e:
                        source_error = str(e) or "fetch failed"
                        payload = (0, b"")
                ready.append({"w": w, "key": key, "before": before, "payload": payload,
                              "source_error": source_error, "link": link,
                              "child_payload": None, "child_reason": None, "collision": None})
            # Resolve every due follow target for this session before fetching or writing any child
            # so a shared URL across children aborts all of them instead of writing the first one.
            by_target = {}
            for entry in ready:
                if entry["link"]:
                    ident = sources._link_identity(entry["link"])
                    by_target.setdefault(ident, []).append(entry)
            for ident, group in by_target.items():
                if len(group) >= 2:
                    for entry in group:
                        entry["collision"] = (len(group), ident)
            for entry in ready:
                w, link = entry["w"], entry["link"]
                if not link or entry["collision"] or sources.is_retargeted(entry["before"], link):
                    continue
                child_w = sources.child_watch(dict(w, _follow_host=sources.urlparse(w["url"]).netloc), link)
                try:
                    entry["child_payload"] = sources.fetch(child_w, fetcher)
                except sources.RedirectedOffHost:
                    entry["child_payload"] = (403, b"")
                    entry["child_reason"] = "redirected off host"
                except Exception as e:
                    entry["child_payload"] = (0, b"")
                    entry["child_reason"] = str(e) or "fetch failed"
            for entry in ready:
                w, key, before = entry["w"], entry["key"], entry["before"]
                payload, source_error = entry["payload"], entry["source_error"]
                child_outcome = None
                with locked(sid):
                    doc = load_state(sid)
                    ws = doc["watches"].get(key) or new_watch_state(w)
                    if (data.to_epoch(ws.get("fetched_at")) or 0) > (data.to_epoch(before.get("fetched_at")) or 0):
                        continue
                    if w.get("method", "curl") == "browser":
                        ws.setdefault("due_since", iso(now))
                        ws["due"] = True
                        due_age = now - (data.to_epoch(ws.get("due_since")) or now)
                        ws["overdue"] = due_age >= 2 * sources.interval(w)
                        stale = due_age >= 4 * sources.interval(w)
                        ws["state"] = "stale" if stale else "due"
                        ws["flag"] = ws["state"]
                        state = ws["state"]
                    else:
                        status, raw = payload or (0, b"")
                        try:
                            state = sources.process(w, ws, sid, now, raw=raw, status=status,
                                                    indexer=indexer, session_name=name)
                            if source_error:
                                ws["reason"] = source_error
                            if state in ("new", "changed", "unchanged") and w.get("follow"):
                                child_outcome = sources.follow(
                                    w, ws, sid, now, indexer=indexer, session_name=name,
                                    page=raw, child_payload=entry["child_payload"],
                                    child_reason=entry["child_reason"],
                                    collision=entry["collision"], skip_fetch=True)
                        except Exception as e:
                            state = "invalid"
                            ws.update(state=state, flag=state, reason=str(e),
                                      retry_at=iso(now + min(sources.interval(w), 3600)))
                            if isinstance(ws.get("child"), dict):
                                ws["child"].pop("retarget_pending", None)
                    doc["watches"][key] = ws
                    doc.update(session=name, owner_state=who)
                    save_state(doc)
                done += 1
                detail = state + (" (follow: %s)" % child_outcome if child_outcome else "")
                _say(out, "%s · %s · %s" % (name, key, detail))
        if scheduled:
            for path in sorted(glob.glob(os.path.join(glob.escape(state_dir()), "*.json"))):
                sid = os.path.basename(path)[:-5]
                if sid not in declared and SID.fullmatch(sid) and path != run_path():
                    with locked(sid):
                        doc = load_state(sid)
                        if doc["watches"] and sid not in _declaring(paths):
                            doc.update(watches={}, checked=iso(now))
                            save_state(doc)
            ended = now + (clock() - t0)
            problem = outcome in ("gh", "unreachable")
            same = problem and prev.get("outcome") == outcome and prev.get("since")
            record.update(ended=iso(ended), outcome=outcome, reason=reason, checked=done, left=left,
                          source_left=source_left,
                          since=(prev["since"] if same else iso(now)) if problem else None)
            _save_run(record)
        else:
            ended = now + (clock() - t0)
        tail = {"ok": "", "budget": "; stopped at the time limit, %d left for the next run" % left,
                "gh": "; stopped, gh cannot run (%s)" % reason,
                "unreachable": "; stopped, GitHub unreachable (%s), %d left" % (reason, left)}[outcome]
        if source_left:
            tail += "; %d sources left for the next run" % source_left
        _say(out, "watch run ended %s: %s checked%s" % (
            _local(ended), data.plural(done, "watch", "watches"), tail))
    return 0


# ---------------------------------------------------------------------------- reading the state


def _ref_text(ref):
    return "default branch" if ref is None else "#%d" % ref if isinstance(ref, int) else str(ref)


def summary(flags):
    """["2 external issues (#12, #15)", ...] in the fixed order of WHAT. Numbers and ids only."""
    out = []
    for what, (one, many) in WHAT.items():
        mine = [f for f in flags if f.get("what") == what]
        if not mine:
            continue
        refs = []
        for f in mine:
            if f.get("ref") not in refs:
                refs.append(f.get("ref"))
        refs.sort(key=lambda r: (r is not None, isinstance(r, str), r if r is not None else 0))
        shown = ", ".join(_ref_text(r) for r in refs[:MAX_REFS]) + (", …" if len(refs) > MAX_REFS else "")
        out.append("%d %s (%s)" % (len(mine), one if len(mine) == 1 else many, shown))
    return out


def _safe_flags(ws):
    """Only flags whose fields have the stored shape: a hand-edited file cannot put text on the board."""
    good = []
    for f in ws.get("flags") or []:
        if not isinstance(f, dict) or f.get("what") not in WHAT:
            continue
        ref = f.get("ref")
        if ref is None or (isinstance(ref, int) and not isinstance(ref, bool)) or (
                isinstance(ref, str) and GHSA.fullmatch(ref)):
            good.append(f)
    return good


ERROR_TEXT = re.compile(r"lookup failed \((HTTP \d{3}|timed out|network error|gh not found|gh not logged in|"
                        r"bad response|gh exited \d+)\)")
REASON_TEXT = re.compile(r"HTTP \d{3}|timed out|network error|gh not found|gh not logged in|gh exited \d+")


@dataclass
class BoardRow:
    key: str
    sid: str
    owner: str
    owner_state: str
    repo: str = None           # None on a row about a session's run or the whole run
    parts: list = field(default_factory=list)
    error: str = None
    kind: str = None
    checked: float = None


def _read_states(now):
    """(sid, owner, owner state, checked, stale text or None, {repo: [watch state]}) per state file with
    watches, from the stored fields that pass their shape checks. Reads only."""
    for path in sorted(glob.glob(os.path.join(glob.escape(state_dir()), "*.json"))):
        try:
            doc = data.load_json(path)
        except (OSError, ValueError):
            continue
        sid = doc.get("sessionId") if isinstance(doc, dict) else None
        wmap = doc.get("watches") if isinstance(doc, dict) else None
        if not isinstance(sid, str) or not SID.fullmatch(sid) or not isinstance(wmap, dict) or not wmap:
            continue
        owner = data.clean(doc.get("session") or sid).strip()[:80]
        who = doc.get("owner_state") if doc.get("owner_state") in ("stopped", "quiet", "parked", "active") else "stopped"
        checked = data.to_epoch(doc.get("checked"))
        stale = None
        if checked is None or now - checked > STALE_RUN_S:
            age = "yet" if checked is None else "for %s" % data.human(now - checked)
            stale = "not checked %s; is the schedule running? see fleetwatch watch schedule status" % age
        by_repo = {}
        for ws in wmap.values():
            if isinstance(ws, dict) and ws.get("kind") in KINDS and valid_repo(ws.get("repo")):
                by_repo.setdefault(ws["repo"], []).append(ws)
        yield sid, owner, who, checked, stale, {r: by_repo[r] for r in sorted(by_repo, key=str.casefold)}


def _error_of(ws):
    err = ws.get("error")
    if not err:
        return None
    if not (isinstance(err, str) and ERROR_TEXT.fullmatch(err)):
        return "lookup failed"
    # a lookup with no answer is kept under "retrying"; one under "error" is from an older run, not news
    return None if GhError(err[len("lookup failed ("):-1]).scope == "retry" else err


RUN_KEY = "watch-run"


def run_problem(now):
    """(text, since) when the watch runs as a whole are failing: gh cannot run, GitHub did not answer, or no
    run has finished for STALE_RUN_S. None when they are fine or there is no run record yet. One problem
    is one row, never a row per watch or per session."""
    rec = load_run()
    if rec is None:
        return None
    reason = rec.get("reason") if isinstance(rec.get("reason"), str) and REASON_TEXT.fullmatch(rec["reason"]) \
        else "no answer"
    since = data.to_epoch(rec.get("since"))
    if rec.get("outcome") == "gh":
        return "watches cannot run: %s; check gh auth status" % reason, since
    if rec.get("outcome") == "unreachable":
        at = " for %s" % data.human(now - since) if since is not None else ""
        return "watches could not reach GitHub (%s)%s; retrying every 15 minutes" % (reason, at), since
    ended = data.to_epoch(rec.get("ended") or rec.get("last_ended"))
    started = data.to_epoch(rec.get("started"))
    last = ended if ended is not None else started
    if last is not None and now - last > STALE_RUN_S:
        return ("not checked for %s; is the schedule running? see fleetwatch watch schedule status"
                % data.human(now - last)), last
    return None


def _lasting_retry(ws, now):
    """A watch whose lookups have had no answer for STALE_RUN_S while the other lookups worked."""
    since = data.to_epoch(ws.get("failing_since"))
    if since is None or now - since < STALE_RUN_S:
        return None
    err = ws.get("retrying")
    return err if isinstance(err, str) and ERROR_TEXT.fullmatch(err) else "lookup failed"


def _problems(now):
    """(run problem or None, [(sid, owner, who, checked, stale, by_repo)]) with the per-session stale text
    dropped while the whole run has a problem, since that one row already says it."""
    problem = run_problem(now)
    states = list(_read_states(now))
    if problem:
        states = [(sid, owner, who, checked, None, by_repo) for sid, owner, who, checked, _s, by_repo in states]
    return problem, states


def board_rows(now=None):
    """The Watches section's rows from the state files: one for a problem with the runs themselves, one per
    session and repo with something flagged, one per watch GitHub refused, one per watch with no answer for
    an hour while the rest worked, and one per session whose watches have not run for an hour. Reads only."""
    now = time.time() if now is None else now
    problem, states = _problems(now)
    rows = []
    if problem:
        rows.append(BoardRow(RUN_KEY, "", "Watch runs", "run", error=problem[0], checked=None))
    for sid, owner, who, checked, stale, by_repo in states:
        if stale:
            rows.append(BoardRow("watch-stale:" + sid, sid, owner, who, error=stale, checked=checked))
        for repo, ws_list in by_repo.items():
            flagged = [f for ws in ws_list for f in _safe_flags(ws)]
            if flagged:
                rows.append(BoardRow("watch:%s:%s" % (sid, repo), sid, owner, who, repo, summary(flagged),
                                     checked=checked))
            for ws in sorted(ws_list, key=lambda w: w["kind"]):
                err = _error_of(ws) or (None if problem else _lasting_retry(ws, now))
                if err:
                    rows.append(BoardRow("watch-err:%s:%s:%s" % (sid, repo, ws["kind"]), sid, owner, who, repo,
                                         error=err, kind=ws["kind"], checked=checked))
    from . import source_flags
    return rows + source_flags.board_rows(now)


def flags(paths=None, now=None):
    """(key, owner name, text) for the desktop notifier: one per owner, repo and kind of flag, one per watch
    in error, one per session whose watches have stalled, and one for a problem with the runs themselves
    (owner "", key RUN_KEY...) once GitHub has been unreachable for STALE_RUN_S, at once when gh cannot run.
    The key holds the session id, repo, kind and the numbers, so a new number is a new key and an unchanged
    flag keeps its key. The text is counts and numbers only. paths is accepted for the notifier's
    interface; the state folder comes from settings."""
    now = time.time() if now is None else now
    problem, states = _problems(now)
    out = []
    if problem:
        text, since = problem
        if not text.startswith("watches could not reach") or (since is not None and now - since >= STALE_RUN_S):
            out.append(("%s:%s" % (RUN_KEY, text.split(" (")[0].split(";")[0]), "", text))
    for sid, owner, _who, _checked, stale, by_repo in states:
        if stale:
            out.append(("watch-stale:%s" % sid, owner, "watch error: " + stale))
        for repo, ws_list in by_repo.items():
            short = repo.split("/", 1)[1]
            flagged = [f for ws in ws_list for f in _safe_flags(ws)]
            for what in WHAT:
                mine = [f for f in flagged if f["what"] == what]
                if mine:
                    refs = sorted({_ref_text(f["ref"]) for f in mine})
                    out.append(("watch:%s:%s:%s:%s" % (sid, repo, what, ",".join(refs)), owner,
                                "%s: %s" % (short, summary(mine)[0])))
            for ws in sorted(ws_list, key=lambda w: w["kind"]):
                err = _error_of(ws) or (None if problem else _lasting_retry(ws, now))
                if err:
                    out.append(("watch-err:%s:%s:%s" % (sid, repo, ws["kind"]), owner,
                                "%s: watch error: %s" % (short, err)))
    return out


def print_report(sid, out, now=None, paths=None):
    """What `fleetwatch watch report` prints for one session: each watch, its flags, errors and last check."""
    now = time.time() if now is None else now
    doc = load_state(sid)
    if not doc["watches"]:
        print("no watch has run for this session yet; fleetwatch runs them while the session is away "
              "(fleetwatch watch schedule status)", file=out)
        return 0
    total = 0
    declared = {}
    for sf in _status_files(paths or data.default_paths(), io.StringIO()):
        if sf["sessionId"] == sid:
            try:
                declared = {watch_key(w): w for w in validate(sf.get("watches") or [])}
            except WatchError:
                pass
            break
    for key in sorted(doc["watches"], key=str.casefold):
        ws = doc["watches"][key]
        if isinstance(ws, dict) and ws.get("kind") == "source":
            w = declared.get(key)
            if not w:
                continue
            label = w["label"]
            flag = ws.get("flag")
            if ws.get("state") == "needs-signin":
                print("blocked: needs sign-in; ask the owner to sign in, then run fleetwatch watch store %s --resume" % label, file=out)
                total += 1
            elif flag == "stale":
                print("%s: stale; browser source has not been stored after four intervals" % label, file=out)
                total += 1
            elif flag == "due" or ws.get("due"):
                from . import sources
                if not sources.download_approved(w):
                    print("export needs the owner's approval in settings.toml [watch.downloads]: %s" % label, file=out)
                else:
                    print("due to fetch: %s (%s)%s: open it in the browser, save the page or export the file, "
                          "then run: fleetwatch watch store %s <file>" % (
                              label, w["url"], " (overdue)" if ws.get("overdue") else "", label), file=out)
                total += 1
            for event in ws.get("events") or []:
                if not isinstance(event, dict) or event.get("state") not in ("new", "changed") or \
                        data.to_epoch(event.get("time")) is None:
                    continue
                count = event.get("rows_new")
                detail = ("; %d new rows since the last fetch" % count
                          if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else "")
                command = "" if w.get("sensitive") else "; fleetwatch watch history %s --diff" % label
                print("%s: %s at %s%s%s" % (label, event["state"], iso(data.to_epoch(event["time"])),
                                               detail, command), file=out)
                total += 1
            child = ws.get("child") or {}
            if w.get("follow") and isinstance(child, dict):
                child_label = label[:92] + "-follow"
                if child.get("state") == "needs-signin":
                    print("blocked: needs sign-in; ask the owner to sign in, then run "
                          "fleetwatch watch store %s --resume" % child_label, file=out)
                    total += 1
                elif child.get("due"):
                    from . import sources
                    try:
                        sources.validate(w, sid, doc.get("session"))
                        link = sources.follow_candidate(w, Path(w["dest"]).read_bytes())
                        child_w = sources.child_watch(w, link) if link else None
                    except (ValueError, OSError):
                        child_w = None
                    if child_w is None or not sources.download_approved(child_w):
                        print("export needs the owner's approval in settings.toml [watch.downloads]: %s" % child_label, file=out)
                    else:
                        print("due to fetch: %s (linked from %s): open the linked file in the browser, "
                              "save or export it, then run: fleetwatch watch store %s <file>" % (
                                  child_label, w["url"], child_label), file=out)
                    total += 1
            for event in child.get("events") or []:
                if not isinstance(event, dict) or event.get("state") not in ("new", "changed") or \
                        data.to_epoch(event.get("time")) is None:
                    continue
                print("%s: %s at %s; fleetwatch watch history %s --diff" % (
                    label[:92] + "-follow", event["state"], iso(data.to_epoch(event["time"])),
                    label[:92] + "-follow"), file=out)
                total += 1
            if w.get("follow") and child.get("flag") in ("gone", "blocked", "failed", "invalid", "index_pending",
                                                         "retargeted", "collision"):
                print("%s: %s%s" % (child_label, child["flag"],
                                     "; %s" % child.get("reason") if child.get("reason") else ""), file=out)
                total += 1
            if ws.get("link_changed"):
                print("%s: now links to a different file" % label, file=out)
                total += 1
            if ws.get("index_pending"):
                print("%s: single-file index refresh pending" % label, file=out)
                total += 1
            if flag in ("new", "changed") and not ws.get("events"):
                print("%s: %s; fleetwatch watch history %s --diff" % (label, flag, label), file=out)
                total += 1
            elif flag in ("gone", "blocked", "failed", "invalid"):
                print("%s: %s%s" % (label, flag, "; gone at source, needs a new URL" if flag == "gone"
                                          else "; %s" % ws.get("reason") if ws.get("reason") else ""), file=out)
                total += 1
            continue
        if not isinstance(ws, dict) or ws.get("kind") not in KINDS or not valid_repo(ws.get("repo")):
            continue
        flags = _safe_flags(ws)
        total += len(flags)
        checked = data.to_epoch(ws.get("last_checked"))
        bits = [ws["repo"], ws["kind"]]
        if ws.get("error"):
            err = ws["error"] if isinstance(ws["error"], str) and ERROR_TEXT.fullmatch(ws["error"]) else "lookup failed"
            bits.append("watch error: " + err)
        if ws.get("available") is False:
            bits.append("not available (needs admin on the repo)")
        bits += summary(flags) or ([] if ws.get("error") or ws.get("available") is False else ["nothing new"])
        bits.append("checked %s ago" % data.human(now - checked) if checked else "not checked yet")
        print(" · ".join(bits), file=out)
    if total:
        print("Clear them once handled: fleetwatch watch ack [REPO] [--kind KIND]", file=out)
    else:
        print("nothing flagged", file=out)
    return 0


def _accept_retarget(child, browser=False):
    if not isinstance(child, dict):
        return 0
    if child.get("flag") != "retargeted" and not child.get("pending_target_url"):
        return 0
    pending = child.pop("pending_target_url", None)
    if pending:
        child["accepted_target_url"] = pending
        if browser:
            child.pop("retarget_pending", None)
            child.update(state="due", flag="due", due=True)
            child.pop("reason", None)
            return 1
        child["retarget_pending"] = True
    if child.get("flag") == "retargeted":
        child["flag"] = None
    if child.get("state") == "retargeted":
        child["state"] = "accepted"
    child.pop("reason", None)
    return 1


def ack(sid, repo=None, kind=None, paths=None):
    """Clear the session's flags, optionally for one repo and kind. They stay seen, so they do not return."""
    cleared = 0
    declared = {}
    for sf in _status_files(paths or data.default_paths(), io.StringIO()):
        if sf["sessionId"] == sid:
            try:
                declared = {watch_key(w): w for w in validate(sf.get("watches") or [])}
            except WatchError:
                pass
            break
    with locked(sid):
        doc = load_state(sid)
        for key, ws in doc["watches"].items():
            child_only = (ws.get("kind") == "source" and repo and isinstance(ws.get("label"), str)
                          and repo.lower() == (ws["label"][:92] + "-follow").lower())
            if repo and not child_only and (ws.get("label") if ws.get("kind") == "source"
                                            else ws.get("repo", "")).lower() != repo.lower():
                continue
            if kind and ws.get("kind") != kind:
                continue
            w = declared.get(key)
            if child_only:
                child = ws.get("child")
                if isinstance(child, dict):
                    cleared += len(child.get("events") or [])
                    child["events"] = []
                    if child.get("flag") in ("new", "changed"):
                        child["flag"] = None
                    browser = w.get("method") == "browser" if w is not None else child.get("method") == "browser"
                    cleared += _accept_retarget(child, browser=browser)
                continue
            cleared += len(ws.get("flags") or [])
            ws["flags"] = []
            if ws.get("kind") == "source":
                cleared += len(ws.get("events") or [])
                if ws.get("flag") in ("new", "changed"):
                    ws["flag"] = None
                ws["events"] = []
                ws.pop("link_changed", None)
                if isinstance(ws.get("child"), dict):
                    cleared += len(ws["child"].get("events") or [])
                    ws["child"]["events"] = []
                    if ws["child"].get("flag") in ("new", "changed"):
                        ws["child"]["flag"] = None
                    browser = w.get("method") == "browser" if w is not None else ws["child"].get("method") == "browser"
                    cleared += _accept_retarget(ws["child"], browser=browser)
        if cleared:
            save_state(doc)
    return cleared


# ---------------------------------------------------------------------------- the command line


def build_parser():
    p = argparse.ArgumentParser(
        prog="fleetwatch watch",
        description="GitHub and source watches declared in a session status file (`watches`). "
                    "run: check GitHub for quiet sessions and fetch due sources for every session. "
                    "run --now [LABEL...]: fetch this session's sources now. "
                    "store LABEL FILE: validate a browser copy. store LABEL --needs-signin: pause prompts; "
                    "--resume: allow them again. history LABEL [--show VERSION] [--diff [A] [B]]: "
                    "read stored versions. report: this session's flags. ack: clear flags.")
    p.add_argument("verb", choices=("run", "report", "ack", "schedule", "store", "history"))
    p.add_argument("rest", nargs="*", help="run --now: source labels; ack: optional owner/name or source label")
    p.add_argument("--kind", help="ack: only this kind")
    p.add_argument("--now", action="store_true", help="run: fetch this session's sources immediately")
    p.add_argument("--needs-signin", action="store_true")
    p.add_argument("--resume", action="store_true")
    p.add_argument("--show")
    p.add_argument("--diff", nargs="*", metavar="VERSION")
    p.add_argument("--sessions-dir")
    p.add_argument("--status-dir")
    return p


def main(argv, out=None, err=None, ppids=None, start_pid=None):
    out, err = out or sys.stdout, err or sys.stderr
    if argv[:1] == ["schedule"]:
        from . import schedule
        return schedule.main(argv[1:], out, schedule.WATCH)
    try:
        args = build_parser().parse_intermixed_args(argv)
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else 2
    paths = dict(data.default_paths())
    for key, val in (("sessions", args.sessions_dir), ("status", args.status_dir)):
        if val:
            paths[key] = val
    if args.verb in ("store", "history"):
        from . import sources, write_status
        cmd = args.verb
        if not args.rest or len(args.rest) > (2 if cmd == "store" else 1):
            print("fleetwatch watch %s: give a source label%s" %
                  (cmd, " and optional file" if cmd == "store" else ""), file=err)
            return 2
        label = args.rest[0]
        try:
            name, sid = write_status.find_session(
                paths["sessions"], data.Ancestry(paths.get("ps")) if ppids is None else ppids,
                os.getpid() if start_pid is None else start_pid)
            if cmd == "history":
                return sources.history(sid, label, args.show, args.diff, out, paths)
            sf = next((sf for sf in _status_files(paths, io.StringIO()) if sf["sessionId"] == sid), None)
            if sf is None:
                raise ValueError("no status file for this session")
            declared = [w for w in validate(sf.get("watches") or []) if w["kind"] == "source"]
            parent = next((w for w in declared if w.get("follow") and
                           sources.child_watch(w)["label"] == label), None)
            child = not any(w["label"] == label for w in declared) and parent is not None
            if child:
                sources.validate(parent, sid, name)
                link = sources.follow_candidate(parent, Path(parent["dest"]).read_bytes())
                if not link:
                    raise ValueError("linked source URL is unavailable")
                w = sources.child_watch(parent, link)
            else:
                w = next((w for w in declared if w["label"] == label), None)
            if w is None:
                raise ValueError("unknown source label %s for this session" % label)
            sources.validate(w, sid, name)
            file = args.rest[1] if len(args.rest) > 1 else None
            if cmd == "store" and not (file or args.needs_signin or args.resume):
                raise ValueError("give a file to store")
            if file and (args.needs_signin or args.resume):
                raise ValueError("--needs-signin and --resume take no file")
            if args.needs_signin and args.resume:
                raise ValueError("choose --needs-signin or --resume")
            if (args.needs_signin or args.resume) and w.get("method") != "browser":
                raise ValueError("sign-in controls apply to browser sources")
            if file and w.get("method") == "browser" and not sources.download_approved(w):
                raise ValueError("export needs the owner's approval in settings.toml [watch.downloads]")
            raw = Path(file).read_bytes() if file else None
            child_payload = None
            child_reason = None
            if raw is not None and w.get("follow") and w.get("method", "curl") != "browser":
                link = sources.follow_candidate(w, raw)
                prior_ws = load_state(sid)["watches"].get(watch_key(w))
                if link and not sources.is_retargeted(prior_ws, link):
                    child_w = sources.child_watch(dict(w, _follow_host=sources.urlparse(w["url"]).netloc), link)
                    try:
                        child_payload = sources.fetch(child_w)
                    except sources.RedirectedOffHost:
                        child_payload, child_reason = (403, b""), "redirected off host"
                    except Exception as e:
                        child_payload, child_reason = (0, b""), str(e) or "fetch failed"
            with locked(sid):
                doc = load_state(sid)
                key = watch_key(parent if child else w)
                parent_state = doc["watches"].get(key) or new_watch_state(parent if child else w)
                ws = (parent_state.get("child") or new_watch_state(w)) if child else parent_state
                if args.needs_signin:
                    ws.update(state="needs-signin", flag="needs-signin", due=False)
                    state = "needs-signin"
                elif args.resume:
                    ws.update(state="due", flag="due", due=True, due_since=iso(time.time()))
                    state = "due"
                else:
                    if child:
                        if sources.is_retargeted(parent_state, link):
                            sources._flag_retargeted(parent, ws, link)
                            parent_state["child"] = ws
                            doc["watches"][key] = parent_state
                            doc.update(session=name, owner_state=doc.get("owner_state") or "stopped")
                            save_state(doc)
                            raise ValueError(ws["reason"])
                        has_target = isinstance(ws.get("target_url"), str) and bool(ws.get("target_url"))
                        has_copy = bool(ws.get("hash")) or Path(w["dest"]).is_file()
                        hold_on_change = not has_target and not sources._target_accepted(ws, link) and has_copy
                        state = sources.process(w, ws, sid, time.time(), raw=raw, session_name=name,
                                                hold_on_change=hold_on_change)
                        if state == "retargeted":
                            sources._flag_retargeted(parent, ws, link)
                            parent_state["child"] = ws
                            doc["watches"][key] = parent_state
                            doc.update(session=name, owner_state=doc.get("owner_state") or "stopped")
                            save_state(doc)
                            raise ValueError(ws["reason"])
                        if state in ("new", "changed", "unchanged"):
                            sources.record_target(parent_state, ws, link)
                    else:
                        state = sources.process(w, ws, sid, time.time(), raw=raw, session_name=name)
                        if state in ("new", "changed", "unchanged") and w.get("follow"):
                            sources.follow(w, ws, sid, time.time(), session_name=name, page=raw,
                                           child_payload=child_payload, child_reason=child_reason,
                                           skip_fetch=True)
                if child:
                    parent_state["child"] = ws
                    doc["watches"][key] = parent_state
                else:
                    doc["watches"][key] = ws
                doc.update(session=name, owner_state=doc.get("owner_state") or "stopped")
                save_state(doc)
            print("%s: %s" % (label, state), file=out)
            return 0
        except (ValueError, OSError, WatchError, write_status.StatusError) as e:
            print("fleetwatch watch %s: %s" % (cmd, e), file=err)
            return 2
    if args.verb == "run":
        if args.rest and not args.now:
            print("fleetwatch watch run: labels require --now", file=err)
            return 2
        if args.now:
            from . import write_status
            try:
                _name, sid = write_status.find_session(paths["sessions"], data.Ancestry(paths.get("ps")) if ppids is None
                                                       else ppids, os.getpid() if start_pid is None else start_pid)
            except write_status.StatusError as e:
                print("fleetwatch watch run: %s" % e, file=err)
                return e.code
            if args.rest:
                sf = next((sf for sf in _status_files(paths, out) if sf["sessionId"] == sid), None)
                try:
                    labels = {w["label"] for w in validate((sf or {}).get("watches") or [])
                              if w["kind"] == "source"}
                except WatchError as e:
                    print("fleetwatch watch run: %s" % e, file=err)
                    return 2
                missing = set(args.rest) - labels
                if missing:
                    print("fleetwatch watch run: unknown source label %s" % ", ".join(sorted(missing)), file=err)
                    return 2
            return run(paths, out=out, now_labels=set(args.rest), caller_sid=sid)
        return run(paths, out=out)
    if args.kind is not None and args.kind not in (*KINDS, "source"):
        print("fleetwatch watch: --kind must be one of %s" % ", ".join((*KINDS, "source")), file=err)
        return 2
    repo = args.rest[0] if args.rest else None
    if len(args.rest) > 1 or (repo is not None and not valid_repo(repo) and
                             not (args.verb == "ack" and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", repo))):
        print("fleetwatch watch: give at most one repo as owner/name or source label", file=err)
        return 2
    from . import write_status
    try:
        _name, sid = write_status.find_session(paths["sessions"], data.Ancestry(paths.get("ps")) if ppids is None
                                               else ppids, os.getpid() if start_pid is None else start_pid)
    except write_status.StatusError as e:
        print("fleetwatch watch %s: %s" % (args.verb, e), file=err)
        return e.code
    if args.verb == "report":
        return print_report(sid, out, paths=paths)
    n = ack(sid, repo, args.kind, paths=paths)
    print("cleared %s" % data.plural(n, "flag"), file=out)
    return 0
