"""Journey J5: snoozing a to-do with a typed date, across a date change, then backing out.

On the board (Textual's pilot): S on a to-do, choose "a date…", click the date preview, type
`tomorrow`, Enter: the typed keys reach the input and the preview names the date that saves.
Then the picker open across midnight (an injected clock): whatever saves is the date the preview
showed. Then the backout from the command line, `status todo edit ID --unsnooze`. Plan rows L2-13,
L2-14, L2-16, L2-18 and the "Snooze picker and typed dates" recovery path.
"""
import asyncio
import atexit
import os
import re
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta

_CONFIG = tempfile.TemporaryDirectory()
atexit.register(_CONFIG.cleanup)
os.environ["FLEETWATCH_CONFIG_DIR"] = _CONFIG.name
os.environ["FLEETWATCH_NO_MIGRATE"] = "1"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from tests.fixtures.messy import board as B  # noqa: E402
from tests.fixtures.messy import harness as H  # noqa: E402
from tests.fixtures.messy import status_corpus as C  # noqa: E402

from textual.app import App  # noqa: E402

from fleetwatch import app as fapp, data, holds  # noqa: E402


class ModuleIsolation(unittest.TestCase):
    def test_uses_private_config_without_migration(self):
        self.assertTrue(os.environ.get("FLEETWATCH_CONFIG_DIR"))
        self.assertEqual(os.environ.get("FLEETWATCH_NO_MIGRATE"), "1")
        self.assertNotEqual(os.path.realpath(os.environ["FLEETWATCH_CONFIG_DIR"]),
                            os.path.realpath(os.path.join(os.path.expanduser("~"), ".config", "fleetwatch")))

NAME, FILE, ITEM = "Widget Docs", "widget-docs.json", "aaaa0001"
WHAT = "Review the widget guide"
DOWNS_TO_TYPED = 6          # the five presets, then the calendar, then "a date…"


def preview(screen):
    return str(screen.query_one("#problem").render())


def named_day(text, today):
    """The date a preview like "→ Tue Dec 15" or "→ Fri Jan 1 2027" names, or None."""
    match = re.search(r"([A-Z][a-z]{2}) ([A-Z][a-z]{2}) (\d{1,2})(?: (\d{4}))?", text)
    if not match:
        return None
    month = datetime.strptime(match[2], "%b").month
    year = int(match[4]) if match[4] else today.year
    return date(year, month, int(match[3]))


class PickerHost(App):
    def __init__(self, now, clock):
        super().__init__()
        self.now, self.clock, self.chosen = now, clock, None

    def on_mount(self):
        self.push_screen(fapp.SnoozeScreen(WHAT, self.now, clock=self.clock), self._chosen)

    def _chosen(self, value):
        self.chosen = value


class SnoozeJourney(unittest.TestCase):
    def setUp(self):
        self.h = H.Home(self)
        self.h.live(self, NAME, H.BBBB)
        self.h.status_file(FILE, C.status_doc(NAME, H.BBBB, upcoming=[
            {"id": ITEM, "what": WHAT, "due": "2027-03-01", "kind": "todo"}]))

    def item(self):
        return self.h.read_status(FILE)["upcoming"][0]

    def test_board_click_type_save_then_cli_backout(self):
        async def run():
            board = B.open_board(self.h)
            async with board.run_test(size=(120, 40)) as pilot:
                await B.first_scan(board, pilot)
                await pilot.press("2")
                node = B.todo_node(board, WHAT)
                self.assertIsNotNone(node)
                board.lists[1].move_to(node.key)
                await pilot.press("S")
                await B.settle(pilot, lambda: isinstance(board.screen, fapp.SnoozeScreen), "the picker")
                screen = board.screen
                await pilot.press(*["down"] * DOWNS_TO_TYPED, "enter")
                await B.settle(pilot, lambda: screen.query_one("#typed").display, "the typed view")
                await pilot.click("#problem")                    # the likely mistake
                for key in "tomorrow":
                    await pilot.press(key)
                await pilot.pause()
                typed = screen.query_one("#when").value
                shown = preview(screen)
                await pilot.press("enter")
                for _ in range(100):                             # up to five seconds for the save
                    if not isinstance(board.screen, fapp.SnoozeScreen):
                        break
                    await pilot.pause(0.05)
                return typed, shown
        with B.in_home(self.h):
            typed, shown = asyncio.run(run())
        self.assertEqual(typed, "tomorrow", "typed keys must reach the input after a click on the preview")
        today = datetime.now(holds.LOCAL_TZ).date()
        self.assertEqual(named_day(shown, today), today + timedelta(days=1), "preview: %r" % shown)
        self.assertEqual(self.item().get("snoozed_until"), (today + timedelta(days=1)).isoformat(),
                         "the saved date is the one the preview named")
        backout = self.h.as_session(NAME, H.BBBB, "status", "todo", "edit", ITEM, "--unsnooze")
        self.assertEqual(backout.returncode, 0, backout.stderr)
        self.assertNotIn("snoozed_until", self.item(), "the backout clears the snooze")

    def test_picker_open_across_midnight_saves_what_the_preview_shows(self):
        opened = datetime(2026, 12, 14, 23, 59, 30, tzinfo=data.LOCAL_TZ).timestamp()
        clock = {"now": opened}

        async def run():
            host = PickerHost(opened, lambda: clock["now"])
            async with host.run_test(size=(80, 24)) as pilot:
                await B.settle(pilot, lambda: isinstance(host.screen, fapp.SnoozeScreen), "the picker")
                screen = host.screen
                await pilot.press(*["down"] * DOWNS_TO_TYPED, "enter")
                await B.settle(pilot, lambda: screen.query_one("#typed").display, "the typed view")
                for key in "3d":
                    await pilot.press(key)
                await pilot.pause()
                clock["now"] = opened + 120                     # past midnight, picker still open
                shown = []
                for _ in range(2):
                    shown.append(preview(screen))
                    await pilot.press("enter")
                    await pilot.pause()
                    if host.chosen is not None:
                        break
                return shown, host.chosen
        shown, chosen = asyncio.run(run())
        self.assertIsNotNone(chosen, "two Enters did not save a date: %r" % shown)
        saved = datetime.fromtimestamp(chosen, holds.LOCAL_TZ).date()
        last = named_day(shown[-1], saved)
        self.assertEqual(saved, last, "saved %s while the preview showed %r" % (saved, shown[-1]))
        self.assertGreater(saved, date(2026, 12, 15), "a snooze lands after the day it is saved on")


if __name__ == "__main__":
    unittest.main()
