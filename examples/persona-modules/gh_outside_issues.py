#!/usr/bin/env python3
"""Open issues of OWNER/REPO whose author is not an owner, member or collaborator, read through `gh api` (REST).

Item `issue-<n>`; key the comment count. Pull requests are skipped. More than 500 open entries (issues and
pull requests together) is a failed read, never a silent cut.
"""
import json
import re
import subprocess
import sys

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
MAX_ENTRIES = 500
PER_PAGE = 100
INSIDERS = ("OWNER", "MEMBER", "COLLABORATOR")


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


def main(argv):
    parts = argv[0].split("/") if len(argv) == 1 else []
    if len(argv) != 1 or not REPO_RE.match(argv[0]) or "." in parts or ".." in parts:
        print("usage: gh_outside_issues.py OWNER/REPO", file=sys.stderr)
        return 2
    entries, page = [], 1
    while True:
        body = gh_get("repos/%s/issues?state=open&per_page=%d&page=%d" % (argv[0], PER_PAGE, page))
        if not isinstance(body, list):
            die("unexpected response shape: issues")
        entries.extend(body)
        if len(entries) > MAX_ENTRIES:
            die("more than %d open entries" % MAX_ENTRIES)
        if len(body) < PER_PAGE:
            break
        page += 1
    for e in entries:
        if not isinstance(e, dict) or not isinstance(e.get("number"), int):
            die("malformed issue entry")
        if "pull_request" in e or e.get("author_association") in INSIDERS:
            continue
        who = (e.get("user") or {}).get("login") or "ghost"
        count = e.get("comments", 0)
        summary = "issue #%d by %s (%s): %d comments: %s" % (
            e["number"], who, str(e.get("author_association", "")).lower(), count, e.get("title", ""))
        print(json.dumps({"id": "issue-%d" % e["number"], "key": str(count), "summary": summary}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
