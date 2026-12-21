"""Journey J2: a persona loop writes its whole status every firing, and the person works the board.

The loop sends a full `write-status` without IDs; the person marks a to-do done on the board; the
loop resends a stale payload that still carries an old hold; the loop checks with `--dry-run`;
then a real write. Plan rows L1-02, L1-04, L1-17, L1-19, L1-20 and the "Full write-status from a
persona loop" recovery path.
"""
import asyncio
import json
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from tests.fixtures.messy import board as B  # noqa: E402
from tests.fixtures.messy import harness as H  # noqa: E402
from tests.fixtures.messy import status_corpus as C  # noqa: E402

NAME, FILE = "Widget Loop", "widget-loop.json"
WAITING = "waiting on you to approve the widget release"
REVIEW = {"what": "Review the widget release notes", "due": "2027-01-06", "kind": "todo"}
BOOK = {"what": "Book the widget demo room", "due": "2027-01-07", "kind": "todo"}


class PersonaLoop(unittest.TestCase):
    def setUp(self):
        self.h = H.Home(self)
        self.h.live(self, NAME, H.AAAA)

    def write(self, payload, *flags):
        return self.h.as_session(NAME, H.AAAA, "write-status", *flags, payload=payload)

    def stored(self):
        return self.h.read_status(FILE)

    def by_what(self, doc, what):
        return next(x for x in doc.get("upcoming") or () if isinstance(x, dict) and x.get("what") == what)

    def mark_done_on_board(self, what):
        async def run():
            board = B.open_board(self.h)
            async with board.run_test(size=(120, 40)) as pilot:
                await B.first_scan(board, pilot)
                await pilot.press("2")
                node = B.todo_node(board, what)
                self.assertIsNotNone(node, "the to-do is not on the board")
                board.lists[1].move_to(node.key)
                await pilot.press("x")
                await B.settle(pilot, lambda: "marked done" in (board.status_text or ""), "the done mark")
                return board.status_text
        with B.in_home(self.h):
            return asyncio.run(run())

    def open_todos(self):
        shown = self.h.as_session(NAME, H.AAAA, "status", "show", "--json")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        doc = json.loads(shown.stdout)
        return [x for x in doc.get("upcoming") or () if isinstance(x, dict)
                and not x.get("done") and not x.get("done_at")]

    def test_loop_board_and_stale_resend(self):
        first = self.write({"working_on": WAITING, "upcoming": [dict(REVIEW), dict(BOOK)],
                            "questions": ["Ship the widget on Friday?"]})
        self.assertEqual(first.returncode, 0, first.stderr)
        doc = self.stored()
        ids = C.all_ids(doc)
        self.assertEqual(len(ids), 3, "every new to-do and question gets an ID: %r" % doc)
        self.assertEqual(len(set(ids)), 3)

        # A resend of the same payload keeps the IDs.
        self.assertEqual(self.write({"working_on": WAITING, "upcoming": [dict(REVIEW), dict(BOOK)],
                                     "questions": ["Ship the widget on Friday?"]}).returncode, 0)
        self.assertEqual(C.all_ids(self.stored()), ids, "IDs are stable across writes")

        # The person marks one to-do done on the board: the mark reaches the file.
        self.mark_done_on_board(REVIEW["what"])
        self.assertIn("done_at", self.by_what(self.stored(), REVIEW["what"]),
                      "the board's done mark must reach the status file")

        # The loop resends a stale payload: the old hold it still carries is noted, not applied.
        stale = dict(REVIEW, snoozed_until="2026-12-01")
        result = self.write({"working_on": WAITING, "upcoming": [stale, dict(BOOK)], "questions": []})
        self.assertEqual(result.returncode, 0, result.stderr)
        item = self.by_what(self.stored(), REVIEW["what"])
        self.assertIn("done_at", item, "the done mark holds against a stale resend")
        self.assertNotEqual(item.get("snoozed_until"), "2026-12-01")
        self.assertTrue(REVIEW["what"] in result.stderr or item.get("id", "\0") in result.stderr,
                        "the stored hold won without a note naming the item:\n" + result.stderr)

        # Book the room is done too: now nothing is open, so the waiting warning must appear in the
        # dry run and in the real write, and agree with status show --json.
        self.mark_done_on_board(BOOK["what"])
        payload = {"working_on": WAITING, "upcoming": [dict(REVIEW), dict(BOOK)], "questions": []}
        before = (self.h.status / FILE).read_bytes()
        dry = self.write(payload, "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual((self.h.status / FILE).read_bytes(), before, "a dry run writes nothing")
        real = self.write(payload)
        self.assertEqual(real.returncode, 0, real.stderr)
        warned = [bool(re.search(r"warning:.*waiting", r.stderr, re.I)) for r in (dry, real)]
        self.assertEqual(warned[0], warned[1], "the dry run and the real write disagree on the warning")
        self.assertEqual(warned[1], not self.open_todos(),
                         "the waiting warning disagrees with the open to-dos status show --json lists")
        self.assertTrue(warned[1], "both to-dos are done on the board: the session waits on nothing tracked")


if __name__ == "__main__":
    unittest.main()
