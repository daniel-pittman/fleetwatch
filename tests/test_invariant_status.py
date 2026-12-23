"""The users' expectations of status files, checked over the messy corpus through the real CLI.

- One item, one ID: after writes, every to-do and question has an ID, unique in its file and
  stable across writes.
- Nothing disappears silently: an item missing after a write is named in a removal line.
- The board and the CLI agree: the waiting warning appears exactly when `status show --json`
  lists nothing open.
- A status action never changes the index registry.
- Text another session wrote reaches the terminal without separators or bidi overrides.
"""
import json
import os
import re
import sys
import unicodedata
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from tests.fixtures.messy import harness as H  # noqa: E402
from tests.fixtures.messy import status_corpus as C  # noqa: E402

try:
    import yaml  # noqa: F401
except ImportError:
    yaml = None

NAME, FILE = "Widget Docs", "widget-docs.json"
WAITING = "waiting on you to pick the widget color"


class StatusInvariants(unittest.TestCase):
    def setUp(self):
        self.h = H.Home(self, settings=C.SETTINGS)

    def store(self, sid, upcoming, **fields):
        self.h.status_file(FILE, C.status_doc(NAME, sid, upcoming=upcoming, **fields))

    def me(self, *args, payload=None):
        return self.h.as_session(NAME, H.BBBB, *args, payload=payload)

    def ids(self):
        return C.all_ids(self.h.read_status(FILE))

    def test_one_item_one_id_over_messy_shapes(self):
        for label, upcoming in C.upcoming_shapes().items():
            if label == "duplicate_ids":
                continue
            for owner in (H.BBBB, H.AAAA):            # the caller's own file, and a takeover
                with self.subTest(shape=label, takeover=owner != H.BBBB):
                    self.store(owner, json.loads(json.dumps(upcoming)), questions=["Old question?"])
                    first = self.me("status", "todo", "add", "Label the widget boxes", "--due", "2027-01-11")
                    self.assertEqual(first.returncode, 0, first.stderr)
                    ids = self.ids()
                    doc = self.h.read_status(FILE)
                    count = len(doc.get("upcoming") or []) + len(doc.get("questions") or [])
                    self.assertEqual(len(ids), count, "an item has no ID: %r" % doc)
                    self.assertEqual(len({i for _f, i in ids}), len(ids), "duplicate IDs: %r" % ids)
                    second = self.me("status", "question", "add", "Which widget color?")
                    self.assertEqual(second.returncode, 0, second.stderr)
                    self.assertEqual(self.ids()[:len(ids)], ids, "IDs changed across writes")

    def test_duplicate_ids_in_a_stored_file_do_not_survive_a_write(self):
        # A hand-edited or corrupt file holding one ID twice. No 1.14 row repairs this; the
        # invariant is the brief's ("IDs are unique in a file after any sequence of writes").
        self.store(H.BBBB, C.upcoming_shapes()["duplicate_ids"])
        result = self.me("status", "todo", "add", "Label the widget boxes", "--due", "2027-01-11")
        self.assertEqual(result.returncode, 0, result.stderr)
        ids = [i for _f, i in self.ids()]
        self.assertEqual(len(set(ids)), len(ids), "duplicate IDs survived a write: %r" % ids)

    def test_non_list_upcoming_takeover_neither_crashes_nor_loses(self):
        payloads = ({"working_on": "drafting"},
                    {"working_on": "drafting", "upcoming": [{"what": "Ship", "due": "2027-01-12"}]})
        for upcoming in C.NON_LIST_UPCOMING:
            for payload in payloads:
                with self.subTest(upcoming=upcoming, payload=sorted(payload)):
                    self.store(H.AAAA, upcoming, questions=["Keep this question?"])
                    path = self.h.status / FILE
                    before = path.read_bytes()
                    result = self.me("write-status", payload=payload)
                    self.assertNotIn("Traceback", result.stderr)
                    if result.returncode == 2:
                        self.assertIn("stored upcoming must be a list of objects. "
                                      "Repair the status file before takeover", result.stderr)
                        self.assertEqual(path.read_bytes(), before)
                        continue
                    self.assertEqual(result.returncode, 0, result.stderr)
                    doc = self.h.read_status(FILE)
                    self.assertIn("Keep this question?", C.question_texts(doc))
                    self.assertIsInstance(doc.get("upcoming", []), list)

    def test_nothing_disappears_silently(self):
        upcoming = [{"id": "aaaa0001", "what": "Keep me", "due": "2027-01-04", "kind": "todo"},
                    {"id": "bbbb0002", "what": "Drop me", "due": "2027-01-05", "kind": "todo"}]
        self.store(H.BBBB, upcoming, questions=[{"id": "cccc0003", "q": "Gone question?"}])
        result = self.me("write-status", "--drop", "bbbb0002", payload={
            "working_on": "drafting", "upcoming": [upcoming[0]], "questions": []})
        self.assertEqual(result.returncode, 0, result.stderr)
        said = result.stdout + result.stderr
        doc = self.h.read_status(FILE)
        remaining = {x.get("what") for x in doc.get("upcoming") or ()} | set(C.question_texts(doc))
        self.assertEqual(remaining, {"Keep me"})
        for text, ident in (("Drop me", "bbbb0002"), ("Gone question?", "cccc0003")):
            self.assertTrue(re.search(r"removed.*(%s|%s)" % (re.escape(text), ident), said),
                            "%r disappeared without a removal line:\n%s" % (text, said))

    def test_waiting_warning_agrees_with_status_show(self):
        shapes = dict(C.upcoming_shapes(), empty=[], all_done=[
            {"id": "dddd0004", "what": "Done already", "due": "2027-01-04", "kind": "todo",
             "done_at": "2026-12-13T10:00:00+00:00"}])
        for label, upcoming in shapes.items():
            with self.subTest(shape=label):
                self.store(H.BBBB, upcoming)
                result = self.me("status", "working-on", WAITING)
                self.assertEqual(result.returncode, 0, result.stderr)
                warned = bool(re.search(r"warning:.*waiting", result.stderr, re.I))
                shown = self.me("status", "show", "--json")
                doc = json.loads(shown.stdout)
                open_items = [x for x in doc.get("upcoming") or () if isinstance(x, dict)
                              and not x.get("done") and not x.get("done_at")]
                self.assertEqual(warned, not open_items and not C.question_texts(doc),
                                 "warning %s with open items %r" % (warned, open_items))

    @unittest.skipIf(yaml is None, "the index registry needs PyYAML")
    def test_status_actions_never_change_the_registry(self):
        C.registry(self.h)
        before = C.registry_bytes(self.h)
        self.h.record(NAME, H.AAAA, H.DEAD_PID)
        self.store(H.AAAA, [{"id": "aaaa0001", "what": "Review", "due": "2027-01-04", "kind": "todo"}])
        self.h.transcript(H.BBBB, C.login_transcript(H.BBBB, H.AAAA))
        steps = (("status", "working-on", "taking over"), ("status", "todo", "add", "Box", "--due", "2027-01-09"),
                 ("status", "question", "add", "Red or blue?"), ("status", "todo", "edit", "aaaa0001", "--snooze", "3d"),
                 ("status", "todo", "edit", "aaaa0001", "--unsnooze"), ("status", "todo", "done", "aaaa0001"),
                 ("status", "show", "--json"), ("write-status", "--dry-run"), ("write-status",))
        for step in steps:
            with self.subTest(step=step):
                payload = {"working_on": "drafting"} if step[0] == "write-status" else None
                self.me(*step, payload=payload)
                self.assertEqual(C.registry_bytes(self.h), before)

    def test_hostile_text_never_reaches_the_terminal_raw(self):
        self.h.live(self, NAME, H.BBBB)
        self.store(H.BBBB, C.upcoming_shapes()["hostile_text"], questions=list(C.HOSTILE_TEXTS[:3]),
                   working_on="Working " + C.BIDI_OVERRIDE + "on it")
        for args in (("--once",), ("status", "show")):
            with self.subTest(command=args):
                result = self.me(*args) if args[0] == "status" else self.h.cli(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                bad = sorted({"U+%04X" % ord(c) for c in result.stdout
                              if unicodedata.category(c) in ("Zl", "Zp") or c in "‪‫‬‭‮"})
                self.assertEqual(bad, [], "raw separators or overrides on the terminal")


if __name__ == "__main__":
    unittest.main()
