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
from fleetwatch import app as fapp, send, settings_edit, views  # noqa: E402
from textual import events  # noqa: E402
from textual.widgets import Input  # noqa: E402
from waiting import settle  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")
TAB_KEY = str(views.SETTINGS_TAB + 1)
COMMENTED = '# alex\'s settings\ntimezone = "UTC"   # keep me\n\n[jump]\n# the message\n'


class SettingsTab(unittest.TestCase):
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
