"""`fleetwatch persona check`: every read a persona firing makes, run at once, printing only what changed.

    fleetwatch persona check [--config FILE] [--watcher-pid N]    run the reads; print the changes
    fleetwatch persona check commit [--config FILE]               accept the last run as the baseline

The reads, all in parallel: each watched Slack channel (a scan, never an ack), the DM scan command, the
watcher process, the open PRs (head, review decision, latest review per reviewer, comment count), CI runs
since the last check, and the board pipelines.

Safety rules a firing relies on:
- Exit 0 quiet, 10 changes, 2 a read failed. A failed read prints `FAIL <read>`, so a broken scan is
  never counted as quiet. A bad config or a refused commit also exits 2.
- A run writes `pending.json`; `commit` promotes it to `baseline.json` only after the firing handled
  what was printed, and refuses a run with a failed read. A firing cut off mid-way sees the same changes
  again next time.
- It never moves a Slack read mark. It prints `ACK <channel> --ts <latest>`; the persona acks after
  handling the messages.
- CI runs are listed from `run_window_hours` before the baseline, because a run that started before one
  check can finish after it; `runs_seen` (id:status:conclusion) keeps an unchanged run from repeating.
  A PR or run list that fills its limit may be cut short, so it is a failed read.
- Skipped runs started by comments, issues and review events are dropped: the review workflow's own
  triggers produce them on every comment.
- It writes only `pending.json` and `baseline.json` in its state folder: reads are held in memory, so
  there is no scratch folder to clean up.

Every outside read goes through `CommandReads`, one method per read, so tests hand `check` a fake.
"""
import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from . import data, settings
from .config import atomic_write

QUIET, CHANGES, FAILED = 0, 10, 2
STAMP = "%Y-%m-%dT%H:%M:%SZ"
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
NOISE_EVENTS = ("issues", "issue_comment", "pull_request_review", "pull_request_review_comment")
PR_FIELDS = "number,headRefOid,author,isDraft,reviewDecision,latestReviews,comments"
RUN_FIELDS = "databaseId,workflowName,headBranch,event,status,conclusion"
BOARD_ISSUE = re.compile(r"^\s+#\s*(\d+)\s", re.M)
# A PR or run list that comes back this long may have been cut short, so it counts as a failed read.
LIST_LIMIT = 200

STRINGS = ("name", "repo", "slack_scan", "slack_workspace", "slack_state_dir", "dm_scan", "watcher_pid_file",
           "watcher_hint", "zh", "board_dir", "gh", "state_dir")
LISTS = ("channels", "pipelines")
NUMBERS = {"run_window_hours": 3, "timeout_s": 60}
PATHS = ("slack_scan", "slack_state_dir", "watcher_pid_file", "zh", "board_dir", "state_dir")
KEYS = STRINGS + LISTS + tuple(NUMBERS)


class ConfigError(Exception):
    pass


class ReadFailed(Exception):
    pass


def default_config():
    return os.path.join(settings.config_dir(), "persona.toml")


def validate_config(raw, where):
    """The config with defaults filled in and paths expanded; ConfigError names the first problem."""
    if not isinstance(raw, dict):
        raise ConfigError("%s: not a table of settings" % where)
    unknown = sorted(set(raw) - set(KEYS))
    if unknown:
        raise ConfigError("%s: unknown key(s) %s (allowed: %s)"
                          % (where, ", ".join(data.clean(k) for k in unknown), ", ".join(KEYS)))
    c = {}
    for k in STRINGS:
        if k in raw:
            if not isinstance(raw[k], str) or not raw[k].strip():
                raise ConfigError("%s: %s must be a non-empty string" % (where, k))
            c[k] = raw[k].strip()
    for k in LISTS:
        v = raw.get(k, [])
        if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
            raise ConfigError("%s: %s must be a list of non-empty strings" % (where, k))
        c[k] = [x.strip() for x in v]
    for k, default in NUMBERS.items():
        v = raw.get(k, default)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
            raise ConfigError("%s: %s must be a positive number" % (where, k))
        c[k] = v
    if not NAME.match(c.get("name", "")):
        raise ConfigError("%s: name is required: letters, digits, - and _ (it names the state files)" % where)
    if "repo" in c and not REPO.match(c["repo"]):
        raise ConfigError("%s: repo must be owner/name" % where)
    if c["channels"]:
        missing = [k for k in ("slack_scan", "slack_workspace", "slack_state_dir") if k not in c]
        if missing:
            raise ConfigError("%s: channels need %s" % (where, ", ".join(missing)))
    if c["pipelines"] and "board_dir" not in c:
        raise ConfigError("%s: pipelines need board_dir (the repo folder the board command runs in)" % where)
    for k in PATHS:
        if k in c:
            c[k] = os.path.expanduser(c[k])
    c.setdefault("zh", "zh")
    c.setdefault("gh", os.environ.get("FLEETWATCH_GH_CMD") or "gh")
    c.setdefault("state_dir", os.path.join(settings.state_dir(), "persona", c["name"]))
    return c


def load_config(path):
    try:
        with open(path, "rb") as fh:
            raw = tomllib.load(fh)
    except FileNotFoundError:
        raise ConfigError("no persona config at %s (pass --config)" % path) from None
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError("%s: %s" % (path, data.clean(exc)[:120])) from None
    return validate_config(raw, path)


class CommandReads:
    """The outside reads, each one command with a timeout. A read that cannot be trusted raises ReadFailed."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.timeout = cfg["timeout_s"]

    def _run(self, argv, cwd=None):
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=self.timeout, cwd=cwd,
                               stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            raise ReadFailed("timed out after %ss" % self.timeout) from None
        except OSError as exc:
            raise ReadFailed(data.clean(exc)[:80]) from None
        if p.returncode != 0:
            first = (p.stderr or "").strip().splitlines()[:1]
            raise ReadFailed("exit %d%s" % (p.returncode, ": " + data.clean(first[0])[:80] if first else ""))
        return p.stdout

    def _json(self, argv, cwd=None):
        try:
            return json.loads(self._run(argv, cwd))
        except ValueError:
            raise ReadFailed("output is not JSON") from None

    def slack(self, channel):
        c = self.cfg
        state = os.path.join(c["slack_state_dir"], "%s-%s.json" % (c["name"], channel))
        d = self._json(shlex.split(c["slack_scan"]) + ["scan", "-w", c["slack_workspace"], "-c", channel,
                                                       "--state", state])
        if not isinstance(d, dict) or d.get("ok") is not True:
            raise ReadFailed("the scan did not report ok")
        return d

    def dms(self):
        """One line per DM with news. The output carries other people's words, so failure is decided only
        out of band: the scan's exit status, or a status line that parses as a JSON object with "ok": false
        at its top level (a message's text sits inside that object, never at its top level)."""
        text = self._run(shlex.split(self.cfg["dm_scan"]))
        out = []
        for line in text.split("\n"):
            line = line.strip()
            if not line:
                continue
            status = _json_object(line)
            if status is not None and status.get("ok") is False:
                raise ReadFailed("the DM scan reported a failure: %s"
                                 % data.clean(str(status.get("error") or "no reason given"))[:80])
            if status is not None and set(status) == {"dm_scan"}:
                continue
            out.append(line)
        return out

    def _gh(self, *args):
        return shlex.split(self.cfg["gh"]) + ["-R", self.cfg["repo"]] + list(args)

    def prs(self):
        d = self._json(self._gh("pr", "list", "--state", "open", "--limit", str(LIST_LIMIT), "--json", PR_FIELDS))
        if not isinstance(d, list):
            raise ReadFailed("the PR list is not a list")
        return d

    def runs(self, created_from):
        d = self._json(self._gh("run", "list", "--created", ">=" + created_from, "--limit", str(LIST_LIMIT),
                                "--json", RUN_FIELDS))
        if not isinstance(d, list):
            raise ReadFailed("the run list is not a list")
        return d

    def board(self, pipeline):
        text = self._run(shlex.split(self.cfg["zh"]) + ["pipeline", pipeline, "--no-urls"],
                         cwd=self.cfg["board_dir"])
        return sorted({int(n) for n in BOARD_ISSUE.findall(text)})


def _json_object(line):
    """The line as a JSON object, or None when it is not one."""
    try:
        d = json.loads(line)
    except ValueError:
        return None
    return d if isinstance(d, dict) else None


def _parse_stamp(s):
    try:
        return datetime.strptime(s, STAMP).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _watcher(cfg, pid):
    """A change line when the watcher is not running, else None. No pid file configured and no pid: None."""
    hint = (": " + cfg["watcher_hint"]) if cfg.get("watcher_hint") else ""
    if pid is None and cfg.get("watcher_pid_file"):
        try:
            with open(cfg["watcher_pid_file"], encoding="utf-8") as fh:
                pid = int(fh.read().strip())
        except (OSError, ValueError):
            return "WATCHER no pid in %s: not running%s" % (cfg["watcher_pid_file"], hint)
    if pid is None:
        return None
    return None if data.pid_alive(pid) else "WATCHER %d is not running%s" % (pid, hint)


class Result:
    def __init__(self, lines, pending, code):
        self.lines, self.pending, self.code = lines, pending, code


def check(cfg, reads, base, now, watcher_pid=None):
    """Run every configured read against reads (CommandReads or a fake) and compare with base."""
    since = base.get("checked_at") or ""
    since_t = _parse_stamp(since)
    window = timedelta(hours=cfg["run_window_hours"])
    runs_from = ((since_t or now) - window).strftime(STAMP)
    jobs = {}
    with ThreadPoolExecutor(max_workers=12) as pool:
        for ch in cfg["channels"]:
            jobs[("slack", ch)] = pool.submit(reads.slack, ch)
        if cfg.get("dm_scan"):
            jobs[("dms",)] = pool.submit(reads.dms)
        if cfg.get("repo"):
            jobs[("prs",)] = pool.submit(reads.prs)
            jobs[("runs",)] = pool.submit(reads.runs, runs_from)
        for p in cfg["pipelines"]:
            jobs[("board", p)] = pool.submit(reads.board, p)
        watcher = _watcher(cfg, watcher_pid)
    got = {}
    for key, fut in jobs.items():
        try:
            got[key] = fut.result()
            if key in (("prs",), ("runs",)) and len(got[key]) >= LIST_LIMIT:
                raise ReadFailed("returned its full limit of %d, so some may be missing" % LIST_LIMIT)
        except ReadFailed as exc:
            got[key] = exc
        except Exception as exc:   # a read that broke in an unexpected way is still a failed read
            got[key] = ReadFailed(data.clean(exc)[:80])
    fails, changes = [], []

    def failed(key, label):
        if isinstance(got.get(key), ReadFailed):
            fails.append("%s (%s)" % (label, got[key]))
            return True
        return False

    for ch in cfg["channels"]:
        if failed(("slack", ch), "slack scan %s" % ch):
            continue
        d = got[("slack", ch)]
        new = d.get("new") or []
        for m in new:
            text = data.clean(str(m.get("text") or "")).replace("\n", " ")[:160]
            changes.append("SLACK %s ts=%s thread=%s user=%s %s"
                           % (ch, m.get("ts"), m.get("thread_ts"), m.get("user"), text))
        if new:
            changes.append("ACK %s --ts %s" % (ch, d.get("latest_ts")))

    if ("dms",) in jobs and not failed(("dms",), "dm scan"):
        for line in got[("dms",)]:
            changes.append("DM %s" % data.clean(line)[:300])

    if watcher:
        changes.append(watcher)

    heads, reviews = base.get("pr_heads", {}), base.get("pr_reviews", {})
    if ("prs",) in jobs and not failed(("prs",), "open PR list"):
        try:
            heads, reviews = _pr_snapshot(got[("prs",)])
        except (KeyError, TypeError, AttributeError):
            fails.append("open PR list (unexpected shape)")
            heads, reviews = base.get("pr_heads", {}), base.get("pr_reviews", {})
        else:
            changes.extend(_pr_changes(base, heads, reviews))

    runs_seen = base.get("runs_seen", [])
    if ("runs",) in jobs and not failed(("runs",), "run list"):
        try:
            runs = got[("runs",)]
            keys = ["%s:%s:%s" % (r["databaseId"], r["status"], r["conclusion"]) for r in runs]
        except (KeyError, TypeError):
            fails.append("run list (unexpected shape)")
        else:
            if since_t is None:
                changes.append("RUNS first run: %s recorded as the baseline, none reported"
                               % data.plural(len(runs), "run", "runs"))
            else:
                seen = set(runs_seen)
                for r, key in zip(runs, keys):
                    if key in seen:
                        continue
                    concl = r["conclusion"] or r["status"]
                    if r["event"] in NOISE_EVENTS and concl == "skipped":
                        continue
                    changes.append("RUN %s %s %s %s %s" % (r["databaseId"], data.clean(str(r["workflowName"])),
                                                         data.clean(str(r["headBranch"])), r["event"], concl))
            runs_seen = keys

    board = dict(base.get("board", {}))
    for p in cfg["pipelines"]:
        if failed(("board", p), "board %s" % p):
            continue
        now_in = got[("board", p)]
        old = set(base.get("board", {}).get(p, []))
        for n in sorted(set(now_in) - old):
            changes.append("BOARD #%d entered %s" % (n, p))
        for n in sorted(old - set(now_in)):
            changes.append("BOARD #%d left %s" % (n, p))
        board[p] = now_in

    pending = {"checked_at": now.astimezone(timezone.utc).strftime(STAMP), "ok": not fails, "pr_heads": heads,
               "pr_reviews": reviews, "board": board, "runs_seen": runs_seen}
    lines = ["FAIL %s" % f for f in fails] + changes
    if not lines:
        shown = " ".join("#%s %s" % (n, h) for n, h in sorted(heads.items(), key=lambda x: int(x[0])))
        lines = ["QUIET since %s (heads %s)" % (since or "first run", shown)]
    return Result(lines, pending, FAILED if fails else (CHANGES if changes else QUIET))


def _pr_snapshot(prs):
    heads, reviews = {}, {}
    for p in prs:
        n = str(int(p["number"]))
        heads[n] = str(p["headRefOid"])[:8]
        reviews[n] = {"decision": p.get("reviewDecision") or "",
                      "latest": sorted("%s:%s" % (r["author"]["login"], r["state"])
                                       for r in p.get("latestReviews") or []),
                      "comments": len(p.get("comments") or [])}
    return heads, reviews


def _pr_changes(base, heads, reviews):
    """An approval, a changes-requested or a comment can arrive with no push, so reviews count as well as heads."""
    out = []
    old, old_rev = base.get("pr_heads", {}), base.get("pr_reviews", {})
    for n, h in sorted(heads.items(), key=lambda x: int(x[0])):
        if n not in old:
            out.append("PR #%s NEW head %s review=%s" % (n, h, reviews[n]["decision"]))
            continue
        if old[n] != h:
            out.append("PR #%s PUSH %s -> %s" % (n, old[n], h))
        if n not in old_rev:
            continue
        o, r = old_rev[n], reviews[n]
        if o.get("decision", "") != r["decision"]:
            out.append("PR #%s REVIEW DECISION %s -> %s" % (n, o.get("decision") or "-", r["decision"] or "-"))
        for item in sorted(set(r["latest"]) - set(o.get("latest", []))):
            out.append("PR #%s REVIEW %s" % (n, data.clean(item)))
        if r["comments"] > o.get("comments", 0):
            out.append("PR #%s COMMENTS +%d" % (n, r["comments"] - o.get("comments", 0)))
    for n in sorted(set(old) - set(heads), key=int):
        out.append("PR #%s CLOSED or merged (was %s)" % (n, old[n]))
    return out


def _load(path):
    with open(path, encoding="utf-8") as fh:
        d = json.load(fh)
    if not isinstance(d, dict):
        raise ValueError("not an object")
    return d


def cmd_check(cfg, watcher_pid, out, reads=None, now=None):
    base_p = os.path.join(cfg["state_dir"], "baseline.json")
    pend_p = os.path.join(cfg["state_dir"], "pending.json")
    try:
        base = _load(base_p) if os.path.exists(base_p) else {}
    except (OSError, ValueError) as exc:
        print("FAIL baseline %s unreadable (%s)" % (base_p, data.clean(exc)[:80]), file=out)
        return FAILED
    res = check(cfg, reads or CommandReads(cfg), base, now or datetime.now(timezone.utc), watcher_pid)
    atomic_write(pend_p, json.dumps(res.pending, indent=1) + "\n")
    for line in res.lines:
        print(line, file=out)
    return res.code


def cmd_commit(cfg, out, err):
    base_p = os.path.join(cfg["state_dir"], "baseline.json")
    pend_p = os.path.join(cfg["state_dir"], "pending.json")
    if not os.path.exists(pend_p):
        print("fleetwatch persona check: no pending run to commit; run the check first", file=err)
        return FAILED
    try:
        pending = _load(pend_p)
    except (OSError, ValueError) as exc:
        print("fleetwatch persona check: pending run unreadable (%s); run the check again"
              % data.clean(exc)[:80], file=err)
        return FAILED
    if pending.get("ok") is not True:
        print("fleetwatch persona check: the last run had a failed read; run the check again before "
              "committing", file=err)
        return FAILED
    os.replace(pend_p, base_p)
    print("committed baseline %s" % pending.get("checked_at"), file=out)
    return 0


def build_parser():
    p = argparse.ArgumentParser(
        prog="fleetwatch persona check",
        description="Every read a persona firing makes, run at once, printing only what changed since the "
                    "committed baseline. Exit 0 quiet, 10 changes, 2 a failed read. `commit` accepts the "
                    "last run once the firing has handled it. It never moves a Slack read mark.")
    p.add_argument("action", nargs="?", choices=["commit"], help="accept the last run as the baseline")
    p.add_argument("--config", help="the persona's TOML config (default %s)" % default_config())
    p.add_argument("--watcher-pid", type=int, help="the watcher's pid (overrides watcher_pid_file)")
    return p


def main(argv, out=None, err=None):
    out, err = out or sys.stdout, err or sys.stderr
    if argv[:1] != ["check"]:
        print("usage: fleetwatch persona check [commit] [--config FILE] [--watcher-pid N]", file=err)
        return FAILED
    args = build_parser().parse_args(argv[1:])
    try:
        cfg = load_config(os.path.expanduser(args.config) if args.config else default_config())
    except ConfigError as exc:
        print("fleetwatch persona check: %s" % exc, file=err)
        return FAILED
    try:
        if args.action == "commit":
            return cmd_commit(cfg, out, err)
        return cmd_check(cfg, args.watcher_pid, out)
    except OSError as exc:
        print("fleetwatch persona check: %s" % data.clean(exc)[:120], file=err)
        return FAILED
