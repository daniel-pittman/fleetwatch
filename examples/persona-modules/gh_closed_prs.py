#!/usr/bin/env python3
"""Report recently closed pull requests of OWNER/REPO through `gh api` (REST)."""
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
LABELS_NOTICE = {"id": "labels", "key": "push-access", "summary": "Author labels need push access"}


class LabelsUnavailable(Exception):
    pass


def die(msg):
    print(msg.strip().splitlines()[0][:200] if msg.strip() else "failed", file=sys.stderr)
    sys.exit(2)


def gh_get(path, permission_lookup=False):
    try:
        p = subprocess.run(["gh", "api", "--method", "GET", path], capture_output=True, text=True,
                           timeout=60, stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        die("gh not found on PATH")
    except subprocess.TimeoutExpired:
        die("gh api timed out: " + path)
    if p.returncode != 0:
        if permission_lookup and "(HTTP 403)" in p.stderr:
            raise LabelsUnavailable
        if permission_lookup and "(HTTP 404)" in p.stderr:
            return None
        die("gh api failed (exit %d): %s %s" % (p.returncode, path, p.stderr.strip()[:100]))
    try:
        return json.loads(p.stdout)
    except ValueError:
        die("gh api returned invalid JSON: " + path)


def parse_ts(val):
    try:
        return datetime.datetime.strptime(val, FMT).replace(tzinfo=datetime.UTC)
    except (TypeError, ValueError):
        return None


def login(user):
    name = user.get("login") if isinstance(user, dict) else None
    return name.removesuffix("[bot]") if isinstance(name, str) and name else "ghost"


def author(repo, user, cache):
    name = user.get("login") if isinstance(user, dict) else None
    if not isinstance(name, str) or not name:
        return "ghost" if cache is None else "ghost (outside)"
    if name.endswith("[bot]") or user.get("type") == "Bot":
        return "%s (bot)" % login(user)
    if cache is None:
        return name
    key = name.lower()
    if key not in cache:
        path = "repos/%s/collaborators/%s/permission" % (repo, urllib.parse.quote(name, safe=""))
        body = gh_get(path, permission_lookup=True)
        if body is not None and (not isinstance(body, dict) or not any(
                isinstance(body.get(field), str) for field in ("permission", "role_name"))):
            die("unexpected response shape: " + path)
        cache[key] = body is not None and any(body.get(field) in WRITE_ROLES for field in ("permission", "role_name"))
    return name if cache[key] else "%s (outside)" % name


def list_closed(repo, start, limit):
    """Read one pass through the window. An overlapping page means the ordering moved."""
    kept, seen, page = [], set(), 1
    while True:
        body = gh_get("repos/%s/pulls?state=closed&sort=updated&direction=desc&per_page=%d&page=%d"
                      % (repo, PER_PAGE, page))
        if not isinstance(body, list):
            die("unexpected response shape: pulls")
        for pr in body:
            if not isinstance(pr, dict) or type(pr.get("number")) is not int:
                die("malformed pull request entry")
            number = pr["number"]
            if number in seen:
                return None
            seen.add(number)
            updated = parse_ts(pr.get("updated_at"))
            if updated is None:
                die("malformed updated_at in pull request entry")
            if updated < start:
                return kept
            closed = parse_ts(pr.get("closed_at"))
            if closed is None:
                die("malformed closed_at in pull request entry")
            if closed >= start:
                kept.append(pr)
                if len(kept) > limit:
                    die("more than %d closed pull requests in the window" % MAX_PRS)
        if len(body) < PER_PAGE:
            return kept
        page += 1


def main(argv):
    ap = argparse.ArgumentParser(prog="gh_closed_prs.py")
    ap.add_argument("repo")
    ap.add_argument("--hours", type=int, default=24)
    args = ap.parse_args(argv)
    if not REPO_RE.match(args.repo) or {".", ".."}.intersection(args.repo.split("/")) or not 1 <= args.hours <= 720:
        print("usage: gh_closed_prs.py OWNER/REPO [--hours 1-720]", file=sys.stderr)
        return 2
    now = datetime.datetime.now(datetime.UTC).replace(microsecond=0)
    lookback = now - datetime.timedelta(hours=args.hours)
    cap = now - datetime.timedelta(days=30)
    since = os.environ.get("FLEETWATCH_SINCE", "")
    try:
        since_start = datetime.datetime.strptime(since, FMT).replace(tzinfo=datetime.UTC)
        lookback = min(lookback, since_start - datetime.timedelta(hours=3))
    except (ValueError, OverflowError):
        pass
    start = max(lookback, cap)
    unread_start = lookback if lookback < cap else None
    limit = MAX_PRS - int(unread_start is not None)
    for _ in range(3):
        kept = list_closed(args.repo, start, limit)
        if kept is not None:
            break
    else:
        die("closed pull request pages kept overlapping; try again")
    items, perms = [], {}
    try:
        authors = [author(args.repo, pr.get("user"), perms) for pr in kept]
    except LabelsUnavailable:
        authors = [author(args.repo, pr.get("user"), None) for pr in kept]
        items.append(LABELS_NOTICE)
        if len(kept) >= limit:
            die("no room in the 500-item limit for the author labels notice")
    for pr, who in zip(kept, authors):
        n = pr["number"]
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
            key = "closed:" + pr["closed_at"]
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
