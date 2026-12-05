#!/usr/bin/env python3
"""Open pull requests of OWNER/REPO as persona-module items, read through `gh api` (REST) only.

Item `pr-<n>`; key: head sha, derived review decision, each reviewer's latest state, comment count.
The comment count is the `comments` field of `pulls/<n>` (the pull request's conversation comments).
Summaries recognize `(bot)` authors from the PR and label `(outside)` authors via cached
`collaborators/<login>/permission` lookups. HTTP 404 means outside. HTTP 403 disables permission
labels with a notice. Labels stay out of the key.
Exits 2 with one stderr line on other errors or an incomplete listing.
"""
import hashlib
import json
import re
import subprocess
import sys
import urllib.parse

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
MAX_PRS = 300
PER_PAGE = 100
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


def listing(path, limit):
    """Every entry of a paged list, or a failed read when it is not a list or runs past `limit`."""
    out, page = [], 1
    while True:
        sep = "&" if "?" in path else "?"
        body = gh_get("%s%sper_page=%d&page=%d" % (path, sep, PER_PAGE, page))
        if not isinstance(body, list):
            die("unexpected response shape: " + path)
        out.extend(body)
        if len(out) > limit:
            die("more than %d entries: %s" % (limit, path))
        if len(body) < PER_PAGE:
            return out
        page += 1


def login(user):
    name = user.get("login") if isinstance(user, dict) else None
    if not isinstance(name, str) or not name:
        return "ghost"
    return name[:-5] if name.endswith("[bot]") else name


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


def decide(reviews):
    """Each reviewer's latest APPROVED, CHANGES_REQUESTED or DISMISSED review decides; any other state
    (COMMENTED, PENDING, or one GitHub adds later, since it documents no fixed list) is no decision."""
    latest = {}
    for r in reviews:
        if isinstance(r, dict) and r.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[login(r.get("user"))] = r["state"]
    latest = {u: s for u, s in latest.items() if s != "DISMISSED"}
    states = set(latest.values())
    decision = ("CHANGES_REQUESTED" if "CHANGES_REQUESTED" in states
                else "APPROVED" if states else "REVIEW_REQUIRED")
    return decision, sorted(latest.items())


def main(argv):
    parts = argv[0].split("/") if len(argv) == 1 else []
    if len(argv) != 1 or not REPO_RE.match(argv[0]) or "." in parts or ".." in parts:
        print("usage: gh_prs.py OWNER/REPO", file=sys.stderr)
        return 2
    repo = argv[0]
    prs = listing("repos/%s/pulls?state=open" % repo, MAX_PRS)
    for pr in prs:
        if not isinstance(pr, dict) or not isinstance(pr.get("number"), int) or isinstance(pr.get("number"), bool):
            die("malformed pull request entry")
    items, perms = [], {}
    try:
        authors = [author(repo, pr.get("user"), perms) for pr in prs]
    except LabelsUnavailable:
        authors = [author(repo, pr.get("user"), None) for pr in prs]
        items.append(LABELS_NOTICE)
    for pr, who_authored in zip(prs, authors):
        n = pr["number"]
        sha = str((pr.get("head") or {}).get("sha", ""))[:8]
        detail = gh_get("repos/%s/pulls/%d" % (repo, n))
        count = detail.get("comments") if isinstance(detail, dict) else None
        if not isinstance(count, int) or isinstance(count, bool):
            die("no comment count: repos/%s/pulls/%d" % (repo, n))
        decision, who = decide(listing("repos/%s/pulls/%d/reviews" % (repo, n), 1000))
        reviewers = ", ".join("%s:%s" % w for w in who)
        key = "%s:%s:%s:%d" % (sha, decision, ",".join("%s=%s" % w for w in who), count)
        if len(key) > 200:
            key = hashlib.sha256(key.encode()).hexdigest()
        summary = "PR #%d by %s: head %s, %s%s, %d comments: %s" % (
            n, who_authored, sha, decision, " (%s)" % reviewers if reviewers else "",
            count, pr.get("title") or "")
        items.append({"id": "pr-%d" % n, "key": key, "summary": summary})
    for it in items:
        print(json.dumps(it))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
