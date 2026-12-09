"""Every key the board binds is discoverable: from the hint line of each tab, or from the help `?` opens."""
import asyncio
import os
import sys
import unittest

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")
sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import test_app  # noqa: E402,F401  (sets FLEETWATCH_CONFIG_DIR before fleetwatch reads it)
from test_app import World, boot  # noqa: E402
from fleetwatch import app as fapp, views  # noqa: E402
from waiting import settle  # noqa: E402

# What the help calls each binding. A new binding needs an entry here, and the entry has to be found in the
# help text, so a key added with neither a hint nor a help line fails the suite.
HELP_NAME = {
    "1": "1 to 6", "2": "1 to 6", "3": "1 to 6", "4": "1 to 6", "5": "1 to 6", "6": "1 to 6",
    "y": "y", "tab": "Tab", "shift+tab": "Shift-Tab", "up,k": "up/down, j/k", "down,j": "up/down, j/k",
    "home": "Home", "end": "End", "pageup": "PgUp", "pagedown": "PgDn",
    "enter": "Enter, g", "g": "Enter, g", "t": "t", "ctrl+t": "Ctrl-T", "slash": "/", "ctrl+k": "Ctrl-K",
    "space": "Space", "right,l": "right arrow", "left,h": "left arrow", "z": "z", "e": "e / c", "c": "e / c",
    "s": "s", "f": "f", "G": "G", "m": "m", "P": "P", "p": "p", "u": "u", "S": "S", "x": "x", "v": "v", "i": "i", "o": "o",
    "r": "r", "R": "R", "H": "hide or unhide the highlighted session", "U": "show or hide hidden sessions", "question_mark": "?", "q": "q, Ctrl-C", "ctrl+c": "q, Ctrl-C",
}
# Keys a tab's hint line must show at 80 columns and up; the help (`?`, always on the line) names the rest.
EVERY_TAB = ("⌃K", "?", "q")
ROW_TABS = ("⏎", "⌃T", "t", "/")
TODO_TABS_AT_100 = ("S", "x")      # snooze and done work on Needs you and Your to-dos
CONVERT_AT_100 = ("v",)  # convert, on Your to-dos while nothing is held; Needs you drops it for its filter
SETTINGS_TAB = ("⏎", "r", "R", "p")     # edit, reset, reset all and preview, at every width
SIZES = ((80, 24), (100, 30))
HINT_KEY_IN_HELP = {"⏎": "Enter", "␣": "Space", "⌃K": "Ctrl-K", "⌃T": "Ctrl-T", "⌃⇧F": "Ctrl-Shift-F"}


class Bindings(unittest.TestCase):
    def help_text(self):
        return "\n".join(fapp.help_lines(100))

    def test_every_binding_is_named_in_the_help(self):
        keys = {b.key for b in fapp.FleetwatchApp.BINDINGS}
        self.assertEqual(keys - set(HELP_NAME), set(), "a binding with no entry in HELP_NAME; add it, and a help line")
        text = self.help_text()
        for key in sorted(keys):
            self.assertIn(HELP_NAME[key], text, "the help never names the %s key" % key)

    def test_the_hint_line_of_every_tab_points_at_the_help(self):
        for hints in (fapp.HINTS, fapp.TODO_HINTS, fapp.TODO_HINTS_HELD, fapp.NEEDS_HINTS,
                      fapp.NEEDS_HINTS_HELD, fapp.RESUME_HINTS, fapp.HOTKEY_RESUME_HINTS, fapp.INDEX_HINTS,
                      fapp.SETTINGS_HINTS):
            self.assertIn(("?", "help"), hints)

    def test_the_help_has_a_section_for_each_settings_key(self):
        lines = fapp.help_lines(100)
        start = next(i for i, ln in enumerate(lines) if ln.startswith("On the Settings tab (6)"))
        section = "\n".join(lines[start:start + 16])
        for key, what in (("Enter", "edit"), ("r", "reset"), ("R", "reset all"), ("p", "preview"),
                          ("\\*", "beside an option")):
            self.assertRegex(section, r"\n  %s +%s" % (key, what))
        self.assertIn("Ctrl-S saves", section)     # the list editor's save key lives only in its box and here

    def test_every_hint_names_a_key_the_help_names(self):
        text = self.help_text()
        for hints in (fapp.HINTS, fapp.TODO_HINTS, fapp.NEEDS_HINTS, fapp.RESUME_HINTS,
                      fapp.INDEX_HINTS, fapp.SETTINGS_HINTS):
            for key, _ in hints:
                self.assertIn(HINT_KEY_IN_HELP.get(key, key), text, key)


class Footer(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)

    def check_tab_keys(self, with_hold=False):
        async def go():
            for size in SIZES:
                app = fapp.FleetwatchApp(self.w.snapshot, interval=3600, paths=self.w.paths)
                if with_hold:
                    key = next(key for key in self.w.snapshot().view["item_keys"] if key.startswith("s1:"))
                    app.holds.done([key])
                async with app.run_test(size=size) as pilot:
                    await boot(app, pilot)
                    if with_hold:
                        self.assertEqual(app.holds.counts(app.snapshot.view["held"], app.snapshot.now), (0, 1))
                    await settle(pilot, lambda: app.resume_data is not None, "the resume data")
                    for tab in range(len(views.TAB_TITLES)):
                        await pilot.press(str(tab + 1))
                        await settle(pilot, lambda: app.active == tab, "tab %d" % (tab + 1))
                        await pilot.pause()
                        with self.subTest(size=size, tab=tab):
                            text = app.footer_plain
                            self.assertLessEqual(len(text), size[0] - 2, (size, tab, text))
                            wanted = EVERY_TAB + (ROW_TABS if tab < views.RESUME_TAB else ())
                            if size[0] >= 100 and tab in (0, views.TODO_TAB):
                                wanted += TODO_TABS_AT_100
                            if size[0] >= 100 and tab == views.TODO_TAB and not with_hold:
                                wanted += CONVERT_AT_100
                            if tab == views.SETTINGS_TAB:
                                wanted += SETTINGS_TAB
                            keys = {hint.split(" ")[0] for hint in text.split("  ")}
                            self.assertFalse(set(wanted) - keys, "tab %d at %s: %r" % (tab + 1, size, text))
                            if tab in (0, views.TODO_TAB):
                                self.assertEqual("u" in keys, with_hold,
                                                 "u (show held) on tab %d at %s: %r" % (tab + 1, size, text))
        asyncio.run(go())

    def test_each_tab_shows_its_keys_at_80_and_100_columns(self):
        self.check_tab_keys()

    def test_a_hold_leaves_the_tab_keys_visible_at_80_and_100_columns(self):
        self.check_tab_keys(with_hold=True)


class JumpWindow(unittest.TestCase):
    def test_the_placeholder_shows_ctrl_t_at_80_columns(self):
        # The jump window's input is the window width less its border and padding.
        self.assertLessEqual(len(fapp.FindScreen.PLACEHOLDER), 80 - 10)
        self.assertIn("Ctrl-T", fapp.FindScreen.PLACEHOLDER)
        self.assertIn("Enter", fapp.FindScreen.PLACEHOLDER)


if __name__ == "__main__":
    unittest.main()
