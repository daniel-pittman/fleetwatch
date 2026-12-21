"""Needs you filters use the same rows and actions as the unfiltered board."""
import asyncio
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import standin  # noqa: E402
from test_app import World, boot  # noqa: E402
from waiting import settle  # noqa: E402
from fleetwatch import app as fapp, index_health  # noqa: E402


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
            "h": set(),
            "q": {"Question Work"},
            "t": {"Overdue Work", "Today Work", "Undated Work"},
            "a": {"Overdue Work", "Today Work", "Undated Work", "Question Work",
                  "Prompt Work", "Blocked Work", "Waiting Work"},
        }
        labels = {"u": "urgent", "o": "overdue", "d": "due today", "b": "blocked",
                  "h": "health", "q": "questions", "t": "to-dos"}

        async def go():
            app = self.app()
            async with app.run_test(size=(160, 45)) as pilot:
                await boot(app, pilot)
                await pilot.press("f")
                picker = app.screen
                options = {o.id: str(o.prompt) for o in picker.query_one("#choices").options}
                self.assertNotIn("p", options)
                self.assertIn("blocked (stuck on a prompt)", options["b"])
                self.assertIn("(current)", options["a"])
                self.assertIn("A letter or Enter applies, Esc cancels",
                              " ".join(str(w.render()) for w in picker.query("Static")))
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
                    self.assertEqual(app.tab_counts()[0], 7)
                self.assertEqual(app.needs_filter, "all")
        asyncio.run(go())

    def test_blocked_current_label_fits_one_line(self):
        async def go():
            app = self.app()
            async with app.run_test(size=(80, 24)) as pilot:
                await boot(app, pilot)
                await self.choose(app, pilot, "b")
                await pilot.press("f")
                choices = app.screen.query_one("#choices")
                self.assertIn("(current)", str(choices.get_option("b").prompt))
                self.assertEqual(choices.virtual_size.height, choices.option_count)
                await pilot.press("escape")
                self.assertEqual(app.needs_filter, "blocked")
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
                await settle(pilot, lambda: app.needs_filter_summary_total() == 6, "the removed row")
                self.assertEqual(self.rows(app), set())
                self.assertIn("Nothing matches", app.lists[0].visible_text())
                self.assertIn("f changes the filter", app.lists[0].visible_text())
                self.assertIn("showing: overdue (0 of 6)", self.header(app))
                self.assertEqual(app.tab_counts()[0], 6)
                await pilot.press("2", "f")
                self.assertIsInstance(app.screen, fapp.NeedsFilterScreen)
                self.assertEqual(app.screen.tab, 1)
                await pilot.press("escape")
            newer = self.app()
            self.assertEqual(newer.needs_filter, "all")
        asyncio.run(go())

    def test_snooze_and_done_on_filtered_rows(self):
        async def go():
            app = self.app()
            async with app.run_test(size=(160, 45)) as pilot:
                await boot(app, pilot)
                await self.choose(app, pilot, "t")
                await pilot.press("e")
                node = next(n for parent in app.lists[0].nodes for n in parent.children if n.todo)
                app.lists[0].move_to(node.key)
                await pilot.press("S")
                await settle(pilot, lambda: isinstance(app.screen, fapp.SnoozeScreen)
                             and app.screen.query("#choices"), "the snooze dialog")
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(len(self.rows(app)), 2)
                await pilot.press("e")
                node = next(n for parent in app.lists[0].nodes for n in parent.children if n.todo)
                app.lists[0].move_to(node.key)
                await pilot.press("x")
                await pilot.pause()
                self.assertEqual(len(self.rows(app)), 1)
                self.assertEqual(app.needs_filter, "to-dos")
        asyncio.run(go())

    def test_warning_status_and_help_survive_filter(self):
        def loader():
            snap = self.w.snapshot()
            snap.base_warnings.append("sample warning")
            snap.derive(None)
            return snap

        async def go():
            app = fapp.FleetwatchApp(loader, interval=3600, state_path=self.state)
            async with app.run_test(size=(80, 30)) as pilot:
                await boot(app, pilot)
                app.say("sample status")
                await self.choose(app, pilot, "q")
                self.assertIn("1 warning", self.header(app))
                self.assertEqual(app.query_one("#top").content.overflow, "ellipsis")
                self.assertEqual(app.status_text, "sample status")
                self.assertIn("sample status", app.query_one("#status", fapp.Static).render().plain)
                self.assertIn("b blocked (stuck on a prompt)", dict(fapp.HELP_KEYS)["f"])
                self.assertIn("h health", dict(fapp.HELP_KEYS)["f"])
        asyncio.run(go())

    def test_health_shows_only_health_sections_and_keeps_full_badge(self):
        self.w.status("p1.json", session="Prompt Work", sessionId="p1", persona="Builder",
                      updated=standin.iso(-60))

        def loader():
            snap = self.w.snapshot()
            snap.indexes = index_health.Result([
                index_health.Health("Widget Index", "Widget", "plain", "failed", reason="build")])
            snap.watches = [SimpleNamespace(sid=None, key="watch-run", error="offline")]
            snap.persona_health = {"Builder": {"checked": standin.NOW - 3600,
                                               "problem": "config refused", "bad_record": False,
                                               "failed": [], "modules": 1}}
            snap.derive(None)
            return snap

        async def go():
            app = fapp.FleetwatchApp(loader, interval=3600, state_path=self.state)
            async with app.run_test(size=(160, 45)) as pilot:
                await boot(app, pilot)
                await pilot.press("f")
                options = {o.id: str(o.prompt) for o in app.screen.query_one("#choices").options}
                self.assertIn("(3)", options["h"])
                await pilot.press("h")
                await pilot.pause()
                self.assertEqual([n.head.plain for n in app.lists[0].nodes],
                                 ["Indexes · 1", "Watches · 1", "Personas · 1"])
                self.assertEqual(app.tab_counts()[0], 10)
                self.assertIn("showing: health (3 of 10)", self.header(app))
                self.assertIn("f filter Needs", app.footer_plain)
        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()
