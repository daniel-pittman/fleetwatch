"""Optional agent hooks with Claude Code's JSON input and output."""
import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from . import data, launch, settings, write_status


HOOK_EVENTS = {"status-question": "Stop", "turn-context": "UserPromptSubmit"}
CLOSERS = """*_`)"'’”»›"""
STATUS_PATH_FLAGS = frozenset({"--sessions-dir", "--status-dir"})
REASON = (
    "Your reply ends on a question and this turn wrote no fleetwatch status. If it waits for the "
    'person\'s decision (an offer like "Should I ...?" counts), add it with fleetwatch status question '
    'add "<a few words>", then end with one short line. If it was rhetorical or for another session, just end.'
)
NO_STATUS = (
    'fleetwatch: this session has no status yet. Write one with fleetwatch status working-on "..."; '
    'questions for the user go in with fleetwatch status question add.'
)


def _reverse_lines(transcript):
    """Yield whole JSONL records from the end, keeping bytes together across chunk boundaries."""
    offset = transcript.seek(0, os.SEEK_END)
    partial = []
    while offset:
        size = min(offset, 64 * 1024)
        offset -= size
        transcript.seek(offset)
        head, *lines = transcript.read(size).split(b"\n")
        if not lines:
            partial.append(head)
            continue
        lines[-1] = b"".join([lines[-1], *reversed(partial)])
        yield from reversed(lines)
        partial = [head]
    if partial:
        yield b"".join(reversed(partial))


def _blocks(content, kind):
    if isinstance(content, list):
        return (block for block in content if isinstance(block, dict) and block.get("type") == kind)
    return iter(())


def _ends_in_question(text, footer_pattern):
    paragraphs = re.split(r"\n(?:[^\S\n]*\n)+", text.strip())
    last = paragraphs.pop().strip()
    if last.startswith("🤖") or (footer_pattern and footer_pattern.match(last)):
        last = paragraphs.pop().strip() if paragraphs else ""
    for char in reversed(last):
        if not char.isspace() and char not in CLOSERS:
            return char == "?"
    return False


def _is_status_write(tokens):
    tokens = launch._strip_wrappers(tokens)
    if len(tokens) < 2 or os.path.basename(tokens[0]) != "fleetwatch":
        return False
    verb, args = tokens[1], tokens[2:]
    flags = args[:args.index("--")] if "--" in args else args
    if "-h" in flags or "--help" in flags:
        return False
    if verb == "status":
        subcommand = launch._first_positional(args, STATUS_PATH_FLAGS)
        return subcommand not in (None, "show")
    if verb == "write-status":
        return "--print-path" not in flags and "--dry-run" not in flags
    return verb == "persona" and args[:1] == ["commit"]


def _wrote_status(block, failed_tools):
    inputs = block.get("input")
    command = inputs.get("command") if isinstance(inputs, dict) else None
    if not isinstance(command, str) or "fleetwatch" not in command or block.get("id") in failed_tools:
        return False
    return any(_is_status_write(tokens) for tokens in launch._segments(command))


def _unrecorded_question(transcript, final, footer_pattern):
    failed_tools = set()
    for line in _reverse_lines(transcript):
        if not line.strip():
            continue
        entry = json.loads(line)
        if entry.get("isMeta"):
            continue
        kind = entry.get("type")
        if kind not in ("assistant", "user"):
            continue
        content = entry["message"]["content"]
        if kind == "user":
            results = list(_blocks(content, "tool_result"))
            if isinstance(content, str) or (isinstance(content, list) and not results):
                return final is not None
            for result in results:
                tool_id = result.get("tool_use_id")
                if result.get("is_error") is True and isinstance(tool_id, str):
                    failed_tools.add(tool_id)
            continue
        if final is None:
            final = "\n\n".join(block["text"] for block in _blocks(content, "text"))
            if not _ends_in_question(final, footer_pattern):
                return False
        if any(_wrote_status(block, failed_tools) for block in _blocks(content, "tool_use")):
            return False
    return False


def _state_folder():
    return Path(settings.state_dir()) / "hooks"


def _one_line(text):
    return " ".join(data.clean(text).splitlines())


def _calling_record(paths):
    ancestry = data.Ancestry(paths["ps"], timeout=0.25)
    try:
        return write_status.find_record(paths["sessions"], ancestry, os.getppid())
    except write_status.StatusError:
        return None


def _status_question(event, prefs):
    if event.get("stop_hook_active"):
        return None
    pattern = prefs.get("footer_pattern")
    footer_pattern = re.compile(pattern) if pattern not in (None, "") else None
    final = event.get("last_assistant_message")
    if final is not None and not _ends_in_question(final, footer_pattern):
        return None
    path = Path(event["transcript_path"])
    if not path.is_file():
        return None
    with path.open("rb") as transcript:
        if not _unrecorded_question(transcript, final, footer_pattern):
            return None
    sid, cwd = event["session_id"], event["cwd"]
    if not isinstance(sid, str) or not sid or not isinstance(cwd, str) or not cwd:
        return None
    record = _calling_record(data.default_paths())
    if record and write_status.helper_reason(record):
        return None
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    folder = _state_folder()
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "status-question.log").open("a", encoding="utf-8") as log:
        log.write("%s\t%s\t%s\n" % (stamp, _one_line(sid), _one_line(os.path.basename(os.path.normpath(cwd)))))
    return {"decision": "block", "reason": REASON}


def _no_status_once(sid):
    folder = _state_folder() / "turn-context"
    folder.mkdir(parents=True, exist_ok=True)
    # The registry's session ID must fit inside one filename. Exclusive creation lets
    # simultaneous prompts claim the reminder only once.
    marker = folder / hashlib.sha256(sid.encode("utf-8")).hexdigest()
    try:
        marker.touch(exist_ok=False)
    except FileExistsError:
        return None
    return NO_STATUS


def _status_context(doc, now):
    age = (now - data.to_epoch(doc["updated"])) / 60
    status = "status written %s ago" % data.age_words(age)
    cadence = doc.get("cadence_min")
    if type(cadence) in (int, float) and 0 < cadence < age:
        status += " (expected every %g min; overdue)" % cadence
    parts = [status]
    count = len(data.items_of(doc.get("questions")))
    if count:
        parts.append(data.plural(count, "open question") + " on the board: answer one in the same turn the user "
                     "replies (fleetwatch status question answer ID)")
    today = datetime.fromtimestamp(now, data.LOCAL_TZ).date()
    overdue = []
    upcoming = doc.get("upcoming")
    for raw in upcoming if isinstance(upcoming, list) else ():
        try:
            item = data.parse_upcoming_item(raw)
        except (ValueError, TypeError, OverflowError):
            continue
        due = item["due"]
        if raw.get("done") or data.status_item_hold(item, now) or due is None:
            continue
        if due.date() < today or (item["has_time"] and due.timestamp() < now):
            overdue.append((due.timestamp(), item["what"]))
    if overdue:
        _, oldest = min(overdue, key=lambda item: item[0])
        parts.append('%s overdue, the oldest: "%s"' % (data.plural(len(overdue), "to-do"), _one_line(oldest)[:60]))
    return "fleetwatch: " + " · ".join(parts)


def _turn_context(event):
    sid = event.get("session_id")
    if not isinstance(sid, str) or not sid:
        return None
    paths = data.default_paths()
    record = _calling_record(paths)
    if not record or record["sessionId"] != sid or write_status.helper_reason(record):
        return None
    # The name can be reused by another session. Require the ID stamped by the writer.
    name, _ = write_status.status_name(record)
    target = Path(paths["status"]) / (write_status.slug(name) + ".json")
    try:
        doc = data.load_json(target)
    except FileNotFoundError:
        doc = write_status._own_file(paths["status"], sid)
    else:
        if doc.get("sessionId") != sid:
            doc = write_status._own_file(paths["status"], sid)
    context = _no_status_once(sid) if doc is None else _status_context(doc, time.time())
    if context is None:
        return None
    return {"hookSpecificOutput": {"hookEventName": HOOK_EVENTS["turn-context"], "additionalContext": context}}


class _HookParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2)


def run(argv, stdin, out):
    parser = _HookParser(prog="fleetwatch hook", description="Run an agent hook with JSON on stdin.")
    commands = parser.add_mutually_exclusive_group(required=True)
    commands.add_argument("name", nargs="?", choices=HOOK_EVENTS)
    commands.add_argument("--list", action="store_true", help="print the snippet for Claude Code settings.json")
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 0
    if args.list:
        snippet = {event: [{"hooks": [{"type": "command", "command": "fleetwatch hook " + name, "timeout": 10}]}]
                   for name, event in HOOK_EVENTS.items()}
        print(json.dumps({"hooks": snippet}, indent=2), file=out)
        return 0
    try:
        prefs = settings.hook_settings()
        if settings.hook_enabled(prefs, args.name.replace("-", "_")):
            event = json.load(stdin)
            if isinstance(event, dict):
                answer = _status_question(event, prefs) if args.name == "status-question" else _turn_context(event)
                if answer is not None:
                    print(json.dumps(answer, ensure_ascii=True), file=out)
    except Exception:
        # An unavailable hook must let the agent proceed without output.
        pass
    return 0


def main(argv):
    return run(argv, sys.stdin, sys.stdout)
