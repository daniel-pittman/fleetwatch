"""Messy status files, transcripts and index registries, built from templates at test time.

Every name is invented (Widget Docs, alex, example-org/widget) and every path is fictional or
inside the test's temp HOME. README.md in this folder lists each shape.
"""
import json
import re
import shlex

import yaml

from .harness import AAAA, BBBB, CCCC

NOW_ISO = "2026-12-14T15:00:00+00:00"

# Text that a terminal or a status line must never pass through raw.
LINE_SEP = " "
PARA_SEP = " "
BIDI_OVERRIDE = "‮"
# An emoji ZWJ sequence: two people and a child, joined by zero-width joiners; it must stay whole.
ZWJ_FAMILY = "\U0001F469‍\U0001F469‍\U0001F467"
HOSTILE_TEXTS = (
    "Review the" + LINE_SEP + "release notes",
    "Ship it" + PARA_SEP + "then rest",
    "Invoice " + BIDI_OVERRIDE + "fdp.exe",
    "Plan the picnic " + ZWJ_FAMILY,
    "Read the long brief " + "and the appendix " * 300,
)

# Session names one character apart: a rename must not make one take over the other.
NAME_SPACE, NAME_DASH = "Build API", "Build-API"


def upcoming_shapes():
    """To-do lists a status file may hold, each with a label."""
    return {
        "no_ids": [{"what": "Draft the widget changelog", "due": "2026-12-20", "kind": "todo"},
                   {"what": "Book the room", "due": "2026-12-21", "kind": "todo"}],
        "duplicate_ids": [{"id": "dup00001", "what": "First copy", "due": "2026-12-20", "kind": "todo"},
                          {"id": "dup00001", "what": "Second copy", "due": "2026-12-22", "kind": "todo"}],
        "past_snooze": [{"id": "snz00001", "what": "Snoozed last week", "due": "2026-12-30",
                         "kind": "todo", "snoozed_until": "2026-12-01"}],
        "snoozed_and_done": [{"id": "both0001", "what": "Snoozed and done", "due": "2026-12-30",
                              "kind": "todo", "snoozed_until": "2027-01-05",
                              "done_at": "2026-12-10T09:00:00+00:00"}],
        "naive_and_offset": [{"id": "time0001", "what": "Naive time", "due": "2026-12-20T09:00:00",
                              "kind": "meeting"},
                             {"id": "time0002", "what": "Offset time", "due": "2026-12-20T09:00:00-07:00",
                              "kind": "meeting"}],
        "hostile_text": [{"id": "hst%05d" % n, "what": text, "due": "2026-12-28", "kind": "todo"}
                         for n, text in enumerate(HOSTILE_TEXTS)],
    }


NON_LIST_UPCOMING = (5, "text", [5])


def status_doc(name, sid, **fields):
    return {"session": name, "sessionId": sid, "updated": NOW_ISO, **fields}


# ------------------------------------------------------------------ transcripts

def user_line(sid, text="hello", ts="2026-12-14T14:00:00.000Z"):
    return {"type": "user", "sessionId": sid, "timestamp": ts,
            "message": {"role": "user", "content": text}, "cwd": "/Users/alex/widget"}


def continued_in(old_sid, new_sid):
    """The entry an owner's transcript ends with when a fork continues it in new_sid."""
    return {"type": "continued-in", "sessionId": old_sid, "continuedInSessionId": new_sid,
            "timestamp": "2026-12-14T14:30:00.000Z"}


def login_owner(new_sid, old_sid):
    """The record a /login continuation's new transcript starts with: it names the old ID."""
    return {"type": "session-owner", "via": "login", "sessionId": new_sid,
            "forkedFrom": {"sessionId": old_sid}, "timestamp": "2026-12-14T14:31:00.000Z"}


def login_transcript(new_sid, old_sid, *, padding=0):
    """A continuation transcript; `padding` user lines before the record push it past a bounded head."""
    lines = [user_line(new_sid, "filler line %d " % n + "x" * 400) for n in range(padding)]
    return lines + [login_owner(new_sid, old_sid), user_line(new_sid, "carry on")]


TRUNCATED_TAIL = '{"type": "user", "sessionId": "%s", "message": {"role": "us' % AAAA


# ------------------------------------------------------------------ index registry

PROTECTED_GROUP, OPEN_GROUP = "sealed", "team"
PROTECTED_INDEX, OPEN_INDEX = "widget-grades", "widget-notes"
STOPPED_INDEX = "gadget-notes"          # owned by a stopped session nobody continued
SETTINGS = 'timezone = "UTC"\n\n[groups]\nprotected = ["%s"]\n' % PROTECTED_GROUP


def registry(home, owner=AAAA, owner_name="Widget Docs"):
    """A registry: a protected and an unprotected index owned by `owner`, and one owned by a
    stopped session with no successor. Returns the registry folder."""
    folder = home.config / "indexes"
    (folder / "registry.d").mkdir(parents=True, exist_ok=True)
    (folder / "registry.yaml").write_text(yaml.safe_dump({"groups": {
        OPEN_GROUP: {"readers": ["*"]}, PROTECTED_GROUP: {"readers": []}}}))

    def entry(group, sid, name):
        return {"group": group, "owner_session": name, "owner_session_id": sid,
                "transcripts": {"sessions": [sid], "project_dir": ["/Users/alex/widget"]},
                "privacy": {"allowlist": "scan_allowlist.yaml"}}

    (folder / "registry.d" / "widget.yaml").write_text(yaml.safe_dump({"indexes": {
        OPEN_INDEX: entry(OPEN_GROUP, owner, owner_name),
        PROTECTED_INDEX: entry(PROTECTED_GROUP, owner, owner_name)}}, sort_keys=False))
    (folder / "registry.d" / "gadget.yaml").write_text(yaml.safe_dump({"indexes": {
        STOPPED_INDEX: entry(OPEN_GROUP, "dddddddd-dddd-4ddd-8ddd-dddddddddddd", "Gadget Notes")}},
        sort_keys=False))
    return folder


def registry_bytes(home):
    """Every registry file's bytes, by relative path: compare before and after an action."""
    folder = home.config / "indexes"
    return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def owner_of(home, index):
    for path in (home.config / "indexes" / "registry.d").glob("*.yaml"):
        doc = yaml.safe_load(path.read_text()) or {}
        if index in (doc.get("indexes") or {}):
            return doc["indexes"][index].get("owner_session_id")
    return None


_QUOTED = r"(?:'[^']*'|\"[^\"]*\"|[^\s'\";)]+)"
TRANSFER_RE = re.compile(r"fleetwatch index transfer %s --to-session %s(?: --add-transcripts(?: %s)+)?"
                         % (_QUOTED, _QUOTED, _QUOTED))


def printed_transfer(text, index):
    """The `fleetwatch index transfer` command printed for `index`, as argv after `fleetwatch`, or
    None when the output prints none for it."""
    for match in TRANSFER_RE.finditer(text):
        argv = shlex.split(match.group(0))
        if len(argv) > 3 and argv[3] == index:
            return argv[1:]
    return None


def question_texts(doc):
    out = []
    for q in doc.get("questions") or ():
        out.append(q if isinstance(q, str) else (q.get("q") or "") if isinstance(q, dict) else "")
    return out


def all_ids(doc):
    ids = []
    for field in ("upcoming", "questions"):
        for item in doc.get(field) or ():
            if isinstance(item, dict) and "id" in item:
                ids.append((field, item["id"]))
    return ids


__all__ = ["AAAA", "BBBB", "CCCC", "json"]
