"""Questions and to-dos change form without losing their identity or history."""
import asyncio
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import test_app  # noqa: E402
from fleetwatch import app, data, status, write_status  # noqa: E402
from test_board_polish import walk  # noqa: E402
from test_v7 import Tree  # noqa: E402
from waiting import first_scan, settle  # noqa: E402


class StatusConvert(Tree):
    def setUp(self):
        super().setUp()
        self.reg("Sample Project", "sample-sid", pid=300)
        self.ppids = {500: 400, 400: 300, 300: 1}
        self.path = Path(self.paths["status"]) / "sample-project.json"
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {"HOME": self.home}))

    def command(self, *args, now=None):
        out, err = io.StringIO(), io.StringIO()
        code = status.run(list(args), out, err, paths=self.paths, ppids=self.ppids, start_pid=500, now=now)
        return code, out.getvalue(), err.getvalue()

    def doc(self):
        return json.loads(self.path.read_text())

    def test_question_round_trip_keeps_identity_history_and_kind(self):
        moved = {"session": "Other Project", "sessionId": "other-sid",
                 "at": "2026-12-01T09:00:00-07:00"}
        self.status("sample-project.json", session="Sample Project", sessionId="sample-sid",
                    questions=[{"id": "abcd1234", "q": "Choose a date?",
                                "since": "2026-12-02T09:00:00-07:00", "moved_from": moved}])
        code, out, err = self.command("question", "to-todo", "abcd", "--due", "2026-12-17")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), "deferred question abcd1234 to a to-do due 2026-12-17")
        item = self.doc()["upcoming"][0]
        self.assertEqual(item, {"id": "abcd1234", "what": "Choose a date?", "due": "2026-12-17",
                                "kind": "checkin", "since": "2026-12-02T09:00:00-07:00", "moved_from": moved})
        self.assertEqual(self.doc()["questions"], [])
        code, out, err = self.command("todo", "to-question", "Choose a date")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), "raised to-do abcd1234 as a question")
        self.assertEqual(self.doc()["questions"][0], {"id": "abcd1234", "q": "Choose a date?",
                                                      "since": "2026-12-02T09:00:00-07:00", "moved_from": moved})
        self.assertEqual(self.doc()["upcoming"], [])

    def test_custom_kind_and_missing_since_gets_current_time(self):
        self.assertEqual(self.command("question", "add", "Review proposal?")[0], 0)
        item_id = self.doc()["questions"][0]["id"]
        code, _, err = self.command("question", "to-todo", item_id, "--due", "2026-12-18",
                                    "--kind", "meeting")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.doc()["upcoming"][0]["kind"], "meeting")
        fixed = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
        self.assertEqual(self.command("todo", "to-question", item_id, now=fixed)[0], 0)
        self.assertEqual(self.doc()["questions"][0]["since"], fixed.isoformat(timespec="seconds"))

    def test_refusals_leave_file_unchanged(self):
        self.status("sample-project.json", session="Sample Project", sessionId="sample-sid",
                    questions=[{"id": "abcd1234", "q": "Pick a color?"},
                               {"id": "abcd5678", "q": "Pick a size?"}],
                    upcoming=[{"id": "eeee1111", "what": "File report", "due": "2026-12-18",
                               "done_at": "2026-12-08T12:00:00-07:00"}])
        before = self.path.read_bytes()
        for args, reason in ((('question', 'to-todo', 'missing', '--due', '2026-12-18'), 'no match'),
                             (('question', 'to-todo', 'Pick', '--due', '2026-12-18'), 'ambiguous'),
                             (('todo', 'to-question', 'eeee1111'), 'done')):
            with self.subTest(args=args):
                code, _, err = self.command(*args)
                self.assertNotEqual(code, 0)
                self.assertIn(reason, err)
                self.assertEqual(self.path.read_bytes(), before)

    def test_legacy_upcoming_and_full_write_with_since(self):
        self.status("sample-project.json", session="Sample Project", sessionId="sample-sid",
                    upcoming=[{"id": "aaaa1111", "what": "Review draft", "due": "2026-12-18"}])
        self.assertEqual(self.command("show")[0], 0)
        self.assertEqual(self.command("todo", "to-question", "aaaa1111")[0], 0)
        payload = {"upcoming": [{"id": "bbbb2222", "what": "Review plan", "due": "2026-12-19",
                                 "since": "2026-12-01T10:00:00-07:00"}],
                   "questions": self.doc()["questions"]}
        out, err = io.StringIO(), io.StringIO()
        code = write_status.run([], io.StringIO(json.dumps(payload)), out, err,
                                paths=self.paths, ppids=self.ppids, start_pid=500)
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(self.doc()["upcoming"][0]["since"], payload["upcoming"][0]["since"])
        self.assertEqual(data.parse_upcoming_item(self.doc()["upcoming"][0])["since"],
                         payload["upcoming"][0]["since"])
        with self.assertRaisesRegex(write_status.StatusError, "since"):
            write_status.validate({"upcoming": [{"what": "Review plan", "due": "2026-12-19",
                                                 "since": "tomorrow"}]})


class BoardConvert(unittest.TestCase):
    def setUp(self):
        self.world = test_app.World(bare=True)
        self.addCleanup(self.world.close)
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {"HOME": self.home}))
        self.world.reg("Sample Project", "sample-sid")
        self.path = Path(self.world.paths["status"]) / "sample-project.json"

    def test_question_picker_and_todo_raise(self):
        self.world.status("sample-project.json", session="Sample Project", sessionId="sample-sid",
                          updated="2026-12-08T09:00:00-07:00",
                          questions=[{"id": "abcd1234", "q": "Choose a venue?",
                                      "since": "2026-12-01T09:00:00-07:00"}])

        async def go():
            board = app.FleetwatchApp(self.world.snapshot, 3600, paths=self.world.paths)
            async with board.run_test(size=(120, 40)) as pilot:
                await first_scan(board, pilot)
                await pilot.press("e")
                question = next(n for n in walk(board.lists[0].nodes) if n.question)
                board.lists[0].move_to(question.key)
                self.assertEqual(board.current.current().key, question.key)
                self.assertIsNotNone(board._question_owner(question))
                await pilot.press("v")
                self.assertIsInstance(board.screen, app.SnoozeScreen,
                                      (board.active, board.status_text, type(board.screen).__name__))
                chosen = board.screen.options[0][2].isoformat()
                await pilot.press("1")
                await settle(pilot, lambda: json.loads(self.path.read_text()).get("upcoming", []), "conversion")
                item = json.loads(self.path.read_text())["upcoming"][0]
                self.assertEqual((item["id"], item["what"], item["due"]),
                                 ("abcd1234", "Choose a venue?", chosen))
                await settle(pilot, lambda: any(n.todo for n in walk(board.lists[1].nodes)), "to-do row")
                await pilot.press("2")
                await pilot.press("e")
                todo = next(n for n in walk(board.lists[1].nodes) if n.todo and n.todo[1] == "Choose a venue?")
                board.lists[1].move_to(todo.key)
                await pilot.press("v")
                await settle(pilot, lambda: json.loads(self.path.read_text()).get("upcoming") == [], "question")
                self.assertEqual(json.loads(self.path.read_text())["questions"][0]["id"], "abcd1234")
                await pilot.press("1")
                await settle(pilot, lambda: any(n.question for n in walk(board.lists[0].nodes)), "question row")

        asyncio.run(go())
