#!/usr/bin/env python3
"""Closed pull requests of OWNER/REPO as persona-module items, read through `gh api` (REST) only.

Reads `pulls?state=closed&sort=updated&direction=desc` page by page until `updated_at` passes the
window start, keeping PRs whose `closed_at` falls in the window (`FLEETWATCH_SINCE` minus 3 hours,
at least `--hours` default 24, at most 30 days), plus `pulls/<n>` for merged PRs and
`collaborators/<login>/permission` (cached per run) for author write access.
Item `closed-<n>`; key `merged:<merge_commit_sha[:12]>` or `closed` (plus `window` past 30 days).
Exits 2 with one stderr line on >500 PRs in the window, malformed data, or any failed call
(HTTP 404 on collaborator permission means outside; any other error fails).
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
MAX_PRS = 500
PER_PAGE = 100
FMT = "%Y-%m-%dT%H:%M:%SZ"
WRITE_ROLES = ("admin", "maintain", "write")


def die(msg):
    print(msg.strip().splitlines()[0][:200] if msg.strip() else "failed", file=sys.stderr)
    sys.exit(2)


def gh_get(path, allow_404=False):
    try:
        p = subprocess.run(["gh", "api", "--method", "GET", path], capture_output=True, text=True,
                           timeout=60, stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        die("gh not found on PATH")
    except subprocess.TimeoutExpired:
        die("gh api timed out: " + path)
    if p.returncode != 0:
        if allow_404 and "(HTTP 404)" in p.stderr:
            return None
        die("gh api failed (exit %d): %s %s" % (p.returncode, path, p.stderr.strip()[:100]))
    try:
        return json.loads(p.stdout)
    except ValueError:
        die("gh api returned invalid JSON: " + path)


def parse_ts(val):
    if not isinstance(val, str):
        return None
    try:
        return datetime.datetime.strptime(val, FMT).replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return None


def login(user):
    name = user.get("login") if isinstance(user, dict) else None
    if not isinstance(name, str) or not name:
        return "ghost"
    return name[:-5] if name.endswith("[bot]") else name


def has_write(repo, raw_login, cache):
    key = raw_login.lower()
    if key in cache:
        return cache[key]
    path = "repos/%s/collaborators/%s/permission" % (repo, urllib.parse.quote(raw_login, safe=""))
    body = gh_get(path, allow_404=True)
    if body is None:
        cache[key] = False
        return False
    if not isinstance(body, dict) or (
        not isinstance(body.get("permission"), str) and not isinstance(body.get("role_name"), str)
    ):
        die("unexpected response shape: " + path)
    cache[key] = body.get("permission") in WRITE_ROLES or body.get("role_name") in WRITE_ROLES
    return cache[key]


def author(repo, user, cache):
    name = user.get("login") if isinstance(user, dict) else None
    if not isinstance(name, str) or not name:
        return "ghost (outside)"
    if name.endswith("[bot]") or user.get("type") == "Bot":
        return "%s (bot)" % (name[:-5] if name.endswith("[bot]") else name)
    return name if has_write(repo, name, cache) else "%s (outside)" % name


def main(argv):
    ap = argparse.ArgumentParser(prog="gh_closed_prs.py")
    ap.add_argument("repo")
    ap.add_argument("--hours", type=int, default=24)
    args = ap.parse_args(argv)
    parts = args.repo.split("/")
    if not REPO_RE.match(args.repo) or "." in parts or ".." in parts or not 1 <= args.hours <= 720:
        print("usage: gh_closed_prs.py OWNER/REPO [--hours 1-720]", file=sys.stderr)
        return 2
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    hours_start = now - datetime.timedelta(hours=args.hours)
    cap = now - datetime.timedelta(days=30)
    since = os.environ.get("FLEETWATCH_SINCE", "")
    try:
        since_start = datetime.datetime.strptime(since, FMT).replace(
            tzinfo=datetime.timezone.utc) - datetime.timedelta(hours=3)
    except (ValueError, OverflowError):
        since_start = hours_start
    lookback = min(hours_start, since_start)
    start = max(lookback, cap)
    unread_start = lookback if lookback < cap else None
    limit = MAX_PRS - int(unread_start is not None)
    kept, seen, page, stop = [], set(), 1, False
    while not stop:
        body = gh_get("repos/%s/pulls?state=closed&sort=updated&direction=desc&per_page=%d&page=%d"
                      % (args.repo, PER_PAGE, page))
        if not isinstance(body, list):
            die("unexpected response shape: pulls")
        for pr in body:
            if not isinstance(pr, dict) or not isinstance(pr.get("number"), int) or isinstance(pr.get("number"), bool):
                die("malformed pull request entry")
            updated = parse_ts(pr.get("updated_at"))
            if updated is None:
                die("malformed updated_at in pull request entry")
            if updated < start:
                stop = True
                break
            closed = parse_ts(pr.get("closed_at"))
            if closed is None:
                die("malformed closed_at in pull request entry")
            if closed >= start and pr["number"] not in seen:
                seen.add(pr["number"])
                kept.append(pr)
                if len(kept) > limit:
                    die("more than %d closed pull requests in the window" % MAX_PRS)
        if len(body) < PER_PAGE:
            break
        page += 1
    items, perms = [], {}
    for pr in kept:
        n = pr["number"]
        who = author(args.repo, pr.get("user"), perms)
        title = pr.get("title") or ""
        if pr.get("merged_at") is not None:
            if parse_ts(pr.get("merged_at")) is None:
                die("malformed merged_at in pull request entry")
            detail = gh_get("repos/%s/pulls/%d" % (args.repo, n))
            if not isinstance(detail, dict):
                die("unexpected response shape: repos/%s/pulls/%d" % (args.repo, n))
            raw_sha = detail.get("merge_commit_sha") or pr.get("merge_commit_sha")
            if not isinstance(raw_sha, str) or not raw_sha:
                die("missing merge_commit_sha: repos/%s/pulls/%d" % (args.repo, n))
            base = ((detail.get("base") if isinstance(detail.get("base"), dict) else None)
                    or (pr.get("base") if isinstance(pr.get("base"), dict) else None) or {}).get("ref")
            if not isinstance(base, str) or not base:
                die("missing base ref: repos/%s/pulls/%d" % (args.repo, n))
            sha = raw_sha[:12]
            key = "merged:" + sha
            summary = "PR #%d by %s merged by %s into %s as %s: %s" % (
                n, who, login(detail.get("merged_by")), base, sha, title)
        else:
            key = "closed"
            summary = "PR #%d by %s closed without merge: %s" % (n, who, title)
        items.append({"id": "closed-%d" % n, "key": key, "summary": summary})
    if unread_start is not None:
        items.append({"id": "window", "key": since,
                      "summary": "pull requests closed between %s and %s were not read" % (
                          unread_start.strftime(FMT), start.strftime(FMT))})
    for it in items:
        print(json.dumps(it))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
