"""Needs you filters use the same rows and actions as the unfiltered board."""
import asyncio
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import standin  # noqa: E402
from test_app import World, boot  # noqa: E402
from fleetwatch import app as fapp  # noqa: E402


class NeedsFilterTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.patch = mock.patch.dict(os.environ, {"HOME": self.home.name,
                                                  "FLEETWATCH_CONFIG_DIR": self.home.name})
        self.patch.start()
        self.w = World(bare=True)
        for name, sid, state in (("Overdue Work", "o1", "idle"), ("Today Work", "d1", "idle"),
                                 ("Undated Work", "t1", "idle"), ("Question Work", "q1", "idle"),
                                 ("Prompt Work", "p1", "waiting"), ("Blocked Work", "b1", "blocked"),
                                 ("Waiting Work", "w1", "waiting")):
            self.w.reg(name, sid, state, pid=standin.PARENT_PID)
        for sid, name, fields in (
            ("o1", "Overdue Work", {"upcoming": [{"what": "Past task", "due": "2026-10-10", "yours": True}]}),
            ("d1", "Today Work", {"upcoming": [{"what": "Today's task", "due": "2026-10-18", "yours": True}]}),
            ("t1", "Undated Work", {"upcoming": [{"what": "Undated task", "yours": True}]}),
            ("q1", "Question Work", {"questions": ["Choose the release?"]}),
            ("p1", "Prompt Work", {}), ("b1", "Blocked Work", {}), ("w1", "Waiting Work", {}),
        ):
            self.w.status(sid + ".json", session=name, sessionId=sid, updated=standin.iso(-60), **fields)
        self.state = os.path.join(self.home.name, "state.json")

    def tearDown(self):
        self.w.close()
        self.patch.stop()
        self.home.cleanup()

    def app(self):
        return fapp.FleetwatchApp(self.w.snapshot, interval=3600, state_path=self.state)

    @staticmethod
    def rows(app):
        return {n.session for n in app.lists[0].nodes if n.session}

    @staticmethod
    def header(app):
        return app.query_one("#top", fapp.Static).render().plain

    async def choose(self, app, pilot, key):
        await pilot.press("f")
        self.assertIsInstance(app.screen, fapp.NeedsFilterScreen)
        await pilot.press(key)
        await pilot.pause()

    def test_each_option_rows_header_and_picker_counts(self):
        expected = {
            "u": {"Overdue Work", "Prompt Work", "Blocked Work", "Waiting Work"},
            "o": {"Overdue Work"}, "d": {"Today Work"},
            "b": {"Prompt Work", "Blocked Work", "Waiting Work"},
            "p": {"Prompt Work", "Blocked Work", "Waiting Work"},
            "q": {"Question Work"},
            "t": {"Overdue Work", "Today Work", "Undated Work"},
            "a": {"Overdue Work", "Today Work", "Undated Work", "Question Work",
                  "Prompt Work", "Blocked Work", "Waiting Work"},
        }
        labels = {"u": "urgent", "o": "overdue", "d": "due today", "b": "blocked",
                  "p": "prompts", "q": "questions", "t": "to-dos"}

        async def go():
            app = self.app()
            async with app.run_test(size=(160, 45)) as pilot:
                await boot(app, pilot)
                await pilot.press("f")
                picker = app.screen
                options = {o.id: str(o.prompt) for o in picker.query_one("#choices").options}
                for key, rows in expected.items():
                    self.assertIn("(%d)" % len(rows), options[key])
                await pilot.press("escape")
                for key, rows in expected.items():
                    await self.choose(app, pilot, key)
                    self.assertEqual(self.rows(app), rows, key)
                    if key == "a":
                        self.assertNotIn("showing:", self.header(app))
                    else:
                        self.assertIn("showing: %s (%d of 7)" % (labels[key], len(rows)),
                                      self.header(app))
                self.assertEqual(app.needs_filter, "all")
        asyncio.run(go())

    def test_empty_escape_restart_and_other_tabs(self):
        async def go():
            app = self.app()
            async with app.run_test(size=(80, 30)) as pilot:
                await boot(app, pilot)
                other = [list(lst._order) for lst in app.lists[1:3]]
                await self.choose(app, pilot, "o")
                self.assertEqual([list(lst._order) for lst in app.lists[1:3]], other)
                await pilot.press("f", "escape")
                self.assertEqual(app.needs_filter, "overdue")
                self.w.drop("o1", "o1.json")
                app.refresh_now()
                from waiting import settle
                await settle(pilot, lambda: app.tab_counts()[0] == 6, "the removed row")
                self.assertEqual(self.rows(app), set())
                self.assertIn("Nothing matches", app.lists[0].visible_text())
                self.assertIn("f changes the filter", app.lists[0].visible_text())
                self.assertIn("showing: overdue (0 of 6)", self.header(app))
            newer = self.app()
            self.assertEqual(newer.needs_filter, "all")
        asyncio.run(go())

    def test_snooze_and_done_on_filtered_rows(self):
        async def go():
            app = self.app()
            async with app.run_test(size=(160, 45)) as pilot:
                await boot(app, pilot)
                await self.choose(app, pilot, "t")
                node = next(n for parent in app.lists[0].nodes for n in parent.children if n.todo)
                app.lists[0].move_to(node.key)
                await pilot.press("S", "enter")
                await pilot.pause()
                self.assertEqual(len(self.rows(app)), 2)
                node = next(n for parent in app.lists[0].nodes for n in parent.children if n.todo)
                app.lists[0].move_to(node.key)
                await pilot.press("x")
                await pilot.pause()
                self.assertEqual(len(self.rows(app)), 1)
                self.assertEqual(app.needs_filter, "to-dos")
        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()
