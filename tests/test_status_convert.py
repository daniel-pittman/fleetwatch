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
        fixed = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
        stamp = fixed.isoformat(timespec="seconds")
        code, out, err = self.command("question", "to-todo", "abcd", "--due", "2026-12-17", now=fixed)
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), "deferred question abcd1234 to a to-do due 2026-12-17")
        item = self.doc()["upcoming"][0]
        self.assertEqual(item, {"id": "abcd1234", "what": "Choose a date?", "due": "2026-12-17",
                                "kind": "checkin", "since": "2026-12-02T09:00:00-07:00", "moved_from": moved,
                                "converted_at": stamp})
        self.assertEqual(self.doc()["questions"], [])
        code, out, err = self.command("todo", "to-question", "Choose a date", now=fixed)
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), "raised to-do abcd1234 as a question")
        self.assertEqual(self.doc()["questions"][0], {"id": "abcd1234", "q": "Choose a date?",
                                                      "since": "2026-12-02T09:00:00-07:00", "moved_from": moved,
                                                      "converted_at": stamp})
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


    def write(self, payload, *args):
        out, err = io.StringIO(), io.StringIO()
        code = write_status.run(list(args), io.StringIO(json.dumps(payload)), out, err,
                                paths=self.paths, ppids=self.ppids, start_pid=500)
        return code, err.getvalue()

    def test_full_write_keeps_a_raised_question(self):
        todo = {"id": "abcd1234", "what": "Send form", "due": "2026-12-20", "kind": "todo"}
        for label, resent in (("with id", todo), ("without id", {k: v for k, v in todo.items() if k != "id"})):
            with self.subTest(label):
                self.path.unlink(missing_ok=True)
                self.assertEqual(self.write({"upcoming": [todo]})[0], 0)
                fixed = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
                self.assertEqual(self.command("todo", "to-question", "abcd1234", now=fixed)[0], 0)
                question = self.doc()["questions"][0]
                self.assertEqual(question["converted_at"], fixed.isoformat(timespec="seconds"))
                code, err = self.write({"upcoming": [resent]})
                self.assertEqual(code, 0, err)
                self.assertIn("kept abcd1234 as a question (converted 2026-12-08); answer it or convert it back "
                              "with fleetwatch status", err)
                self.assertNotIn("removed question", err)
                self.assertEqual(self.doc()["questions"], [question])
                self.assertEqual(self.doc().get("upcoming", []), [])

    def test_full_write_keeps_a_deferred_todo(self):
        question = {"id": "cccc3333", "q": "Pick a venue?"}
        for label, resent in (("with id", question), ("without id", {"q": "Pick a venue?"}),
                              ("legacy string", "Pick a venue?")):
            with self.subTest(label):
                self.path.unlink(missing_ok=True)
                self.assertEqual(self.write({"questions": [question]})[0], 0)
                self.assertEqual(self.command("question", "to-todo", "cccc3333", "--due", "2026-12-21")[0], 0)
                todo = self.doc()["upcoming"][0]
                self.assertIn("converted_at", todo)
                code, err = self.write({"questions": [resent]})
                self.assertEqual(code, 0, err)
                self.assertIn("kept cccc3333 as a to-do (converted ", err)
                self.assertEqual(self.doc()["upcoming"], [todo])
                self.assertEqual(self.doc()["questions"], [])

    def test_drop_still_drops_a_converted_item(self):
        self.assertEqual(self.write({"questions": [{"id": "cccc3333", "q": "Pick a venue?"}]})[0], 0)
        self.assertEqual(self.command("question", "to-todo", "cccc3333", "--due", "2026-12-21")[0], 0)
        code, err = self.write({"questions": []}, "--drop", "cccc3333")
        self.assertEqual(code, 0, err)
        self.assertIn("removed cccc3333", err)
        self.assertEqual(self.doc().get("upcoming", []), [])
        todo = {"id": "abcd1234", "what": "Send form", "due": "2026-12-20", "kind": "todo"}
        self.assertEqual(self.write({"upcoming": [todo]})[0], 0)
        self.assertEqual(self.command("todo", "to-question", "abcd1234")[0], 0)
        code, err = self.write({"upcoming": [todo]}, "--drop", "abcd1234")
        self.assertEqual(code, 0, err)
        self.assertNotIn("kept", err)
        self.assertEqual(self.doc()["upcoming"], [todo])
        self.assertEqual(self.doc().get("questions", []), [])

    def test_converted_at_is_validated_and_optional(self):
        stamp = "2026-12-08T09:00:00-07:00"
        cleaned = write_status.validate({"questions": [{"q": "Pick?", "converted_at": stamp}],
                                         "upcoming": [{"what": "Send", "due": "2026-12-20", "converted_at": stamp}]})
        self.assertEqual(cleaned["questions"][0]["converted_at"], stamp)
        self.assertEqual(cleaned["upcoming"][0]["converted_at"], stamp)
        for payload in ({"questions": [{"q": "Pick?", "converted_at": "soon"}]},
                        {"upcoming": [{"what": "Send", "due": "2026-12-20", "converted_at": 5}]}):
            with self.assertRaisesRegex(write_status.StatusError, "converted_at"):
                write_status.validate(payload)
        self.assertNotIn("converted_at", write_status.validate({"questions": [{"q": "Pick?"}]})["questions"][0])

    def test_full_write_carries_a_stored_since(self):
        since = "2026-12-01T09:00:00-07:00"
        item = {"id": "dddd4444", "what": "Book room", "due": "2026-12-20", "kind": "todo"}
        self.assertEqual(self.write({"upcoming": [dict(item, since=since)]})[0], 0)
        self.assertEqual(self.write({"upcoming": [item]})[0], 0)
        self.assertEqual(self.doc()["upcoming"][0]["since"], since)
        later = "2026-12-02T09:00:00-07:00"
        self.assertEqual(self.write({"upcoming": [dict(item, since=later)]})[0], 0)
        self.assertEqual(self.doc()["upcoming"][0]["since"], later)

    def test_snoozed_todo_is_not_raised(self):
        self.status("sample-project.json", session="Sample Project", sessionId="sample-sid",
                    upcoming=[{"id": "eeee5555", "what": "Call vendor", "due": "2026-12-20",
                               "snoozed_until": "2099-01-05"},
                              {"id": "ffff6666", "what": "Call printer", "due": "2026-12-20",
                               "snoozed_until": "2020-01-05"}])
        before = self.path.read_bytes()
        code, _, err = self.command("todo", "to-question", "eeee5555")
        self.assertEqual(code, 2)
        self.assertIn("eeee5555 is snoozed until 2099-01-05; unsnooze it first", err)
        self.assertEqual(self.path.read_bytes(), before)
        code, _, err = self.command("todo", "to-question", "ffff6666")
        self.assertEqual(code, 0, err)

    def test_destination_id_conflict_is_refused(self):
        self.status("sample-project.json", session="Sample Project", sessionId="sample-sid",
                    questions=[{"id": "abcd1111", "q": "Pick a size?"}],
                    upcoming=[{"id": "abcd1111", "what": "Order shirts", "due": "2026-12-20"}])
        before = self.path.read_bytes()
        for args in (("question", "to-todo", "abcd1111", "--due", "2026-12-17"), ("todo", "to-question", "abcd1111")):
            with self.subTest(args=args):
                code, _, err = self.command(*args)
                self.assertEqual(code, 2)
                self.assertIn("already holds a", err)
                self.assertIn("nothing converted", err)
                self.assertEqual(self.path.read_bytes(), before)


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
