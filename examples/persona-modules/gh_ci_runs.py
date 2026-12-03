#!/usr/bin/env python3
"""Workflow runs of OWNER/REPO, read through `gh api` (REST) only.

Item `run-<id>`; key `status:conclusion`. A listing that cannot be shown complete is a failed read: fewer
runs read than the listing's total_count, a malformed entry, or more than 500 runs. Read from FLEETWATCH_SINCE
minus 3 hours when set, or the last --hours (default 24), whichever is longer. Cap at 30 days; if the last
check predates the cap, one extra item `window` names the span that was not read.
"""
import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import urllib.parse

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
MAX_RUNS = 500
PER_PAGE = 100
FMT = "%Y-%m-%dT%H:%M:%SZ"


def die(msg):
    print(msg.strip().splitlines()[0][:200] if msg.strip() else "failed", file=sys.stderr)
    sys.exit(2)


def gh_get(path):
    try:
        p = subprocess.run(["gh", "api", "--method", "GET", path], capture_output=True, text=True,
                           timeout=60, stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        die("gh not found on PATH")
    except subprocess.TimeoutExpired:
        die("gh api timed out: " + path)
    if p.returncode != 0:
        die("gh api failed (exit %d): %s %s" % (p.returncode, path, p.stderr.strip()[:100]))
    try:
        return json.loads(p.stdout)
    except ValueError:
        die("gh api returned invalid JSON: " + path)


def read_runs(repo, start):
    created = urllib.parse.quote(">=" + start.strftime(FMT), safe="")
    runs, total, page = [], None, 1
    while True:
        body = gh_get("repos/%s/actions/runs?created=%s&per_page=%d&page=%d" % (repo, created, PER_PAGE, page))
        if not isinstance(body, dict) or not isinstance(body.get("workflow_runs"), list) \
                or not isinstance(body.get("total_count"), int):
            die("unexpected response shape: actions/runs")
        total = body["total_count"]
        if total > MAX_RUNS:
            die("more than %d runs in the window" % MAX_RUNS)
        runs.extend(body["workflow_runs"])
        if not body["workflow_runs"] or len(runs) >= total:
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
    start = now - datetime.timedelta(hours=args.hours)
    since = os.environ.get("FLEETWATCH_SINCE", "")
    try:
        since_dt = datetime.datetime.strptime(since, FMT).replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        since_dt = None
    if since_dt:
        start = min(start, since_dt - datetime.timedelta(hours=3))
    start = max(start, now - datetime.timedelta(days=30))
    items = []
    for r in read_runs(args.repo, start):
        if not isinstance(r, dict) or not isinstance(r.get("id"), int) or not isinstance(r.get("status"), str):
            die("malformed workflow run entry")
        if args.skip_skipped and r.get("conclusion") == "skipped":
            continue
        status, conclusion = r["status"], r.get("conclusion") or ""
        summary = "run %d of %s on %s (%s): %s, %s: %s" % (
            r["id"], r.get("name", ""), r.get("head_branch", ""), r.get("event", ""), status,
            conclusion or "no conclusion yet", r.get("display_title", ""))
        items.append({"id": "run-%d" % r["id"], "key": "%s:%s" % (status, conclusion), "summary": summary})
    if since_dt and since_dt < start:
        items.append({"id": "window", "key": since,
                      "summary": "runs created between %s and %s were not read" % (since, start.strftime(FMT))})
    for it in items:
        print(json.dumps(it))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
