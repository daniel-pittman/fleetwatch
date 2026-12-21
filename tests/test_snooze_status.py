"""Snooze and done decisions travel with an item's stable ID."""
import asyncio
import io
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from fleetwatch import app, data, holds, status, write_status  # noqa: E402
from waiting import first_scan, settle  # noqa: E402


def walk(nodes):
    for node in nodes:
        yield node
        yield from walk(node.children)


class HoldFields(unittest.TestCase):
    def test_cli_snooze_writes_status_file(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        sessions, folder = root / "sessions", root / "status"
        sessions.mkdir()
        folder.mkdir()
        pid = os.getpid()
        (sessions / f"{pid}.json").write_text(json.dumps({"name": "Sample Project", "sessionId": "sample-sid",
                                                          "pid": pid}))
        path = folder / "sample-project.json"
        path.write_text(json.dumps({"session": "Sample Project", "sessionId": "sample-sid",
                                    "upcoming": [{"id": "aaaa1111", "what": "Review draft", "due": "2026-12-10",
                                                  "kind": "todo"}]}))
        out, err = io.StringIO(), io.StringIO()
        result = status.run(["todo", "edit", "aaaa1111", "--snooze", "fri"], out, err,
                            paths={"sessions": str(sessions), "status": str(folder)}, ppids={}, start_pid=pid,
                            now=datetime(2026, 12, 7, 12, tzinfo=data.LOCAL_TZ))
        self.assertEqual(result, 0, err.getvalue())
        self.assertEqual(json.loads(path.read_text())["upcoming"][0]["snoozed_until"], "2026-12-11")

    def test_cli_snooze_uses_picker_parser(self):
        fixed = datetime(2026, 12, 7, 12, tzinfo=data.LOCAL_TZ)
        for typed, expected in (("tomorrow", "2026-12-08"), ("20261215", "2026-12-15"),
                                ("3d", "2026-12-10"), ("fri", "2026-12-11"),
                                ("dec 15", "2026-12-15"), ("12/15", "2026-12-15")):
            with self.subTest(typed=typed):
                args = status.parser().parse_args(["todo", "edit", "aaaa1111", "--snooze", typed])
                items = [{"id": "aaaa1111", "what": "Review draft", "due": "2026-12-10", "kind": "todo"}]
                message = status._edit_todo(items, args, fixed)
                self.assertEqual(items[0]["snoozed_until"], expected)
                self.assertIn("snoozed until " + expected, message)

    def test_snoozing_done_item_clears_done_at(self):
        fixed = datetime(2026, 12, 7, 12, tzinfo=data.LOCAL_TZ)
        args = status.parser().parse_args(["todo", "edit", "aaaa1111", "--snooze", "2d"])
        items = [{"id": "aaaa1111", "what": "Review draft", "due": "2026-12-10", "kind": "todo",
                  "done_at": fixed.isoformat()}]
        message = status._edit_todo(items, args, fixed)
        self.assertNotIn("done_at", items[0])
        self.assertEqual(items[0]["snoozed_until"], "2026-12-09")
        self.assertIn("undone", message)

    def test_write_status_rewrite_and_takeover_keep_decisions(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        sessions, folder = root / "sessions", root / "status"
        sessions.mkdir()
        folder.mkdir()
        pid = os.getpid()
        rec = sessions / f"{pid}.json"
        rec.write_text(json.dumps({"name": "Sample Project", "sessionId": "old-sid", "pid": pid}))
        path = folder / "sample-project.json"
        path.write_text(json.dumps({"session": "Sample Project", "sessionId": "old-sid",
                                    "updated": "2026-12-07T09:00:00-07:00", "upcoming": [
                                        {"id": "aaaa1111", "what": "Review draft", "due": "2026-12-10",
                                         "kind": "todo", "snoozed_until": "2099-01-01"},
                                        {"id": "bbbb2222", "what": "Send plan", "due": "2026-12-11",
                                         "kind": "todo", "done_at": "2026-12-07T10:00:00-07:00"}]}))
        payload = {"upcoming": [{"id": "aaaa1111", "what": "Review revised draft", "due": "2026-12-15",
                                 "kind": "todo"},
                                {"id": "bbbb2222", "what": "Send plan", "due": "2026-12-11",
                                 "kind": "todo"}]}

        def rewrite(*flags):
            out, err = io.StringIO(), io.StringIO()
            result = write_status.run(list(flags), io.StringIO(json.dumps(payload)), out, err,
                                      paths={"sessions": str(sessions), "status": str(folder)},
                                      ppids={}, start_pid=pid)
            self.assertEqual(result, 0, err.getvalue())
            return json.loads(path.read_text())

        first = rewrite("--change", "aaaa1111")
        self.assertEqual(first["upcoming"][0]["snoozed_until"], "2099-01-01")
        self.assertEqual(first["upcoming"][1]["done_at"], "2026-12-07T10:00:00-07:00")
        rec.write_text(json.dumps({"name": "Sample Project", "sessionId": "new-sid", "pid": pid}))
        taken = rewrite()
        self.assertEqual(taken["sessionId"], "new-sid")
        self.assertEqual(taken["upcoming"][0]["snoozed_until"], "2099-01-01")
        self.assertEqual(taken["upcoming"][1]["done_at"], "2026-12-07T10:00:00-07:00")
        out, err = io.StringIO(), io.StringIO()
        result = status.run(["todo", "edit", "aaaa1111", "--unsnooze"], out, err,
                            paths={"sessions": str(sessions), "status": str(folder)},
                            ppids={}, start_pid=pid)
        self.assertEqual(result, 0, err.getvalue())
        self.assertNotIn("snoozed_until", json.loads(path.read_text())["upcoming"][0])

    @mock.patch("time.time", new=lambda: datetime(2026, 12, 7, 12, tzinfo=data.LOCAL_TZ).timestamp())
    def test_full_rewrite_keeps_holds_by_id_after_text_and_date_change(self):
        old = {"upcoming": [{"id": "aaaa1111", "what": "Review draft", "due": "2026-12-10",
                             "kind": "todo", "snoozed_until": "2099-12-20"},
                            {"id": "bbbb2222", "what": "Send plan", "due": "2026-12-11",
                             "kind": "todo", "done_at": "2026-12-07T10:00:00-07:00"}]}
        new = write_status.validate({"upcoming": [
            {"id": "aaaa1111", "what": "Review revised draft", "due": "2026-12-15"},
            {"id": "bbbb2222", "what": "Send plan", "due": "2026-12-12"}]})
        write_status.carry_ids(old, new)
        self.assertEqual(new["upcoming"][0]["snoozed_until"], "2099-12-20")
        self.assertEqual(new["upcoming"][1]["done_at"], "2026-12-07T10:00:00-07:00")

    def test_full_rewrite_drops_expired_snooze(self):
        old = {"upcoming": [{"id": "aaaa1111", "what": "Review draft", "due": "2099-01-01",
                             "snoozed_until": "2000-01-01"}]}
        new = write_status.validate({"upcoming": [{"id": "aaaa1111", "what": "Review draft",
                                                    "due": "2099-01-01"}]})
        write_status.carry_ids(old, new)
        self.assertNotIn("snoozed_until", new["upcoming"][0])

    def test_status_show_json_keeps_items_writable_and_handles_null_upcoming(self):
        doc = {"session": "Sample Project", "sessionId": "sample-sid", "upcoming": [
            {"id": "aaaa1111", "what": "Review draft", "due": "2099-01-01",
             "snoozed_until": "2099-01-02"}]}
        out = io.StringIO()
        status._show(doc, out, True)
        shown = json.loads(out.getvalue())
        self.assertNotIn("hold_note", shown["upcoming"][0])
        self.assertTrue(shown["hold_notes"])
        write_status.validate(shown)
        write_status.validate({"upcoming": shown["upcoming"]})
        out = io.StringIO()
        status._show({**doc, "upcoming": None}, out, True)
        self.assertIsNone(json.loads(out.getvalue())["upcoming"])

    def test_status_show_does_not_label_expired_snooze_active(self):
        doc = {"session": "Sample Project", "upcoming": [
            {"id": "aaaa1111", "what": "Review draft", "due": "2099-01-01",
             "snoozed_until": "2000-01-01"}]}
        out = io.StringIO()
        status._show(doc, out, False)
        self.assertNotIn("snoozed", out.getvalue())
        out = io.StringIO()
        status._show(doc, out, True)
        self.assertNotIn("snoozed_until", json.loads(out.getvalue())["upcoming"][0])
        self.assertIn("snoozed_until", doc["upcoming"][0])

    def test_status_show_text_handles_null_upcoming(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        sessions, folder = root / "sessions", root / "status"
        sessions.mkdir()
        folder.mkdir()
        pid = os.getpid()
        (sessions / f"{pid}.json").write_text(json.dumps(
            {"name": "Sample Project", "sessionId": "sample-sid", "pid": pid}))
        (folder / "sample-project.json").write_text(json.dumps(
            {"session": "Sample Project", "sessionId": "sample-sid", "upcoming": None}))
        out, err = io.StringIO(), io.StringIO()
        result = status.run(["show"], out, err, paths={"sessions": str(sessions), "status": str(folder)},
                            ppids={}, start_pid=pid)
        self.assertEqual(result, 0, err.getvalue())
        self.assertIn("To-dos:", out.getvalue())

    def test_help_describes_status_file_writes(self):
        self.assertFalse(any("never edits a session's status file" in note for note in app.HELP_NOTES))
        self.assertTrue(any("status file" in note for note in app.HELP_NOTES))

    @mock.patch("time.time", new=lambda: datetime(2026, 12, 7, 12, tzinfo=data.LOCAL_TZ).timestamp())
    def test_status_show_names_held_items_and_unsnooze_clears_field(self):
        doc = {"session": "Sample Project", "sessionId": "sample-sid", "upcoming": [
            {"id": "aaaa1111", "what": "Review draft", "due": "2026-12-10",
             "snoozed_until": "2099-12-20"},
            {"id": "bbbb2222", "what": "Send plan", "due": "2026-12-11",
             "done_at": "2026-12-07T10:00:00-07:00"}]}
        out = io.StringIO()
        status._show(doc, out, False)
        self.assertIn("snoozed until 2099-12-20", out.getvalue())
        self.assertIn("marked done 2026-12-07", out.getvalue())
        json_out = io.StringIO()
        status._show(doc, json_out, True)
        self.assertIn("snoozed until 2099-12-20", json_out.getvalue())
        args = status.parser().parse_args(["todo", "edit", "aaaa1111", "--unsnooze"])
        status._edit_todo(doc["upcoming"], args)
        self.assertNotIn("snoozed_until", doc["upcoming"][0])

    def test_status_fields_hide_items_even_after_session_id_changes(self):
        item = {"id": "aaaa1111", "what": "Review draft", "due": "2026-12-10",
                "snoozed_until": "2099-01-01"}
        parsed = data.parse_upcoming_item(item)
        for sid in ("old-sid", "new-sid"):
            key = data.hold_key("Sample Project", parsed)
            self.assertEqual(key, "name:Sample Project:aaaa1111")
            self.assertEqual(data.status_item_hold(parsed, time.time())[0], "snoozed")

    def test_existing_content_hash_hold_still_matches_stable_key(self):
        parsed = data.parse_upcoming_item({"id": "aaaa1111", "what": "Review draft", "due": "2099-01-01"})
        legacy = data.item_key("old-sid", parsed)
        stable = data.hold_key("Sample Project", parsed)
        local = holds.Holds({legacy: {"done": True}})
        local.aliases[stable] = legacy
        self.assertEqual(local.status(stable, time.time()), ("done", None))
        self.assertEqual(local.status(legacy, time.time()), ("done", None))

    def test_ensure_ids_preserves_legacy_item_hold_fields(self):
        doc = {"upcoming": [{"what": "Review draft", "due": "2099-01-01",
                             "snoozed_until": "2099-01-02", "done_at": "2026-12-07T10:00:00-07:00"}]}
        write_status.ensure_ids(doc)
        self.assertTrue(doc["upcoming"][0]["id"])
        self.assertEqual(doc["upcoming"][0]["snoozed_until"], "2099-01-02")
        self.assertEqual(doc["upcoming"][0]["done_at"], "2026-12-07T10:00:00-07:00")

    def test_status_file_decision_precedes_local_store(self):
        local = holds.Holds({"name:Sample Project:aaaa1111": {"done": True}})
        key = "name:Sample Project:aaaa1111"
        local.reported[key] = ("snoozed", time.time() + 86400)
        self.assertEqual(local.status(key, time.time())[0], "snoozed")
        local.reported[key] = None
        self.assertIsNone(local.status(key, time.time()))


class BoardHoldFields(unittest.TestCase):
    def setUp(self):
        from fleetwatch import demo
        self.saved = dict(os.environ)
        self.tmp, self.paths = demo.prepare()
        os.environ["HOME"] = str(Path(self.tmp.name) / "home")
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(self.saved)))

    def test_board_writes_hold_and_restart_keeps_it(self):
        path = Path(self.paths["status"]) / "docs.json"
        doc = json.loads(path.read_text())
        item = doc["upcoming"][0]
        item["id"] = "aaaa1111"
        doc["sessionId"] = next(json.loads(p.read_text())["sessionId"]
                                for p in Path(self.paths["sessions"]).glob("*.json")
                                if json.loads(p.read_text())["name"] == "Docs Site")
        path.write_text(json.dumps(doc))

        def load():
            now = time.time()
            with mock.patch.object(data, "read_agents", return_value=[]):
                records = data.build_records(self.paths, now, [], ppids={})
            sections, stale = data.classify(records, now, 86400, True)
            return app.Snapshot(sections, stale, now, [], 21,
                                jump={"ttys": {}, "iterm": None, "err": "unavailable"})

        async def first():
            board = app.FleetwatchApp(load, 3600, paths=self.paths)
            async with board.run_test(size=(120, 40)) as pilot:
                await first_scan(board, pilot)
                await pilot.press("2")
                node = next(n for n in walk(board.lists[1].nodes) if n.todo and n.todo[1] == item["what"])
                board.lists[1].move_to(node.key)
                await pilot.press("x")
                await settle(pilot, lambda: "marked done" in (board.status_text or ""), "done")
        asyncio.run(first())
        self.assertIn("done_at", json.loads(path.read_text())["upcoming"][0])

        async def second():
            board = app.FleetwatchApp(load, 3600, paths=self.paths)
            async with board.run_test(size=(120, 40)) as pilot:
                await first_scan(board, pilot)
                return board.lists[1].visible_text()
        self.assertNotIn(item["what"], asyncio.run(second()))

    def test_refused_write_keeps_local_hold_and_reports_it(self):
        path = Path(self.paths["status"]) / "docs.json"
        doc = json.loads(path.read_text())
        doc["upcoming"][0]["id"] = "aaaa1111"
        doc["sessionId"] = next(json.loads(p.read_text())["sessionId"]
                                for p in Path(self.paths["sessions"]).glob("*.json")
                                if json.loads(p.read_text())["name"] == "Docs Site")
        path.write_text(json.dumps(doc))

        def load():
            now = time.time()
            with mock.patch.object(data, "read_agents", return_value=[]):
                records = data.build_records(self.paths, now, [], ppids={})
            sections, stale = data.classify(records, now, 86400, True)
            return app.Snapshot(sections, stale, now, [], 21,
                                jump={"ttys": {}, "iterm": None, "err": "unavailable"})

        async def exercise():
            board = app.FleetwatchApp(load, 3600, paths=self.paths)
            async with board.run_test(size=(120, 40)) as pilot:
                await first_scan(board, pilot)
                await pilot.press("2")
                node = next(n for n in walk(board.lists[1].nodes) if n.todo and n.todo[1] == "Docs freeze")
                board.lists[1].move_to(node.key)
                with mock.patch.object(write_status, "write_document_at",
                                       side_effect=write_status.StatusError("refused")):
                    await pilot.press("x")
                    await settle(pilot, lambda: "local only" in (board.status_text or ""), "local-only message")
                return board.status_text, board.state["holds"]

        message, saved = asyncio.run(exercise())
        self.assertTrue(message.startswith("local only: marked done:"), message)
        self.assertEqual(len(saved), 1)
        self.assertNotIn("done_at", json.loads(path.read_text())["upcoming"][0])
        changed = json.loads(path.read_text())
        changed["sessionId"] = "replacement-sid"
        changed["upcoming"][0]["what"] = "Docs freeze revised"
        changed["upcoming"][0]["due"] = "2099-01-01"
        path.write_text(json.dumps(changed))

        async def restart():
            board = app.FleetwatchApp(load, 3600, paths=self.paths)
            async with board.run_test(size=(120, 40)) as pilot:
                await first_scan(board, pilot)
                return {row["what"] for row in board.snapshot.view["held"]}

        self.assertIn("Docs freeze revised", asyncio.run(restart()))

    def test_expired_or_malformed_file_snooze_does_not_override_local_or_legacy_hold(self):
        path = Path(self.paths["status"]) / "docs.json"
        doc = json.loads(path.read_text())
        doc["upcoming"][0]["id"] = "aaaa1111"
        doc["sessionId"] = next(json.loads(record.read_text())["sessionId"]
                                for record in Path(self.paths["sessions"]).glob("*.json")
                                if json.loads(record.read_text()).get("name") == "Docs Site")
        for expired in ("2000-01-01", "tomorrow"):
            with self.subTest(snoozed_until=expired):
                doc["upcoming"][0]["snoozed_until"] = expired
                path.write_text(json.dumps(doc))
                parsed = data.parse_upcoming_item(doc["upcoming"][0])
                stable = data.hold_key("Docs Site", parsed)
                legacy = data.item_key(doc["sessionId"], parsed)
                for held_key in (stable, legacy):
                    with self.subTest(held_key=held_key):
                        now = time.time()
                        with mock.patch.object(data, "read_agents", return_value=[]):
                            records = data.build_records(self.paths, now, [], ppids={})
                        sections, stale = data.classify(records, now, 86400, True)
                        local = holds.Holds({held_key: {"done": True}})
                        view = data.build_view(sections, now, stale=stale, holds=local)
                        self.assertIn("Docs freeze", {row["what"] for row in view["held"]})

    def test_refused_snooze_message_starts_with_local_only(self):
        path = Path(self.paths["status"]) / "docs.json"
        doc = json.loads(path.read_text())
        doc["upcoming"][0]["id"] = "aaaa1111"
        doc["sessionId"] = next(json.loads(record.read_text())["sessionId"]
                                for record in Path(self.paths["sessions"]).glob("*.json")
                                if json.loads(record.read_text()).get("name") == "Docs Site")
        path.write_text(json.dumps(doc))

        def load():
            now = time.time()
            with mock.patch.object(data, "read_agents", return_value=[]):
                records = data.build_records(self.paths, now, [], ppids={})
            sections, stale = data.classify(records, now, 86400, True)
            return app.Snapshot(sections, stale, now, [], 21,
                                jump={"ttys": {}, "iterm": None, "err": "unavailable"})

        async def exercise():
            board = app.FleetwatchApp(load, 3600, paths=self.paths)
            async with board.run_test(size=(80, 30)) as pilot:
                await first_scan(board, pilot)
                await pilot.press("2")
                node = next(n for n in walk(board.lists[1].nodes) if n.todo and n.todo[1] == "Docs freeze")
                board.lists[1].move_to(node.key)
                await pilot.press("S")
                await settle(pilot, lambda: isinstance(board.screen, app.SnoozeScreen)
                             and board.screen.query("#choices"), "snooze dialog")
                with mock.patch.object(write_status, "write_document_at",
                                       side_effect=write_status.StatusError("refused")):
                    await pilot.press("enter")
                    await settle(pilot, lambda: "snoozed until" in (board.status_text or ""), "snooze")
                return board.status_text

        self.assertTrue(asyncio.run(exercise()).startswith("local only: snoozed until"))

    def test_stopped_session_without_registry_writes_its_status_file(self):
        path = Path(self.paths["status"]) / "docs.json"
        doc = json.loads(path.read_text())
        doc["upcoming"][0]["id"] = "aaaa1111"
        doc["sessionId"] = "sample-sid"
        path.write_text(json.dumps(doc))
        for record in Path(self.paths["sessions"]).glob("*.json"):
            if json.loads(record.read_text()).get("name") == "Docs Site":
                record.unlink()

        def load():
            now = time.time()
            with mock.patch.object(data, "read_agents", return_value=[]):
                records = data.build_records(self.paths, now, [], ppids={})
            sections, stale = data.classify(records, now, 86400, True)
            return app.Snapshot(sections, stale, now, [], 21,
                                jump={"ttys": {}, "iterm": None, "err": "unavailable"})

        async def exercise(key):
            board = app.FleetwatchApp(load, 3600, paths=self.paths)
            async with board.run_test(size=(120, 40)) as pilot:
                await first_scan(board, pilot)
                await pilot.press("2")
                node = next(n for n in walk(board.lists[1].nodes) if n.todo and n.todo[1] == "Docs freeze")
                board.lists[1].move_to(node.key)
                await pilot.press(key)
                if key == "S":
                    await settle(pilot, lambda: isinstance(board.screen, app.SnoozeScreen)
                                 and board.screen.query("#choices"), "snooze dialog")
                    await pilot.press("enter")
                message = "snoozed until" if key == "S" else "marked done"
                await settle(pilot, lambda: message in (board.status_text or ""), "hold")
                return board.status_text

        for key, field in (("x", "done_at"), ("S", "snoozed_until")):
            with self.subTest(key=key):
                path.write_text(json.dumps(doc))
                (Path(os.environ["FLEETWATCH_CONFIG_DIR"]) / "state.json").unlink(missing_ok=True)
                self.assertNotIn("local only", asyncio.run(exercise(key)))
                self.assertIn(field, json.loads(path.read_text())["upcoming"][0])
