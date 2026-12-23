"""Advisories for indexes left behind by a status takeover. Never authorize a read or transfer here."""
import json
import os
import shlex
import stat
import sys
import time

from . import data, prune, settings, write_status

HISTORY = "taken_over_from"
MAX_PREVIOUS = 16


def login_from(projects, sid):
    """A hint from the new session itself, never proof that it can take another session's file."""
    paths = prune.transcript_paths({"projects": projects}, sid)
    if not paths:
        return None
    try:
        path = max(paths, key=os.path.getmtime)
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            head = os.read(fd, write_status.FORK_TAIL_BYTES + 1)
        finally:
            os.close(fd)
    except OSError:
        return None
    if len(head) > write_status.FORK_TAIL_BYTES:
        head = head.rpartition(b"\n")[0]
    for line in head.split(b"\n"):
        if b"session-owner" not in line:
            continue
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(entry, dict) or entry.get("type") != "session-owner":
            continue
        origin = entry.get("forkedFrom")
        if entry.get("via") == "login" and entry.get("sessionId", sid) == sid and isinstance(origin, dict):
            old = origin.get("sessionId")
            if isinstance(old, str) and old and old != sid:
                return old
    return None


def previous(doc):
    values = doc.get(HISTORY) if isinstance(doc, dict) else None
    return [s for s in values[-MAX_PREVIOUS:] if isinstance(s, str) and s] if isinstance(values, list) else []


def command(name, new, old):
    return write_status.shown(shlex.join(["fleetwatch", "index", "transfer", name,
                                         "--to-session", new, "--add-transcripts", old]), None)


def _instruction(name, group, old, new):
    from . import indexes, index_cli
    protected = settings.is_protected(group, indexes.refresh().SETTINGS.protected_groups)
    who = "The owner must run this at a terminal" if protected else "Run"
    entry_dir = index_cli.Path(indexes.refresh().REGISTRY_DIR)
    try:
        hits = [path for path in entry_dir.glob("*.yaml")
                if name in ((index_cli.yaml.safe_load(path.read_text()) or {}).get("indexes") or {})]
        if len(hits) != 1:
            return "The owner must inspect the registry entries and edit the owner and transcript IDs by hand"
        index_cli._transfer_entry(hits[0].read_text(), name, hits[0].name)
    except (OSError, ValueError, index_cli.yaml.YAMLError, indexes.IndexesError):
        return "The owner must edit this index's registry entry by hand; its file cannot be transferred by command"
    return "%s: %s" % (who, command(name, new, old))


def _advice(name, group, old, new):
    return write_status.shown("Index %s (group %s) is still owned by your old session ID %s. %s"
                              % (name, group, old, _instruction(name, group, old, new)), None)


def _question_id(name, old):
    return write_status.legacy_id("index transfer", [name, old], set())


def _managed(item, history):
    """Check both the text and the derived ID so an unrelated item survives a short ID collision."""
    if isinstance(item, dict) and isinstance(item.get("q"), str):
        prefix, sep, _ = item["q"].partition(" (group ")
        if sep and prefix.startswith("Index "):
            name = prefix[6:]
            for old in history:
                if item.get("id") == _question_id(name, old):
                    return name, old
    return None


def managed(item, doc):
    return isinstance(item, dict) and (item.get("via") == "index-advisory"
                                       or bool(_managed(item, previous(doc))))


def sync(doc, prior, taken, aside, stamp):
    """Rebuild pending questions under the status lock. Only current() supplies new history."""
    new = doc["sessionId"]
    changed = list(taken) + [old for old, _, _ in aside]
    history = previous(prior) + changed
    history = list(dict.fromkeys(s for s in reversed(history) if isinstance(s, str) and s and s != new))[::-1]
    if not history:
        doc.pop(HISTORY, None)
        return []
    doc[HISTORY] = history[-MAX_PREVIOUS:]
    existing = prior.get("questions") if isinstance(prior, dict) else None
    existing = existing if isinstance(existing, list) else []
    try:
        from . import indexes, index_cli
        reg = indexes.load_registry()
        owners = {name: old for old in doc[HISTORY] for name in index_cli.owned_indexes(old, reg)}
    except Exception:
        # Index support is optional. A failed check must not discard earlier warnings.
        for item in existing:
            if _managed(item, history) and item not in (doc.get("questions") or []):
                doc.setdefault("questions", []).append(item)
        return ["could not check index ownership. Run fleetwatch index status to check"]
    managed_existing = {item["id"]: item for item in existing if _managed(item, history)}
    ages = {ident: item.get("since", stamp) for ident, item in managed_existing.items()}
    questions = [item for item in doc.get("questions") or [] if not _managed(item, history)]
    warnings = []
    for name, old in owners.items():
        entry = reg["indexes"][name]
        text = _advice(name, entry.get("group", "?"), old, new)
        ident = _question_id(name, old)
        questions.append({"id": ident, "q": text, "since": ages.get(ident, stamp), "via": "index-advisory"})
        prior_text = managed_existing.get(ident, {}).get("q")
        if prior_text and prior_text != text:
            warnings.append("updated index ownership advisory: %s" % prior_text)
        if old in changed or (prior_text and prior_text != text):
            warnings.append(text)
    if questions or "questions" in doc:
        doc["questions"] = questions
    for item in existing:
        if _managed(item, history) and item.get("id") not in {q["id"] for q in questions}:
            warnings.append("removed index ownership advisory %s" % item["id"])
    return warnings


def transferred(name, target):
    """Clear only the intended receiver's question after a committed registry change."""
    from . import status
    folder = data.default_paths()["status"]
    if not os.path.isdir(folder):
        return
    try:
        with write_status.locked(folder):
            for path, doc in status._status_files(folder):
                if doc.get("sessionId") != target or not isinstance(doc.get("questions"), list):
                    continue
                history = previous(doc)
                kept = [item for item in doc["questions"]
                        if not ((pair := _managed(item, history)) and pair[0] == name)]
                if len(kept) != len(doc["questions"]):
                    doc["questions"] = kept
                    write_status.write_document_at(path, doc, target)
    except (OSError, ValueError, write_status.StatusError):
        print("warning: transfer succeeded but could not clear the question. Write status again", file=sys.stderr)


def _successors(paths):
    """Recorded takeovers outrank self-reported login hints, including when a third session claims one."""
    from . import status
    successors = {}
    for _, doc in status._status_files(paths["status"]):
        sid = doc.get("sessionId")
        if isinstance(sid, str) and sid:
            for old in previous(doc):
                if sid != old:
                    successors[old] = (sid, doc.get("session"), True)
    for rec in data.read_registry(paths["sessions"]):
        sid = rec.get("sessionId")
        if isinstance(sid, str) and data.pid_alive(rec.get("pid")):
            old = login_from(paths.get("projects"), sid)
            if old:
                successors.setdefault(old, (sid, rec.get("name"), False))
    return successors


def advisories(reg, caller, only=None):
    """A transcript alone can suggest a repair to the owner, never disclose hidden names to its writer."""
    if not reg.get("indexes"):
        return []
    paths = data.default_paths()
    successors = _successors(paths)
    lines, hidden = [], 0
    for name, entry in sorted(reg["indexes"].items()):
        if only is not None and name != only:
            continue
        old = entry.get("owner_session_id") if isinstance(entry, dict) else None
        if not isinstance(old, str) or old not in successors or prune.live_now(paths, time.time(), old, ""):
            continue
        new, label, recorded = successors[old]
        if caller.kind != "owner" and not (recorded and caller.kind == "session" and caller.session
                                           and caller.session[1] == new):
            hidden += 1
            continue
        reason = "took over" if recorded else "reports a /login continuation from"
        lines.append("orphaned index: %s %s %s. %s" % (
            write_status.shown(label or new, 100), reason, write_status.shown(old, None),
            _advice(name, entry.get("group", "?"), old, new)))
    if hidden:
        lines.append("%s not shown" % data.plural(hidden, "orphaned index", "orphaned indexes"))
    return lines


def doctor_checks():
    from . import dependencies as deps
    try:
        from . import indexes
        reg = indexes.load_registry()
        if not reg.get("indexes"):
            return []
        return [deps.Check("indexes", "ownership", deps.WARN, line)
                for line in advisories(reg, indexes.classify_caller())]
    except ImportError:
        return []  # The index inventory reports missing optional dependencies.


def recorded_successor(folder, new, old):
    """Only a takeover recorded in the successor's own status file establishes this link."""
    from . import status
    return any(doc.get("sessionId") == new and old in previous(doc)
               for _, doc in status._status_files(folder))


def refusal_hint(reg, caller, name):
    if caller.kind != "session" or not caller.session:
        return ""
    new = caller.session[1]
    old = reg["indexes"][name].get("owner_session_id")
    if isinstance(old, str) and old and recorded_successor(data.default_paths()["status"], new, old):
        return "\nowned by your previous session ID %s. %s" % (
            write_status.shown(old, None), _instruction(name, reg["indexes"][name].get("group", "?"), old, new))
    return ""
