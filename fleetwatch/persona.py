"""`fleetwatch persona check`: every read a persona firing makes, run at once, printing only what changed.

    fleetwatch persona check [--config FILE] [--watcher-pid N]    run the reads; print the changes
    fleetwatch persona check commit [--config FILE]               accept the last run as the baseline
    fleetwatch persona check resync --yes [--config FILE]         reset the CI run baseline, skipping the gap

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
  Runs are read page by page up to RUN_CAP and open PRs up to PR_CAP; only a read past its cap, or a board
  listing zh marks incomplete, is a failed read, since the rest would never be reported.
- After a long gap the run window can pass RUN_CAP on every check, and `commit` refuses each one. `resync
  --yes` is the way out, run on purpose by a person: it resets only the CI run baseline to now and says
  which gap went unreported. PR and board snapshots stay, so changes waiting there still print next check.
  The FAIL line does not name it, so a firing that reads FAIL lines never runs it on its own.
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
from urllib.parse import quote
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
BOARD_ISSUE = re.compile(r"^\s+#\s*(\d+)\s", re.M)
# GitHub lists at most 1,000 workflow runs for a query filtered by `created`, so more than that in the
# window cannot be read at all; RUN_PAGE is the REST maximum per page.
RUN_CAP, RUN_PAGE = 1000, 100
# gh pr list pages through GraphQL up to --limit; a list that reaches it may have been cut short.
PR_CAP = 1000
# zh's own words, at the end of its "Pipeline: <name> (<counts>...)" header, when it could not page through
# a pipeline. Issue titles print below the header, so only the header is searched.
BOARD_INCOMPLETE = "listing incomplete)"
ANSI = re.compile(r"\x1b\[[0-9;]*m")

STRINGS = ("name", "repo", "slack_scan", "slack_workspace", "slack_state_dir", "dm_scan", "watcher_pid_file",
           "watcher_hint", "zh", "board_dir", "gh", "state_dir")
LISTS = ("channels", "pipelines")
NUMBERS = {"run_window_hours": 3, "timeout_s": 60}
PATHS = ("slack_scan", "slack_state_dir", "dm_scan", "watcher_pid_file", "zh", "board_dir", "state_dir")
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
        d = self._json(self._gh("pr", "list", "--state", "open", "--limit", str(PR_CAP), "--json", PR_FIELDS))
        if not isinstance(d, list):
            raise ReadFailed("the PR list is not a list")
        return d

    def runs(self, created_from):
        """Every run created since created_from, page by page through the REST listing, as gh run list's
        field names. A listing that cannot be shown complete is a failed read: more than RUN_CAP runs (GitHub
        will not list the rest), a malformed entry, or an end (an empty page or the cap) with fewer runs
        than the latest total_count."""
        query = "created=%s&per_page=%d" % (quote(">=" + created_from, safe=""), RUN_PAGE)
        out, seen, page = [], set(), 1
        while True:
            d = self._json(shlex.split(self.cfg["gh"]) + [
                "api", "--method", "GET", "repos/%s/actions/runs?%s&page=%d" % (self.cfg["repo"], query, page)])
            if not isinstance(d, dict) or not isinstance(d.get("workflow_runs"), list) \
                    or not isinstance(d.get("total_count"), int):
                raise ReadFailed("the run listing has an unexpected shape")
            total = d["total_count"]
            if total > RUN_CAP:
                raise ReadFailed("%d runs since %s, more than the %d GitHub lists"
                                 % (total, created_from, RUN_CAP))
            batch = d["workflow_runs"]
            for r in batch:
                if not isinstance(r, dict) or not isinstance(r.get("id"), int):
                    raise ReadFailed("a run in the listing has an unexpected shape")
                # A run that starts mid-listing pushes the others down a page, so ids can repeat.
                if r["id"] in seen:
                    continue
                seen.add(r["id"])
                out.append({"databaseId": r["id"], "workflowName": r.get("name"),
                            "headBranch": r.get("head_branch"), "event": r.get("event"),
                            "status": r.get("status"), "conclusion": r.get("conclusion")})
            if len(out) >= total:
                return out
            if not batch or page * RUN_PAGE >= RUN_CAP:
                raise ReadFailed("read %d of the %d runs since %s before the listing ended"
                                 % (len(out), total, created_from))
            page += 1

    def board(self, pipeline):
        text = self._run(shlex.split(self.cfg["zh"]) + ["pipeline", pipeline, "--no-urls"],
                         cwd=self.cfg["board_dir"])
        if _board_incomplete(text):
            raise ReadFailed("zh says the listing is incomplete")
        return sorted({int(n) for n in BOARD_ISSUE.findall(text)})


def _board_incomplete(text):
    """True when zh's header line, the first starting "Pipeline:" before any issue line, says so."""
    for line in text.split("\n"):
        line = ANSI.sub("", line).strip()
        if line.startswith("Pipeline:"):
            return line.endswith(BOARD_INCOMPLETE)
        if line.startswith("#"):
            return False
    return False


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
            if key == ("prs",) and len(got[key]) >= PR_CAP:
                raise ReadFailed("reached the cap of %d open PRs, so some may be missing" % PR_CAP)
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
        if not isinstance(new, list) or not all(isinstance(m, dict) for m in new):
            fails.append("slack scan %s (unexpected shape)" % ch)
            continue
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
            keys = [_run_key(r) for r in runs]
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
    # Every field above can carry outside text (Slack, DMs, PR reviews, run names). A firing splits this
    # output into lines and acts on ACK lines, so no field may hold a character splitlines() breaks on.
    lines = [data.one_line(x) for x in lines]
    return Result(lines, pending, FAILED if fails else (CHANGES if changes else QUIET))


def _run_key(r):
    return "%s:%s:%s" % (r["databaseId"], r["status"], r["conclusion"])


def _pr_snapshot(prs):
    heads, reviews = {}, {}
    for p in prs:
        n = str(int(p["number"]))
        heads[n] = str(p["headRefOid"])[:8]
        reviews[n] = {"decision": p.get("reviewDecision") or "",
                      "latest": sorted("%s:%s" % (_login(r), r["state"]) for r in p.get("latestReviews") or []),
                      "comments": len(p.get("comments") or [])}
    return heads, reviews


def _login(review):
    """The reviewer's login; GitHub gives a deleted account's review a null author and shows it as ghost."""
    return (review.get("author") or {}).get("login") or "ghost"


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


def cmd_resync(cfg, yes, out, err, reads=None, now=None):
    """Reset only the CI run baseline to now, on purpose, and say which gap went unreported. Only the run
    list is read; PR, board and every other snapshot stay as the last commit left them, so changes waiting
    there print on the next check. Refused without --yes, and when the run list read fails."""
    if not yes:
        print("fleetwatch persona check: resync reports none of the CI runs since the baseline; run "
              "`fleetwatch persona check resync --yes` to skip them", file=err)
        return FAILED
    if not cfg.get("repo"):
        print("fleetwatch persona check: no repo configured, so there is no run baseline to reset", file=err)
        return FAILED
    base_p = os.path.join(cfg["state_dir"], "baseline.json")
    pend_p = os.path.join(cfg["state_dir"], "pending.json")
    try:
        base = _load(base_p) if os.path.exists(base_p) else {}
    except (OSError, ValueError) as exc:
        print("FAIL baseline %s unreadable (%s)" % (base_p, data.clean(exc)[:80]), file=out)
        return FAILED
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    runs_from = (now - timedelta(hours=cfg["run_window_hours"])).strftime(STAMP)
    try:
        keys = [_run_key(r) for r in (reads or CommandReads(cfg)).runs(runs_from)]
    except ReadFailed as exc:
        print(data.one_line("FAIL run list (%s)" % exc), file=out)
        print("resync refused: a read failed, so the baseline is unchanged", file=out)
        return FAILED
    old = base.get("checked_at")
    base.update(checked_at=now.strftime(STAMP), runs_seen=keys)
    atomic_write(base_p, json.dumps(base, indent=1) + "\n")
    if os.path.exists(pend_p):
        os.unlink(pend_p)
    print(data.one_line("RESYNC run baseline %s; CI runs since %s were not reported"
                        % (base["checked_at"], old or "no baseline")), file=out)
    print("RESYNC recorded %s; PR, board, Slack and DM changes are kept and show on the next check"
          % data.plural(len(keys), "run", "runs"), file=out)
    return 0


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
    p.add_argument("action", nargs="?", choices=["commit", "resync"],
                   help="commit: accept the last run as the baseline; resync: reset the CI run baseline to "
                        "now, skipping the runs in the gap unreported (for a check stuck failing after a long "
                        "gap; needs --yes)")
    p.add_argument("--yes", action="store_true", help="confirm a resync")
    p.add_argument("--config", help="the persona's TOML config (default %s)" % default_config())
    p.add_argument("--watcher-pid", type=int, help="the watcher's pid (overrides watcher_pid_file)")
    return p


def main(argv, out=None, err=None):
    out, err = out or sys.stdout, err or sys.stderr
    if argv[:1] != ["check"]:
        print("usage: fleetwatch persona check [commit | resync --yes] [--config FILE] [--watcher-pid N]", file=err)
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
        if args.action == "resync":
            return cmd_resync(cfg, args.yes, out, err)
        return cmd_check(cfg, args.watcher_pid, out)
    except OSError as exc:
        print("fleetwatch persona check: %s" % data.clean(exc)[:120], file=err)
        return FAILED
