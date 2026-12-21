"""The board's Settings tab: it lists the editable options, edits one in a box that refuses an invalid
value, resets it after asking, previews what Ctrl-T types, and leaves the rest of settings.toml alone."""
import asyncio
import os
import pty
import select
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from unittest import mock

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")
sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import test_app  # noqa: E402,F401  (sets FLEETWATCH_CONFIG_DIR before fleetwatch reads it)
import standin  # noqa: E402
from test_app import World, boot  # noqa: E402
from fleetwatch import app as fapp, send, settings, settings_edit, views  # noqa: E402
from textual import events  # noqa: E402
from textual.widgets import Input  # noqa: E402
from waiting import settle  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")
TAB_KEY = str(views.SETTINGS_TAB + 1)
COMMENTED = '# alex\'s settings\ntimezone = "UTC"   # keep me\n\n[jump]\n# the message\n'


class SettingsBase(unittest.TestCase):
    """A temp config folder, the stand-in fleet, and the board run in Textual's test driver."""

    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)
        self.config = tempfile.TemporaryDirectory()
        self.addCleanup(self.config.cleanup)
        env = mock.patch.dict(os.environ, {"FLEETWATCH_CONFIG_DIR": self.config.name})
        env.start()
        self.addCleanup(env.stop)
        self.path = os.path.join(self.config.name, "settings.toml")

    def put(self, text):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def text(self):
        with open(self.path, encoding="utf-8") as fh:
            return fh.read()

    def run_app(self, steps, size=(100, 30)):
        async def go():
            app = fapp.FleetwatchApp(self.w.snapshot, interval=3600, paths=self.w.paths)
            async with app.run_test(size=size) as pilot:
                await boot(app, pilot)
                await pilot.press(TAB_KEY)
                await settle(pilot, lambda: app.active == views.SETTINGS_TAB, "the Settings tab")
                return await steps(app, pilot)
        return asyncio.run(go())

    @staticmethod
    def tab_text(app):
        return app.lists[views.SETTINGS_TAB].visible_text()

    @staticmethod
    def problem(app):
        return str(app.screen.query_one("#problem").render())


class SettingsTab(SettingsBase):
    def test_the_tab_lists_the_option_its_value_and_the_file(self):
        async def steps(app, pilot):
            return self.tab_text(app), str(app.query_one("#sort%d" % views.SETTINGS_TAB).render()), app.footer_plain
        shown, note, footer = self.run_app(steps)
        self.assertIn("Review message (Ctrl-T)", shown)
        self.assertIn("default", shown)
        self.assertIn("what Ctrl-T types", shown)
        self.assertIn("settings.toml", note)
        self.assertIn("other options", note.lower())
        for hint in ("⏎ edit", "r reset", "p preview", "? help"):
            self.assertIn(hint, footer)

    def test_edit_saves_the_value_and_keeps_the_comments(self):
        self.put(COMMENTED)

        async def steps(app, pilot):
            await pilot.press("enter")
            await settle(pilot, lambda: isinstance(app.screen, fapp.SettingEditScreen), "the edit box")
            box = app.screen.query_one(Input)
            self.assertEqual(box.value, send.DEFAULT_REVIEW_MESSAGE)
            await pilot.press("ctrl+u", *"Catch me up, please.", "enter")
            await settle(pilot, lambda: not isinstance(app.screen, fapp.SettingEditScreen), "the box to close")
            await settle(pilot, lambda: "Catch me up, please." in self.tab_text(app), "the new value")
            return send.review_message()
        self.assertEqual(self.run_app(steps), ("Catch me up, please.", None))
        self.assertEqual(self.text(), COMMENTED + 'review_message = "Catch me up, please."\n')

    def test_an_invalid_value_is_refused_as_you_type_and_never_saved(self):
        self.put(COMMENTED)
        saves = []
        real = settings_edit.set_value
        spy = mock.patch.object(settings_edit, "set_value", lambda opt, value, path=None: (
            saves.append(value), real(opt, value, path))[1])
        spy.start()
        self.addCleanup(spy.stop)

        async def steps(app, pilot):
            await pilot.press("enter")
            await settle(pilot, lambda: isinstance(app.screen, fapp.SettingEditScreen), "the edit box")
            box = app.screen.query_one(Input)
            box.post_message(events.Paste("two\nlines"))
            await settle(pilot, lambda: send.ONE_LINE in self.problem(app), "the paste refusal")
            box.value = "line\u2028separator"
            await settle(pilot, lambda: send.ONE_LINE in self.problem(app), "the as-you-type refusal")
            await pilot.press("enter")
            await pilot.pause()
            still_open = isinstance(app.screen, fapp.SettingEditScreen)
            box.value = "fine now"
            await settle(pilot, lambda: self.problem(app).strip() == "", "the reason to clear")
            await pilot.press("escape")
            return still_open
        self.assertTrue(self.run_app(steps))
        self.assertEqual(saves, [], "the box must refuse before it asks the editor to save")
        self.assertEqual(self.text(), COMMENTED)

    def test_reset_asks_then_removes_the_key(self):
        self.put(COMMENTED + 'review_message = "mine"\n')

        async def steps(app, pilot):
            await settle(pilot, lambda: "mine" in self.tab_text(app), "the set value")
            await pilot.press("r")
            await settle(pilot, lambda: isinstance(app.screen, fapp.ConfirmScreen), "the question")
            await pilot.press("n")
            await settle(pilot, lambda: not isinstance(app.screen, fapp.ConfirmScreen), "the question to close")
            kept = self.text()
            await pilot.press("r")
            await settle(pilot, lambda: isinstance(app.screen, fapp.ConfirmScreen), "the question")
            await pilot.press("y")
            await settle(pilot, lambda: "mine" not in self.tab_text(app), "the default")
            return kept, self.tab_text(app)
        kept, shown = self.run_app(steps)
        self.assertIn('review_message = "mine"', kept)
        self.assertEqual(self.text(), COMMENTED)
        self.assertIn("default", shown)

    def test_preview_shows_exactly_what_ctrl_t_types(self):
        self.put('[jump]\nreview_message = "  Status check, please.  "\n')

        async def steps(app, pilot):
            await pilot.press("p")
            await settle(pilot, lambda: isinstance(app.screen, fapp.PreviewScreen), "the preview")
            return str(app.screen.query_one("#detailtext").render())
        shown = self.run_app(steps)
        self.assertIn("Status check, please.", shown)
        self.assertNotIn("  Status check", shown)

    def test_a_key_in_an_inline_table_shows_the_reason_and_edit_and_reset_refuse(self):
        inline = 'jump = { review_message = "mine" }\n'
        self.put(inline)
        reason = "review_message is set inside an inline table; edit settings.toml by hand"

        async def steps(app, pilot):
            await settle(pilot, lambda: "mine" in self.tab_text(app), "the value")
            shown = self.tab_text(app)
            said = []
            for key, screen in (("enter", fapp.SettingEditScreen), ("r", fapp.ConfirmScreen)):
                await pilot.press(key)
                await pilot.pause()
                said.append((isinstance(app.screen, screen), app.status_text))
            return shown, said
        shown, said = self.run_app(steps)
        self.assertIn(reason, " ".join(shown.split()))
        for opened, status in said:
            self.assertFalse(opened)
            self.assertIn("review_message is in an inline table", status)
            self.assertTrue(status.endswith("Nothing changed."), status)
        self.assertEqual(self.text(), inline)

    def test_an_inline_table_without_the_key_is_named_and_its_status_fits_80_columns(self):
        inline = "jump = { other = 1 }\n"
        self.put(inline)

        async def steps(app, pilot):
            await settle(pilot, lambda: "table is inline" in " ".join(self.tab_text(app).split()), "the reason")
            said = []
            for key in ("enter", "r"):
                await pilot.press(key)
                await pilot.pause()
                said.append(app.status_text)
            return " ".join(self.tab_text(app).split()), said
        shown, said = self.run_app(steps, size=(80, 24))
        self.assertIn("the [jump] table is inline; edit settings.toml by hand", shown)
        self.assertNotIn("set inside", shown)
        for status in said:
            self.assertEqual(status, "the [jump] table is inline; edit it by hand. Nothing changed.")
            self.assertLessEqual(len(status), 80 - 2)
        self.assertEqual(self.text(), inline)

    def test_the_path_line_uses_the_shared_home_folder_helper(self):
        async def steps(app, pilot):
            return str(app.query_one("#sort%d" % views.SETTINGS_TAB).render())
        with mock.patch.object(fapp.settings, "tilde", lambda path: "HOMEFORM/" + os.path.basename(path)):
            note = self.run_app(steps)
        self.assertIn("Saved in HOMEFORM/settings.toml", note)

    def test_the_path_line_shows_the_home_folder_as_a_tilde(self):
        async def steps(app, pilot):
            return str(app.query_one("#sort%d" % views.SETTINGS_TAB).render())
        home = os.path.dirname(self.config.name)
        with mock.patch.dict(os.environ, {"HOME": home, "FLEETWATCH_CONFIG_DIR": os.path.join(home, "cfg")}):
            note = self.run_app(steps)
        self.assertIn("Saved in ~/cfg/settings.toml", note)

    def test_an_unparsable_file_is_shown_and_never_written(self):
        broken = "[jump\nreview_message = 1\n"
        self.put(broken)

        async def steps(app, pilot):
            note = str(app.query_one("#sort%d" % views.SETTINGS_TAB).render())
            await pilot.press("enter")
            await pilot.pause()
            opened = isinstance(app.screen, fapp.SettingEditScreen)
            await pilot.press("r")
            await pilot.pause()
            return note, opened, isinstance(app.screen, fapp.ConfirmScreen), app.status_text
        note, opened, asked, said = self.run_app(steps)
        self.assertIn("does not parse", note)
        self.assertFalse(opened)
        self.assertFalse(asked)
        self.assertIn("does not parse", said)
        self.assertEqual(self.text(), broken)

    def test_a_change_made_in_the_file_shows_on_the_next_poll(self):
        async def steps(app, pilot):
            self.put('[jump]\nreview_message = "from an editor"\n')
            app.refresh_now()
            await settle(pilot, lambda: "from an editor" in self.tab_text(app), "the file's value")
            return True
        self.assertTrue(self.run_app(steps))


class SettingsBoardOptions(SettingsBase):
    """Stars, reset all, the board preferences and the name suffix editor on the real tab."""

    @staticmethod
    async def goto(app, pilot, key, section="board"):
        for _ in range(8):
            node = app.current.current()
            if node is not None and node.setting == (section, key):
                return
            await pilot.press("down")
        raise AssertionError("no row for %s" % key)

    @staticmethod
    def rows(app):
        """{option label: whether the row carries a star} for each option row on the tab."""
        out = {}
        for ln in app.lists[views.SETTINGS_TAB].visible_text().splitlines():
            if ln.startswith(("▸ ", "▾ ")):
                out[ln[4:].split("  ")[0]] = ln[2:4] == "* "
        return out

    def test_a_star_marks_each_option_that_differs_from_its_default(self):
        self.put('[jump]\nreview_message = "mine"\n[board]\ninterval = 5\nhorizon_days = 40\nstart_tab = "Needs"\n')

        async def steps(app, pilot):
            await settle(pilot, lambda: "mine" in self.tab_text(app), "the values")
            return self.rows(app), app.query_one(fapp.TabBar).plain
        stars, tabs = self.run_app(steps)
        self.assertEqual(stars, {"Review message (Ctrl-T)": True, "Opening tab": False,
                                 "Refresh interval (seconds)": False, "To-do look-ahead (days)": True,
                                 "Name suffixes": False})
        self.assertIn("6 Settings", tabs)
        self.assertNotIn("*", tabs)
        self.assertNotIn("6 Settings ·", tabs)

    def test_mixed_suffix_list_is_flagged_on_startup_and_refresh(self):
        self.put('[board]\nstart_tab = "settings"\nname_suffixes = [1, "Session"]\n')

        async def steps(app, pilot):
            self.assertIn("list entries must be text", self.tab_text(app))
            self.assertIn("ignored", self.tab_text(app))
            self.assertEqual(settings.name_suffixes(), ["Session"])
            app.rebuild_settings()
            await pilot.pause()
            self.assertIn("list entries must be text", self.tab_text(app))
            self.assertEqual(fapp.data.short_name("Example Session"), "Example")

        self.run_app(steps)

    def test_saving_the_default_while_the_key_is_unset_writes_nothing_and_shows_no_star(self):
        self.put(COMMENTED)

        async def steps(app, pilot):
            await self.goto(app, pilot, "interval")
            await pilot.press("enter")
            await settle(pilot, lambda: isinstance(app.screen, fapp.SettingEditScreen), "the edit box")
            self.assertEqual(app.screen.query_one(Input).value, "5")
            await pilot.press("enter")
            await settle(pilot, lambda: not isinstance(app.screen, fapp.SettingEditScreen), "the box to close")
            return app.status_text, self.rows(app)
        said, stars = self.run_app(steps)
        self.assertIn("that is the default", said)
        self.assertFalse(any(stars.values()))
        self.assertEqual(self.text(), COMMENTED)

    def test_a_value_the_box_refuses_is_never_saved(self):
        self.put(COMMENTED)

        async def steps(app, pilot):
            await self.goto(app, pilot, "horizon_days")
            await pilot.press("enter")
            await settle(pilot, lambda: isinstance(app.screen, fapp.SettingEditScreen), "the edit box")
            await pilot.press("ctrl+u", "0")
            await settle(pilot, lambda: "1 to 3650, or all" in self.problem(app), "the range refusal")
            await pilot.press("enter")
            await pilot.pause()
            return isinstance(app.screen, fapp.SettingEditScreen)
        self.assertTrue(self.run_app(steps))
        self.assertEqual(self.text(), COMMENTED)

    def test_the_look_ahead_shows_all_by_default_saves_a_number_or_all_and_resets_to_all(self):
        self.put(COMMENTED)

        async def steps(app, pilot):
            await self.goto(app, pilot, "horizon_days")
            shown = self.tab_text(app)
            await pilot.press("enter")
            await settle(pilot, lambda: isinstance(app.screen, fapp.SettingEditScreen), "the edit box")
            self.assertEqual(app.screen.query_one(Input).value, "all")
            await pilot.press("ctrl+u", *"ALL", "enter")
            await settle(pilot, lambda: not isinstance(app.screen, fapp.SettingEditScreen), "the box to close")
            said = app.status_text
            untouched = self.text()
            await pilot.press("enter")
            await settle(pilot, lambda: isinstance(app.screen, fapp.SettingEditScreen), "the edit box")
            await pilot.press("ctrl+u", "7", "enter")
            await settle(pilot, lambda: self.rows(app).get("To-do look-ahead (days)"), "the star")
            saved = self.text()
            await pilot.press("r")
            await settle(pilot, lambda: isinstance(app.screen, fapp.ConfirmScreen), "the question")
            await pilot.press("y")
            await settle(pilot, lambda: not self.rows(app).get("To-do look-ahead (days)"), "the star to go")
            return shown, said, untouched, saved
        shown, said, untouched, saved = self.run_app(steps)
        self.assertIn("To-do look-ahead (days) all Your to-dos hides", " ".join(shown.split()))
        self.assertIn("that is the default", said)
        self.assertEqual(untouched, COMMENTED)
        self.assertEqual(saved, COMMENTED + "\n[board]\nhorizon_days = 7\n")
        self.assertEqual(self.text(), COMMENTED + "\n[board]\n")

    def test_the_to_dos_tab_says_how_many_to_dos_the_look_ahead_hides_and_the_counts_follow(self):
        def loader():
            snap = self.w.snapshot()
            sections, stale, warnings = standin.collect_view(self.w.paths, show_all=True)
            return fapp.Snapshot(sections, stale, standin.NOW, warnings, 21, look_ahead=settings.look_ahead_days())

        async def go():
            app = fapp.FleetwatchApp(loader, interval=3600, paths=self.w.paths)
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                note = lambda: str(app.query_one("#sort1").render())  # noqa: E731
                full, full_note = app.tab_counts()[1], note()
                self.put("[board]\nhorizon_days = 7\n")
                app.refresh_now()
                await settle(pilot, lambda: "hidden by look-ahead" in note(), "the hidden note")
                return full, full_note, app.tab_counts()[1], note(), len(app.lists[1].visible_text().splitlines())
        full, full_note, fewer, hidden_note, _ = asyncio.run(go())
        self.assertNotIn("look-ahead", full_note)
        self.assertEqual(fewer, full - 3)
        self.assertIn("3 later to-dos hidden by look-ahead", hidden_note)

    def test_editing_a_number_saves_it_with_a_star_and_resetting_it_removes_it(self):
        self.put(COMMENTED)

        async def steps(app, pilot):
            await self.goto(app, pilot, "interval")
            await pilot.press("enter")
            await settle(pilot, lambda: isinstance(app.screen, fapp.SettingEditScreen), "the edit box")
            await pilot.press("ctrl+u", "1", "2", "enter")
            await settle(pilot, lambda: not isinstance(app.screen, fapp.SettingEditScreen), "the box to close")
            await settle(pilot, lambda: self.rows(app).get("Refresh interval (seconds)"), "the star")
            saved = self.text()
            await pilot.press("r")
            await settle(pilot, lambda: isinstance(app.screen, fapp.ConfirmScreen), "the question")
            await pilot.press("y")
            await settle(pilot, lambda: not self.rows(app).get("Refresh interval (seconds)"), "the star to go")
            return saved
        saved = self.run_app(steps)
        self.assertEqual(saved, COMMENTED + "\n[board]\ninterval = 12\n")
        self.assertEqual(self.text(), COMMENTED + "\n[board]\n")

    def test_reset_all_names_the_options_asks_and_removes_only_the_managed_keys(self):
        start = ('# alex\'s settings\ntimezone = "UTC"   # keep me\n\n[board]\n# wait\ninterval = 9\nunrelated = 1\n'
                 'name_suffixes = ["Team"]\n\n[jump]\nreview_message = "mine"\n\n[send]\nhelpers = ["docker"]\n')
        self.put(start)

        async def steps(app, pilot):
            await settle(pilot, lambda: "mine" in self.tab_text(app), "the values")
            await pilot.press("R")
            await settle(pilot, lambda: isinstance(app.screen, fapp.ConfirmScreen), "the question")
            asked = " ".join(str(w.render()) for w in app.screen.query("Static"))
            await pilot.press("n")
            await settle(pilot, lambda: not isinstance(app.screen, fapp.ConfirmScreen), "the question to close")
            kept = self.text()
            await pilot.press("R")
            await settle(pilot, lambda: isinstance(app.screen, fapp.ConfirmScreen), "the question")
            await pilot.press("y")
            await settle(pilot, lambda: "mine" not in self.tab_text(app), "the defaults")
            return asked, kept, app.status_text, self.rows(app)
        asked, kept, said, stars = self.run_app(steps)
        for name in ("[jump] review_message", "[board] interval", "[board] name_suffixes"):
            self.assertIn(name, asked)
        self.assertNotIn("unrelated", asked)
        self.assertNotIn("timezone", asked)
        self.assertEqual(kept, start)
        self.assertIn("reset 3 options", said)
        self.assertFalse(any(stars.values()))
        self.assertEqual(self.text(), '# alex\'s settings\ntimezone = "UTC"   # keep me\n\n[board]\n# wait\n'
                                      'unrelated = 1\n\n[jump]\n\n[send]\nhelpers = ["docker"]\n')

    def test_reset_all_with_nothing_set_says_so_and_asks_nothing(self):
        self.put(COMMENTED)

        async def steps(app, pilot):
            await pilot.press("R")
            await pilot.pause()
            return isinstance(app.screen, fapp.ConfirmScreen), app.status_text
        asked, said = self.run_app(steps)
        self.assertFalse(asked)
        self.assertIn("already the default", said)
        self.assertEqual(self.text(), COMMENTED)

    def test_reset_all_leaves_an_inline_table_alone_and_says_so(self):
        text = 'board = { interval = 9 }\n[jump]\nreview_message = "mine"\n'
        self.put(text)

        async def steps(app, pilot):
            await settle(pilot, lambda: "mine" in self.tab_text(app), "the values")
            await pilot.press("R")
            await settle(pilot, lambda: isinstance(app.screen, fapp.ConfirmScreen), "the question")
            asked = " ".join(str(w.render()) for w in app.screen.query("Static"))
            await pilot.press("y")
            await settle(pilot, lambda: "mine" not in self.tab_text(app), "the reset")
            return asked, app.status_text
        asked, said = self.run_app(steps)
        self.assertIn("Left alone, held in an inline table: [board] interval", asked)
        self.assertIn("left interval", said)
        self.assertEqual(self.text(), 'board = { interval = 9 }\n[jump]\n')

    def test_reset_all_on_another_tab_points_at_the_settings_tab(self):
        async def go():
            app = fapp.FleetwatchApp(self.w.snapshot, interval=3600, paths=self.w.paths)
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                await pilot.press("R")
                await pilot.pause()
                return app.status_text, isinstance(app.screen, fapp.ConfirmScreen)
        said, asked = asyncio.run(go())
        self.assertIn("Settings tab (6)", said)
        self.assertFalse(asked)

    def open_words(self, steps):
        async def inner(app, pilot):
            await self.goto(app, pilot, "name_suffixes")
            await pilot.press("enter")
            await settle(pilot, lambda: isinstance(app.screen, fapp.SettingListScreen), "the list editor")
            return await steps(app, pilot)
        return self.run_app(inner)

    @staticmethod
    def names(app):
        return str(app.screen.query_one("#names").render())

    def test_the_word_editor_previews_the_board_names_validates_and_saves_with_ctrl_s(self):
        self.put(COMMENTED)

        async def steps(app, pilot):
            before = [x["name"] for x in app.snapshot.view["rows"]]
            box = app.screen.query_one("#words")
            self.assertEqual(box.text, "")
            await pilot.press(*"Session", "enter")
            await settle(pilot, lambda: "->" in self.names(app) or "(no change)" in self.names(app), "a preview")
            trimmed = self.names(app)
            await pilot.press(*"Bad Word")
            await settle(pilot, lambda: "one word per line" in self.problem(app), "the space refusal")
            refused = self.problem(app), self.names(app)
            await pilot.press("ctrl+s")
            await pilot.pause()
            still_open = isinstance(app.screen, fapp.SettingListScreen)
            await pilot.press(*[ "backspace"] * 8)
            await settle(pilot, lambda: self.problem(app).strip() == "", "the reason to clear")
            await pilot.press("ctrl+s")
            await settle(pilot, lambda: not isinstance(app.screen, fapp.SettingListScreen), "the editor to close")
            return before, trimmed, refused, still_open, app.status_text
        before, trimmed, refused, still_open, said = self.open_words(steps)
        self.assertTrue(before)
        self.assertIn("Your to-dos and in --once timelines", trimmed)
        self.assertIn("Bad Word", refused[0])
        self.assertIn("No preview", refused[1])
        self.assertTrue(still_open)
        self.assertIn("saved [board] name_suffixes", said)
        self.assertEqual(self.text(), COMMENTED + '\n[board]\nname_suffixes = ["Session"]\n')

    def test_the_preview_shows_names_cut_and_the_ones_that_are_not(self):
        rows = views.name_preview(["Billing Team", "Docs Assistant", "Docs Assistant", "Ops Team"], ["Team"])
        self.assertEqual(rows, [("Billing Team", "Billing", True), ("Ops Team", "Ops", True),
                                ("Docs Assistant", "Docs Assistant", False)])
        self.assertEqual(views.name_preview(["A Team", "B Team", "C Team"], ["Team"], limit=2),
                         [("A Team", "A", True), ("B Team", "B", True)])
        self.assertEqual(views.name_preview([], ["Team"]), [])

    def test_p_on_the_name_suffix_row_previews_the_saved_words(self):
        self.put('[board]\nname_suffixes = ["Session"]\n')

        async def steps(app, pilot):
            await self.goto(app, pilot, "name_suffixes")
            await pilot.press("p")
            await settle(pilot, lambda: isinstance(app.screen, fapp.PreviewScreen), "the preview")
            return str(app.screen.query_one("#detailtext").render())
        shown = self.run_app(steps)
        self.assertIn("with the saved words", shown)
        self.assertIn("->", shown)

    def test_the_board_opens_on_the_start_tab(self):
        for text, want in (("", 0), ('[board]\nstart_tab = "sessions"\n', 2), ('[board]\nstart_tab = "Settings"\n', 5),
                           ('[board]\nstart_tab = "nowhere"\n', 0)):
            self.put(text)
            with self.subTest(text=text):
                async def go():
                    app = fapp.FleetwatchApp(self.w.snapshot, interval=3600, paths=self.w.paths)
                    async with app.run_test(size=(100, 30)) as pilot:
                        await boot(app, pilot)
                        return app.active, app.query_one(fapp.TabBar).active, app.focused is app.lists[app.active]
                self.assertEqual(asyncio.run(go()), (want, want, True))

    def test_the_refresh_interval_follows_the_file_and_a_pinned_one_does_not(self):
        async def go(interval):
            app = fapp.FleetwatchApp(self.w.snapshot, interval=interval, paths=self.w.paths)
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                first = app.interval
                self.put("[board]\ninterval = 17\n")
                app.refresh_now()
                await pilot.pause()
                return first, app.interval
        self.put("[board]\ninterval = 9\n")
        self.assertEqual(asyncio.run(go(None)), (9.0, 17.0))
        self.put("[board]\ninterval = 9\n")
        self.assertEqual(asyncio.run(go(3600)), (3600, 3600))

    def test_every_new_key_is_in_the_hint_line_and_the_help(self):
        async def steps(app, pilot):
            return app.footer_plain
        for size in ((80, 24), (100, 30)):
            footer = self.run_app(steps, size=size)
            self.assertIn("R reset all", footer, size)
            self.assertIn("? help", footer, size)
            self.assertLessEqual(len(footer), size[0] - 2)
        help_text = "\n".join(fapp.help_lines(100))
        self.assertIn("Ctrl-S saves", help_text)


class SettingsTabPty(unittest.TestCase):
    """The real board in a pseudo-terminal: open the tab, edit, see the new value, reset."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        paths = standin.build(tmp.name)
        self.config = os.path.join(tmp.name, "config")
        os.makedirs(self.config)
        self.path = os.path.join(self.config, "settings.toml")
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(COMMENTED)
        self.env = dict(os.environ, FLEETWATCH_AGENTS_CMD=paths["command"], FLEETWATCH_PS_CMD="true",
                        FLEETWATCH_SESSIONS_DIR=paths["sessions"], FLEETWATCH_JOBS_DIR=paths["jobs"],
                        FLEETWATCH_STATUS_DIR=paths["status"], FLEETWATCH_OSASCRIPT="false",
                        FLEETWATCH_TTY_CMD="true", FLEETWATCH_PROJECTS_DIR=paths["projects"],
                        FLEETWATCH_ARCHIVE_DIR=os.path.join(tmp.name, "archive"),
                        FLEETWATCH_CONFIG_DIR=self.config, HOME=os.path.join(tmp.name, "home"),
                        XDG_DATA_HOME=os.path.join(tmp.name, "data"), XDG_STATE_HOME=os.path.join(tmp.name, "state"),
                        TERM="xterm-256color", COLUMNS="80", LINES="24", PYTHONIOENCODING="utf-8")

    def test_open_edit_see_reset(self):
        master, slave = pty.openpty()
        proc = subprocess.Popen([sys.executable, "-m", "fleetwatch", "--interval", "1"], env=self.env, cwd=ROOT,
                                stdin=slave, stdout=slave, stderr=slave, close_fds=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        out = bytearray()

        def pump(until, timeout=20):
            end = time.time() + timeout
            while time.time() < end:
                if select.select([master], [], [], 0.1)[0]:
                    out.extend(os.read(master, 65536))
                if until():
                    return True
            return False

        def keys(data):
            # One key per write, as a person types: a burst can arrive in one read and be taken as a paste.
            for b in data:
                os.write(master, bytes([b]))
                pump(lambda: False, 0.03)

        def screen_has(text):
            return lambda: text.encode() in out

        def file_has(text, present=True):
            def check():
                with open(self.path, encoding="utf-8") as fh:
                    return (text in fh.read()) == present
            return check
        try:
            self.assertTrue(pump(screen_has("Stuck Session")), out[-400:])
            keys(TAB_KEY.encode())
            self.assertTrue(pump(screen_has("Review message")), out[-400:])
            keys(b"\r")
            self.assertTrue(pump(screen_has("Enter saves")), out[-400:])
            keys(b"\x15Ping from the pty.\r")
            self.assertTrue(pump(file_has('review_message = "Ping from the pty."')), out[-400:])
            del out[:]
            self.assertTrue(pump(screen_has("Ping from the pty.")), out[-400:])
            keys(b"r")
            self.assertTrue(pump(screen_has("Reset")), out[-400:])
            keys(b"y")
            self.assertTrue(pump(file_has("review_message", present=False)), out[-400:])
            keys(b"q")
            self.assertEqual(proc.wait(timeout=15), 0)
        finally:
            os.close(master)
            os.close(slave)
        with open(self.path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), COMMENTED)
        self.assertEqual(tomllib.loads(COMMENTED)["timezone"], "UTC")
        self.assertIsNone(settings_edit.read(self.path)[1])


if __name__ == "__main__":
    unittest.main()
