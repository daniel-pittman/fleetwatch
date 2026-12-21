"""Pilot coverage for the snooze picker with a fixed local clock."""
import asyncio
import atexit
import os
import sys
import tempfile
import unittest
from datetime import datetime

_CONFIG = tempfile.TemporaryDirectory()
atexit.register(_CONFIG.cleanup)
os.environ["FLEETWATCH_CONFIG_DIR"] = _CONFIG.name
os.environ["FLEETWATCH_NO_MIGRATE"] = "1"

from textual.app import App

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from fleetwatch import app as fapp, data, holds  # noqa: E402
from waiting import settle  # noqa: E402


class ModuleIsolation(unittest.TestCase):
    def test_uses_private_config_without_migration(self):
        self.assertTrue(os.environ.get("FLEETWATCH_CONFIG_DIR"))
        self.assertEqual(os.environ.get("FLEETWATCH_NO_MIGRATE"), "1")
        self.assertNotEqual(os.path.realpath(os.environ["FLEETWATCH_CONFIG_DIR"]),
                            os.path.realpath(os.path.join(os.path.expanduser("~"), ".config", "fleetwatch")))


class PickerHost(App):
    def __init__(self, now, due=None, clock=None, allow_today=False):
        super().__init__()
        self.allow_today = allow_today
        self.now, self.due, self.clock, self.chosen = now, due, clock or (lambda: now), None

    def on_mount(self):
        self.push_screen(fapp.SnoozeScreen("Review draft", self.now, self.due, clock=self.clock,
                                          allow_today=self.allow_today), self._chosen)

    def _chosen(self, value):
        self.chosen = value


class PickerPilotTests(unittest.TestCase):
    def now(self, year=2026, month=12, day=7):
        return datetime(year, month, day, 12, tzinfo=data.LOCAL_TZ).timestamp()

    def drive(self, now, steps, due=None, clock=None, size=(80, 24), allow_today=False):
        async def go():
            host = PickerHost(now, due, clock, allow_today)
            async with host.run_test(size=size) as pilot:
                await settle(pilot, lambda: isinstance(host.screen, fapp.SnoozeScreen), "picker")
                return await steps(host, pilot)
        return asyncio.run(go())

    def test_preview_click_and_tab_keep_the_date_input_focused(self):
        async def steps(host, pilot):
            await pilot.press("end", "enter")
            box = host.screen.query_one("#when")
            await pilot.click("#problem")
            await pilot.press("3", "d")
            self.assertEqual(box.value, "3d")
            await pilot.press("tab")
            self.assertTrue(box.has_focus)
            await pilot.press("escape", "escape")
            self.assertIsNone(host.chosen)
        self.drive(self.now(), steps)

    def test_typed_view_shows_input_and_problem_in_small_pane(self):
        async def steps(host, pilot):
            await pilot.press("down", "down", "down", "down", "down", "down", "enter")
            screen = host.screen
            box = screen.query_one("#when")
            box.value = "today"
            await pilot.pause()
            self.assertFalse(screen.query_one("#choices").display)
            self.assertTrue(screen.query_one("#typed").display)
            self.assertLessEqual(box.region.bottom, 12)
            self.assertLessEqual(screen.query_one("#problem").region.bottom, 12)
            await pilot.press("escape")
            self.assertEqual(screen.mode, "list")
        self.drive(self.now(), steps, size=(80, 12))

    def test_six_week_calendar_keeps_selected_day_visible(self):
        async def steps(host, pilot):
            await pilot.press("c")
            screen = host.screen
            days = screen.query_one("#days")
            self.assertEqual(len(days.days), 6)
            await pilot.press("pagedown")
            await pilot.pause()
            self.assertEqual(screen.selected.month, 9)
            self.assertLessEqual(days.region.bottom, 12)
            return screen.selected
        self.drive(self.now(2026, 8, 1), steps, size=(80, 12))

    def test_typed_view_fits_small_pane_and_escape_restores_shortcuts(self):
        async def steps(host, pilot):
            screen = host.screen
            await pilot.press("down", "down", "down", "down", "down", "down", "enter")
            self.assertEqual(screen.mode, "typed")
            self.assertFalse(screen.query_one("#choices").display)
            box = screen.query_one("#when")
            box.value = "jan 5"
            await pilot.pause()
            self.assertLess(box.region.bottom, 12)
            self.assertIn("Jan 5 2027", str(screen.query_one("#problem").render()))
            await pilot.press("escape")
            self.assertEqual(screen.mode, "list")
            self.assertTrue(screen.query_one("#choices").has_focus)
            self.assertNotIn("Jan 5", str(screen.query_one("#problem").render()))
            await pilot.press("2")
            await settle(pilot, lambda: host.chosen is not None, "preset dismissal")
            return host.chosen
        self.assertEqual(self.drive(self.now(), steps, size=(80, 12)),
                         holds.day_start(datetime(2026, 12, 9).date()))

    def test_calendar_escape_restores_week_shortcut(self):
        async def steps(host, pilot):
            await pilot.press("c", "escape")
            screen = host.screen
            self.assertEqual(screen.mode, "list")
            self.assertTrue(screen.query_one("#choices").has_focus)
            await pilot.press("w")
            await settle(pilot, lambda: host.chosen is not None, "week dismissal")
            return host.chosen
        self.assertEqual(self.drive(self.now(), steps, size=(80, 12)),
                         holds.day_start(datetime(2026, 12, 14).date()))

    def test_commit_rechecks_day_after_midnight(self):
        current = [self.now(2026, 12, 7)]

        async def steps(host, pilot):
            current[0] = self.now(2026, 12, 8)
            await pilot.press("1")
            await settle(pilot, lambda: host.chosen is not None, "new preset dismissal")
            return host.chosen
        self.assertEqual(self.drive(self.now(), steps, clock=lambda: current[0]),
                         holds.day_start(datetime(2026, 12, 9).date()))

    def test_typed_submit_rechecks_after_midnight(self):
        current = [self.now(2026, 12, 7)]

        async def steps(host, pilot):
            await pilot.press("down", "down", "down", "down", "down", "down", "enter")
            screen = host.screen
            screen.query_one("#when").value = "2026-12-08"
            current[0] = self.now(2026, 12, 8)
            await pilot.press("enter")
            self.assertIsNone(host.chosen)
            self.assertEqual(screen.mode, "typed")
            self.assertIn("after today", str(screen.query_one("#problem").render()))
        self.drive(self.now(), steps, clock=lambda: current[0], size=(80, 12))

    def test_relative_preview_follows_midnight_without_another_keystroke(self):
        current = [self.now()]

        async def steps(host, pilot):
            await pilot.press("d", "3", "d")
            preview = host.screen.query_one("#problem")
            self.assertIn("Thu Dec 10", str(preview.render()))
            current[0] = self.now(day=8)
            await settle(pilot, lambda: "Fri Dec 11" in str(preview.render()), "updated preview")
            await pilot.press("enter")
            return host.chosen
        self.assertEqual(self.drive(self.now(), steps, clock=lambda: current[0]),
                         holds.day_start(datetime(2026, 12, 11).date()))

    def test_first_typed_submit_after_midnight_uses_the_new_day(self):
        current = [self.now()]

        async def steps(host, pilot):
            await pilot.press("d", "3", "d")
            preview = host.screen.query_one("#problem")
            self.assertIn("Thu Dec 10", str(preview.render()))
            current[0] = self.now(day=8)
            await pilot.press("enter")
            self.assertIsNone(host.chosen)
            self.assertIn("Fri Dec 11", str(preview.render()))
            notice = host.screen.query_one("#notice")
            self.assertTrue(notice.display)
            self.assertIn("press Enter again", str(notice.render()))
            await pilot.press("enter")
            return host.chosen
        self.assertEqual(self.drive(self.now(), steps, clock=lambda: current[0]),
                         holds.day_start(datetime(2026, 12, 11).date()))

    def test_each_preset_shortcut_picks_local_day_start(self):
        for key, expected in (("1", "2026-12-08"), ("2", "2026-12-09"),
                              ("3", "2026-12-10"), ("w", "2026-12-14"), ("m", "2026-12-14")):
            async def steps(host, pilot):
                await pilot.press(key)
                await settle(pilot, lambda: host.chosen is not None, "preset dismissal")
                return host.chosen
            with self.subTest(key=key):
                self.assertEqual(self.drive(self.now(), steps), holds.day_start(datetime.fromisoformat(expected).date()))

    def test_calendar_navigation_and_enter_across_year(self):
        async def steps(host, pilot):
            await pilot.press("c")
            screen = host.screen
            self.assertEqual(screen.selected.isoformat(), "2026-12-31")
            self.assertEqual(str(screen.query_one("#month").render()), "December 2026")
            await pilot.press("pagedown")
            self.assertEqual(screen.selected.isoformat(), "2027-01-31")
            await pilot.press("pageup")
            self.assertEqual(screen.selected.isoformat(), "2026-12-31")
            await pilot.press("right")
            self.assertEqual(screen.selected.isoformat(), "2027-01-01")
            await pilot.press("down")
            self.assertEqual(screen.selected.isoformat(), "2027-01-08")
            await pilot.press("up")
            self.assertEqual(screen.selected.isoformat(), "2027-01-01")
            await pilot.press("enter")
            await settle(pilot, lambda: host.chosen is not None, "calendar dismissal")
            return host.chosen
        self.assertEqual(self.drive(self.now(2026, 12, 30), steps), holds.day_start(datetime(2027, 1, 1).date()))

    def test_calendar_clamps_short_month_and_blocks_past_days(self):
        async def steps(host, pilot):
            await pilot.press("c")
            screen = host.screen
            await pilot.press("left", "up")
            self.assertEqual(screen.selected.isoformat(), "2027-01-31")
            await pilot.press("pagedown")
            self.assertEqual(screen.selected.isoformat(), "2027-02-28")
            await pilot.press("t")
            self.assertEqual(screen.selected.isoformat(), "2027-01-31")
            await pilot.press("escape")
            self.assertEqual(screen.mode, "list")
            await pilot.press("escape")
            return host.chosen
        self.assertIsNone(self.drive(self.now(2027, 1, 30), steps))

    def test_due_date_accepts_today_by_word_or_date(self):
        for value in ("today", "20261207", "2026-12-07"):
            async def steps(host, pilot):
                await pilot.press("d", *value)
                self.assertIn("Mon Dec 7", str(host.screen.query_one("#problem").render()))
                await pilot.press("enter")
                return host.chosen
            with self.subTest(value=value):
                self.assertEqual(self.drive(self.now(), steps, allow_today=True),
                                 holds.day_start(datetime(2026, 12, 7).date()))

    def test_typed_preview_and_submit(self):
        async def steps(host, pilot):
            await pilot.press("down", "down", "down", "down", "down", "down", "enter")
            screen = host.screen
            box = screen.query_one("#when")
            box.value = "today"
            await settle(pilot, lambda: "YYYY-MM-DD" in str(screen.query_one("#problem").render()),
                         "invalid preview")
            box.value = "fri"
            await settle(pilot, lambda: "Fri Dec 11" in str(screen.query_one("#problem").render()), "preview")
            await pilot.press("enter")
            await settle(pilot, lambda: host.chosen is not None, "typed dismissal")
            return host.chosen
        self.assertEqual(self.drive(self.now(), steps), holds.day_start(datetime(2026, 12, 11).date()))

    def test_calendar_click_picks_future_day_and_refuses_today(self):
        async def steps(host, pilot):
            await pilot.press("c")
            screen = host.screen
            days = screen.query_one("#days")
            self.assertIn("*", str(days.render()))
            await pilot.click("#days", offset=(0, 1))  # December 7, today
            self.assertIsNone(host.chosen)
            await pilot.click("#days", offset=(4, 1))  # December 8
            await settle(pilot, lambda: host.chosen is not None, "clicked day")
            return host.chosen
        self.assertEqual(self.drive(self.now(), steps, datetime(2026, 12, 8).date()),
                         holds.day_start(datetime(2026, 12, 8).date()))
