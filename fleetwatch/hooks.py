"""Optional agent hooks with Claude Code's JSON input and output."""
import argparse
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from . import data, launch, settings, write_status


HOOK_EVENTS = {"status-question": "Stop", "turn-context": "UserPromptSubmit"}
CLOSERS = """*_`)"'’”»›"""
STATUS_PATH_FLAGS = frozenset({"--sessions-dir", "--status-dir"})
PYTHON_RE = re.compile(r"python(?:\d+(?:\.\d+)*)?")
PYTHON_VAL_FLAGS = frozenset({"-W", "-X", "--check-hash-based-pycs"})
UVX_VAL_FLAGS = frozenset({
    "--from", "-p", "--python", "--with", "--with-editable", "--with-requirements", "-w",
    "--index", "--default-index", "--index-url", "-i", "--extra-index-url", "--find-links", "-f",
    "--cache-dir", "--config-file", "--directory", "-C", "--project", "--constraints", "-c",
    "--overrides", "--exclude-newer",
})
UVX_FLEETWATCH_RE = re.compile(r"fleetwatch(?:[@=<>!~\[].*)?")
LOG_MAX_BYTES = 64 * 1024
LOG_KEEP_LINES = 500
MARKER_MAX_AGE_S = 30 * 86400
MARKER_MAX_COUNT = 500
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


def _fleetwatch_tokens(tokens):
    """Arguments after `fleetwatch` when a command invokes it directly, via `python -m`, or via `uvx`."""
    tokens = launch._strip_wrappers(tokens)
    if not tokens:
        return None
    base = os.path.basename(tokens[0])
    if base == "fleetwatch":
        return tokens[1:]
    if PYTHON_RE.fullmatch(base):
        i = 1
        while i < len(tokens):
            tok = tokens[i]
            if tok == "-m":
                if i + 1 < len(tokens) and tokens[i + 1] in ("fleetwatch", "fleetwatch.__main__"):
                    return tokens[i + 2:]
                return None
            if tok in ("-mfleetwatch", "-mfleetwatch.__main__"):
                return tokens[i + 1:]
            if tok in ("-c", "--") or tok.startswith("-c") or not tok.startswith("-"):
                return None
            i += 2 if (tok in PYTHON_VAL_FLAGS and "=" not in tok) else 1
        return None
    if base == "uvx":
        i = 1
        while i < len(tokens):
            tok = tokens[i]
            if tok in launch.HELP_FLAGS:
                return None
            if tok == "--":
                i += 1
                break
            if tok.startswith("-"):
                i += 2 if (tok in UVX_VAL_FLAGS and "=" not in tok) else 1
                continue
            break
        if i < len(tokens) and UVX_FLEETWATCH_RE.fullmatch(tokens[i]):
            return tokens[i + 1:]
    return None


def _positionals(args, val_flags):
    out = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            out.extend(args[i + 1:])
            break
        if a in launch.HELP_FLAGS:
            return []
        if a.startswith("-"):
            i += 2 if (a in val_flags and "=" not in a) else 1
            continue
        out.append(a)
        i += 1
    return out


def _is_status_write(tokens):
    rest = _fleetwatch_tokens(tokens)
    if not rest:
        return False
    verb, args = rest[0], rest[1:]
    flags = args[:args.index("--")] if "--" in args else args
    if "-h" in flags or "--help" in flags:
        return False
    if verb == "status":
        pos = _positionals(args, STATUS_PATH_FLAGS)
        if not pos or pos[0] == "show":
            return False
        if pos[0] == "scope":
            return len(pos) >= 3 and pos[2] in ("off", "on")
        return True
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
                if final is None:
                    return False, None
                return True, data.to_epoch(entry.get("timestamp"))
            for result in results:
                tool_id = result.get("tool_use_id")
                if result.get("is_error") is True and isinstance(tool_id, str):
                    failed_tools.add(tool_id)
            continue
        if final is None:
            final = "\n\n".join(block["text"] for block in _blocks(content, "text"))
            if not _ends_in_question(final, footer_pattern):
                return False, None
        if any(_wrote_status(block, failed_tools) for block in _blocks(content, "tool_use")):
            return False, None
    return False, None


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


def _session_status(paths, sid, record):
    # The name can be reused by another session. Require the ID stamped by the writer.
    if record and record.get("sessionId") == sid:
        name, _ = write_status.status_name(record)
        target = Path(paths["status"]) / (write_status.slug(name) + ".json")
        try:
            doc = data.load_json(target)
        except FileNotFoundError:
            doc = write_status._own_file(paths["status"], sid)
        else:
            if not isinstance(doc, dict) or doc.get("sessionId") != sid:
                doc = write_status._own_file(paths["status"], sid)
        return doc
    return write_status._own_file(paths["status"], sid)


def _status_updated_since(paths, sid, record, turn_started):
    try:
        doc = _session_status(paths, sid, record)
    except (OSError, ValueError):
        return False
    if not isinstance(doc, dict):
        return False
    updated = doc.get("updated")
    if not isinstance(updated, str):
        return False
    updated_epoch = data.to_epoch(updated)
    if updated_epoch is None:
        return False
    # Status files stamp whole seconds while transcript entries can carry milliseconds.
    threshold = math.floor(turn_started) if "." not in updated else turn_started
    return updated_epoch >= threshold


def _prune_log(path):
    try:
        if path.stat().st_size <= LOG_MAX_BYTES:
            return
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines(True)
        keep = lines[-LOG_KEEP_LINES:] if LOG_KEEP_LINES > 0 else []
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".status-question-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.writelines(keep)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except OSError:
        pass


def _prune_markers(folder, keep_name, now):
    try:
        survivors = []
        for entry in folder.iterdir():
            if entry.name == keep_name:
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            if now - st.st_mtime > MARKER_MAX_AGE_S:
                entry.unlink(missing_ok=True)
            else:
                survivors.append((st.st_mtime, entry))
        excess = len(survivors) + 1 - MARKER_MAX_COUNT
        if excess > 0:
            survivors.sort(key=lambda item: item[0])
            for _, entry in survivors[:excess]:
                entry.unlink(missing_ok=True)
    except OSError:
        pass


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
        unrecorded, turn_started = _unrecorded_question(transcript, final, footer_pattern)
    if not unrecorded:
        return None
    sid, cwd = event["session_id"], event["cwd"]
    if not isinstance(sid, str) or not sid or not isinstance(cwd, str) or not cwd:
        return None
    paths = data.default_paths()
    record = _calling_record(paths)
    if record and write_status.helper_reason(record):
        return None
    if turn_started is not None and _status_updated_since(paths, sid, record, turn_started):
        return None
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    folder = _state_folder()
    folder.mkdir(parents=True, exist_ok=True)
    log_path = folder / "status-question.log"
    with log_path.open("a", encoding="utf-8") as log:
        log.write("%s\t%s\t%s\n" % (stamp, _one_line(sid), _one_line(os.path.basename(os.path.normpath(cwd)))))
    _prune_log(log_path)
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
    _prune_markers(folder, marker.name, time.time())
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
    doc = _session_status(paths, sid, record)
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
