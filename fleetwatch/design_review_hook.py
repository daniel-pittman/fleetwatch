"""The `design-review` hook: when a session opens a pull request in a repository you listed, read its design once
and hand the notes to that session. design_review.py does the reading; this module finds the change and words the answer.

What was opened comes from Claude Code's own report of the command (tool_response.gitOperation) and what it contains
from GitHub, never from the text of the command: shell text cannot say which branch, base or folder was really used.
"""
import json
import re
import time
from pathlib import Path

from . import data, design_review, settings, watches

# The hook is wired with a longer limit, so a slow read is logged here instead of being killed.
REVIEW_TIMEOUT_S = 300
HOOK_TIMEOUT_S = 330
FIELD_CHARS = 600  # Claude Code moves a hook answer over 10,000 characters into a file
PR_URL = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
INTRO = ("fleetwatch design review of %s, by the %s model. This is advice, not a gate: check each note against the code, "
         "act on the ones you agree with under this repository's own rules for an open pull request, and leave the rest. "
         "The user does not need to decide anything about them.")


class NotFound(Exception):
    """The pull request's commits are not in the listed checkouts as they stand."""


def opened(event):
    """The URL of the pull request this tool call created, or None."""
    value = event
    for key in ("tool_response", "gitOperation", "pr"):
        value = value.get(key) if isinstance(value, dict) else None
    if not isinstance(value, dict) or value.get("action") != "created" or not isinstance(value.get("url"), str):
        return None
    return value["url"]


def _has(folder, commit):
    try:
        design_review.git(folder, "cat-file", "-e", commit + "^{commit}")
        return True
    except design_review.ReviewError:
        return False


def _worktree_at(repo, commit):
    path = None
    for line in design_review.git(repo, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):]
        elif line == "HEAD " + commit:
            return path
    raise NotFound("no worktree of %s is at the pull request's last commit" % repo)


def _merge_base(folder, pull):
    for ref in (pull["base"]["sha"], "refs/remotes/origin/" + pull["base"]["ref"]):
        try:
            return design_review.git(folder, "merge-base", ref, pull["head"]["sha"]).strip()
        except design_review.ReviewError:
            continue
    raise NotFound("the base branch %s has not been fetched" % pull["base"]["ref"])


def _log(entry):
    """Every review, with its notes, so you can check later whether the notes were worth it."""
    path = Path(settings.state_dir()) / "hooks" / "design-review.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def _field(note, key):
    return " ".join(data.clean(note[key]).split())[:FIELD_CHARS]


def message(notes, name, model):
    lines = [INTRO % (name, model)]
    for n, note in enumerate(notes, 1):
        lines.append("%d. [%s] %s, %s: %s Instead: %s" % (
            (n,) + tuple(_field(note, key) for key in ("kind", "file", "where", "problem", "instead"))))
    return "\n".join(lines)


def answer(event):
    """The text for the session, or None when there is nothing to say."""
    prefs = settings.design_review()
    url = opened(event)
    found = PR_URL.match(url) if url and prefs["repos"] else None
    if not found:
        return None
    entry = {"at": int(time.time()), "session": event.get("session_id"), "url": found.group(0), "model": prefs["model"]}
    try:
        pull = watches.Gh().get("repos/%s/pulls/%s" % found.groups())
        head = pull["head"]["sha"]
        repo = next((path for path in prefs["repos"] if _has(path, head)), None)
        if repo is None:
            return None  # not one of the listed repositories
        folder = _worktree_at(repo, head)
        result = design_review.review(folder, _merge_base(folder, pull), head, prefs["model"], REVIEW_TIMEOUT_S)
    except (NotFound, design_review.ReviewError, watches.GhError) as exc:
        _log(dict(entry, error=str(exc)))
        return None
    _log(dict(entry, head=head, **result))
    return message(result["notes"], "%s#%s" % found.groups(), prefs["model"]) if result["notes"] else None
