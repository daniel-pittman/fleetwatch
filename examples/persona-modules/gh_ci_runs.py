#!/usr/bin/env python3
"""Workflow runs of OWNER/REPO, read through `gh api` (REST) only.

Item `run-<id>`; key `status:conclusion`. Extend --hours (default 24) to FLEETWATCH_SINCE minus 3 hours,
up to 30 days. Use --hours if since is missing, invalid or out of range, or the extended window exceeds
the item limit. A `window` item names the span skipped by the cap or fallback and leaves room for up to
499 run items. Fail if the --hours window holds over 500 runs or the listing is incomplete.
The REST query uses an open-ended `created` date-time range (`YYYY-MM-DDTHH:MM:SSZ..*`).
"""
import argparse
import datetime
import json
import os
import re
import sys
import urllib.parse
from gh_retry import get as gh_request

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
MAX_RUNS = 500
PER_PAGE = 100
FMT = "%Y-%m-%dT%H:%M:%SZ"


def die(msg):
    print(msg.strip().splitlines()[0][:200] if msg.strip() else "failed", file=sys.stderr)
    sys.exit(2)


def gh_get(path):
    try:
        p, timed_out = gh_request(path)
    except FileNotFoundError:
        die("gh not found on PATH")
    if timed_out:
        die("gh api timed out: " + path)
    if p.returncode != 0:
        die("gh api failed (exit %d): %s %s" % (p.returncode, path, p.stderr.strip()[:100]))
    try:
        return json.loads(p.stdout)
    except ValueError:
        die("gh api returned invalid JSON: " + path)


def read_runs(repo, start, limit):
    created = urllib.parse.quote(start.strftime(FMT) + "..*", safe="")
    runs, seen, total, page = [], set(), None, 1
    while True:
        body = gh_get("repos/%s/actions/runs?created=%s&per_page=%d&page=%d" % (repo, created, PER_PAGE, page))
        if not isinstance(body, dict) or not isinstance(body.get("workflow_runs"), list) \
                or not isinstance(body.get("total_count"), int):
            die("unexpected response shape: actions/runs")
        total = body["total_count"]
        if total > limit:
            return None
        for run in body["workflow_runs"]:
            if not isinstance(run, dict) or type(run.get("id")) is not int:
                die("malformed workflow run entry")
            if run["id"] not in seen:
                seen.add(run["id"])
                runs.append(run)
        if len(runs) > limit:
            return None
        if not body["workflow_runs"] or len(runs) >= total or len(body["workflow_runs"]) < PER_PAGE:
            break
        page += 1
    if len(runs) < total:
        die("read %d of %d runs" % (len(runs), total))
    return runs


def main(argv):
    ap = argparse.ArgumentParser(prog="gh_ci_runs.py")
    ap.add_argument("repo")
    ap.add_argument("--hours", type=int, default=24)
    ap.add_argument("--skip-skipped", action="store_true")
    args = ap.parse_args(argv)
    parts = args.repo.split("/")
    if not REPO_RE.match(args.repo) or "." in parts or ".." in parts or not 1 <= args.hours <= 720:
        print("usage: gh_ci_runs.py OWNER/REPO [--hours 1-720] [--skip-skipped]", file=sys.stderr)
        return 2
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    hours_start = now - datetime.timedelta(hours=args.hours)
    cap = now - datetime.timedelta(days=30)
    since = os.environ.get("FLEETWATCH_SINCE", "")
    try:
        since_start = datetime.datetime.strptime(since, FMT).replace(tzinfo=datetime.timezone.utc) - datetime.timedelta(hours=3)
    except (ValueError, OverflowError):
        since_start = hours_start
    lookback = min(hours_start, since_start)
    start = max(lookback, cap)
    unread_start = lookback if lookback < cap else None
    runs = None
    if start < hours_start:
        runs = read_runs(args.repo, start, MAX_RUNS - int(unread_start is not None))
        if runs is None:
            unread_start, start = lookback, hours_start
    if runs is None:
        runs = read_runs(args.repo, hours_start, MAX_RUNS)
        if runs is None:
            die("more than %d runs in the window" % MAX_RUNS)
    items = []
    for r in runs:
        if not isinstance(r, dict) or not isinstance(r.get("id"), int) or not isinstance(r.get("status"), str):
            die("malformed workflow run entry")
        if args.skip_skipped and r.get("conclusion") == "skipped":
            continue
        status, conclusion = r["status"], r.get("conclusion") or ""
        summary = "run %d of %s on %s (%s): %s, %s: %s" % (
            r["id"], r.get("name", ""), r.get("head_branch", ""), r.get("event", ""), status,
            conclusion or "no conclusion yet", r.get("display_title", ""))
        items.append({"id": "run-%d" % r["id"], "key": "%s:%s" % (status, conclusion), "summary": summary})
    if unread_start is not None:
        summary = "runs created between %s and %s were not read" % (unread_start.strftime(FMT), start.strftime(FMT))
        if len(items) == MAX_RUNS:
            items.pop()
            summary += "; one run omitted from the --hours window to report this gap"
        items.append({"id": "window", "key": since,
                      "summary": summary})
    for it in items:
        print(json.dumps(it))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
