"""The `design-review` hook: when a session opens a pull request in a repository you listed, read its design once
and hand the notes to that session. design_review.py does the reading; this module finds the change and words the answer.
"""
import json
import os
import shlex
import time
from pathlib import Path

from . import data, design_review, launch, settings

# The hook is wired with a longer limit, so a slow read is logged here instead of being killed.
REVIEW_TIMEOUT_S = 300
HOOK_TIMEOUT_S = 330
FIELD_CHARS = 600  # Claude Code moves a hook answer over 10,000 characters into a file
HEAD_FLAGS = ("--head", "-H", "--source-branch")
NOT_OPENED = launch.HELP_FLAGS | {"--dry-run"}
INTRO = ("fleetwatch design review of %s, by the %s model. This is advice, not a gate: check each note against the code, "
         "act on the ones you agree with under this repository's own rules for an open pull request, and leave the rest. "
         "The user does not need to decide anything about them.")


class NotFound(Exception):
    """The pull request's checkout could not be told from the command."""


def find_command(command, pr_command, cwd):
    """(folder, arguments) of the pull request command inside a Bash command, or None when it runs none.

    cwd is the folder after the command ran, so a `cd` that does not resolve from there (a relative path or a shell
    variable) has normally been taken into account already."""
    wanted, folder = shlex.split(pr_command), cwd
    for segment in launch._segments(command):
        tokens = launch._strip_wrappers(segment)
        if tokens[:1] == ["cd"] and len(tokens) == 2:
            target = os.path.join(folder, os.path.expanduser(tokens[1]))
            folder = target if os.path.isdir(target) else folder
        elif tokens[:len(wanted)] == wanted:
            args = tokens[len(wanted):]
            return None if NOT_OPENED.intersection(args) else (folder, args)
    return None


def _head_branch(args):
    for i, arg in enumerate(args):
        flag, equals, value = arg.partition("=")
        if flag in HEAD_FLAGS:
            value = value if equals else "".join(args[i + 1:i + 2])
            return value.rpartition(":")[2]  # a fork's branch is written owner:branch
    return None


def _checkout(folder, branch):
    """The worktree that has the branch checked out; the command's own folder when it names no branch."""
    if not branch:
        return folder
    path = None
    for line in design_review._git(folder, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):]
        elif line == "branch refs/heads/" + branch:
            return path
    raise NotFound("no worktree has the branch %s checked out" % branch)


def _common_dir(folder):
    return os.path.realpath(design_review._git(folder, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())


def _base_for(folder, repos):
    """The base branch you set for this repository, whichever of its worktrees the folder is in; None when unlisted."""
    here = _common_dir(folder)
    for path, base in repos.items():
        try:
            if _common_dir(path) == here:
                return base
        except design_review.ReviewError:
            continue  # a listed repository that is gone; doctor reports it
    return None


def _merge_base(folder, base):
    for ref in ("refs/remotes/origin/" + base, "refs/heads/" + base):
        try:
            return design_review._git(folder, "merge-base", ref, "HEAD").strip()
        except design_review.ReviewError:
            continue
    raise NotFound("no base branch %s" % base)


def _log(entry):
    """Every run, with its notes, so you can check later whether the notes were worth it."""
    path = Path(settings.state_dir()) / "hooks" / "design-review.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def _field(note, key):
    return " ".join(data.clean(note[key]).split())[:FIELD_CHARS]


def message(notes, branch, model):
    lines = [INTRO % (branch, model)]
    for n, note in enumerate(notes, 1):
        lines.append("%d. [%s] %s, %s: %s Instead: %s" % (
            (n,) + tuple(_field(note, key) for key in ("kind", "file", "where", "problem", "instead"))))
    return "\n".join(lines)


def answer(event):
    """The text for the session, or None when there is nothing to say."""
    prefs = settings.design_review()
    tool_input = event.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not prefs["repos"] or not isinstance(command, str):
        return None
    found = find_command(command, prefs["pr_command"], event.get("cwd") or os.getcwd())
    if found is None:
        return None
    entry = {"at": int(time.time()), "session": event.get("session_id"), "folder": found[0], "model": prefs["model"]}
    try:
        folder = _checkout(found[0], _head_branch(found[1]))
        base = _base_for(folder, prefs["repos"])
        if base is None:
            return None
        branch = design_review._git(folder, "rev-parse", "--abbrev-ref", "HEAD").strip()
        entry.update(folder=folder, branch=branch, head=design_review._git(folder, "rev-parse", "HEAD").strip())
        result = design_review.review(folder, _merge_base(folder, base), entry["head"], prefs["model"], REVIEW_TIMEOUT_S)
    except (NotFound, design_review.ReviewError) as exc:
        _log(dict(entry, error=str(exc)))
        return None
    _log(dict(entry, **result))
    return message(result["notes"], branch, prefs["model"]) if result["notes"] else None
