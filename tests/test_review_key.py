"""Ctrl-T: send a session the review message, then jump to it. In the live-session finder (Ctrl-K, and
`fleetwatch jump`) and on a session row of the board."""
import asyncio
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import test_app  # noqa: E402,F401  (sets FLEETWATCH_CONFIG_DIR before fleetwatch reads it)
from test_app import TTY, World, boot  # noqa: E402
from fleetwatch import app as fapp, iterm, send  # noqa: E402
from waiting import settle  # noqa: E402

REFUSAL = "Stuck Session is at a prompt; answer it in its tab"


class Review(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)
        self.config = tempfile.TemporaryDirectory()
        self.addCleanup(self.config.cleanup)
        env = mock.patch.dict(os.environ, {"FLEETWATCH_CONFIG_DIR": self.config.name})
        env.start()
        self.addCleanup(env.stop)
        self.events = []            # ("send", sid, text) and ("jump", tty), in the order they happened
        self.refusal = None

        def deliver(name, pid, sid, tty, text, paths):
            self.events.append(("send", sid, text))
            return (False, self.refusal) if self.refusal else (True, "")

        def osascript(script, args=()):
            self.events.append(("jump", list(args)[0]))
            return True, "ok"
        for patch in (mock.patch.object(send, "deliver", deliver), mock.patch.object(iterm, "osascript", osascript)):
            patch.start()
            self.addCleanup(patch.stop)

    def settings(self, text):
        with open(os.path.join(self.config.name, "settings.toml"), "w") as fh:
            fh.write(text)

    def jump_app(self):
        return fapp.JumpApp(self.w.snapshot, paths=self.w.paths)

    async def pick(self, app, pilot, query="robin"):
        await settle(pilot, lambda: app.loaded and app.screen.shown, "the finder rows")
        for ch in query:
            await pilot.press(ch)
        await settle(pilot, lambda: [e["name"] for e in app.screen.shown] == ["Stuck Session"], "the filter")

    def note(self, app):
        return str(app.screen.query_one("#note").render())


class FinderKey(Review):
    def test_ctrl_t_sends_the_message_to_the_highlighted_session_then_jumps_and_exits(self):
        async def go():
            app = self.jump_app()
            async with app.run_test(size=(100, 30)) as pilot:
                await self.pick(app, pilot)
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: app._exit, "the exit")
        asyncio.run(go())
        self.assertEqual(self.events, [("send", "s1", send.DEFAULT_REVIEW_MESSAGE), ("jump", TTY)])

    def test_the_default_message_asks_for_questions_and_to_dos_one_at_a_time(self):
        text = send.DEFAULT_REVIEW_MESSAGE
        self.assertIsNone(send.check_text(text))
        for part in ("pending questions", "overdue and upcoming to-dos", "one at a time", "AskUserQuestion"):
            self.assertIn(part, text)
        self.assertNotIn("—", text)
        self.assertEqual(send.review_message(), (text, None))

    def test_a_configured_message_is_sent_and_is_read_again_each_time(self):
        self.settings('[jump]\nreview_message = "Walk me through your blockers."\n')

        async def go():
            app = self.jump_app()
            async with app.run_test(size=(100, 30)) as pilot:
                await self.pick(app, pilot)
                self.settings('[jump]\nreview_message = "Walk me through your open items."\n')
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: app._exit, "the exit")
        asyncio.run(go())
        self.assertEqual(self.events[0], ("send", "s1", "Walk me through your open items."))

    def test_an_invalid_setting_falls_back_to_the_default_and_is_reported(self):
        for value in ("5", '""', '"   "', '"two\\nlines"', '["a"]'):
            with self.subTest(value=value):
                self.settings("[jump]\nreview_message = %s\n" % value)
                text, warning = send.review_message()
                self.assertEqual(text, send.DEFAULT_REVIEW_MESSAGE)
                self.assertIn("[jump] review_message", warning)
                self.assertIn("using the default", warning)
        self.settings('[jump]\nreview_message = "ok"\n')
        self.assertEqual(send.review_message(), ("ok", None))

    def test_the_finder_says_so_when_the_setting_is_invalid_and_sends_the_default(self):
        self.refusal = REFUSAL                    # a refusal keeps the window open so the note can be read
        self.settings("[jump]\nreview_message = 7\n")

        async def go():
            app = self.jump_app()
            async with app.run_test(size=(100, 30)) as pilot:
                await self.pick(app, pilot)
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: "using the default" in self.note(app), "the report")
        asyncio.run(go())
        self.assertEqual(self.events[0], ("send", "s1", send.DEFAULT_REVIEW_MESSAGE))

    def test_a_refused_send_still_jumps_and_the_finder_says_why(self):
        self.refusal = REFUSAL

        async def go():
            app = self.jump_app()
            async with app.run_test(size=(100, 30)) as pilot:
                await self.pick(app, pilot)
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: REFUSAL in self.note(app), "the reason")
                self.assertIn("not sent", self.note(app))
        asyncio.run(go())
        self.assertEqual([e[0] for e in self.events], ["send", "jump"])

    def test_enter_stays_a_plain_jump(self):
        async def go():
            app = self.jump_app()
            async with app.run_test(size=(100, 30)) as pilot:
                await self.pick(app, pilot)
                await pilot.press("enter")
                await settle(pilot, lambda: app._exit, "the exit")
        asyncio.run(go())
        self.assertEqual(self.events, [("jump", TTY)])

    def test_a_session_that_cannot_be_jumped_to_gets_nothing_typed(self):
        async def go():
            app = self.jump_app()
            async with app.run_test(size=(100, 30)) as pilot:
                await settle(pilot, lambda: app.loaded and app.screen.shown, "the finder rows")
                for ch in "piper":
                    await pilot.press(ch)
                await settle(pilot, lambda: [e["status"] for e in app.screen.shown][:1] == ["not in iTerm"], "the filter")
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: "not running" in self.note(app), "the reason")
                self.assertFalse(app._exit)
        asyncio.run(go())
        self.assertEqual(self.events, [])


class BoardKey(Review):
    def board(self):
        return fapp.FleetwatchApp(self.w.snapshot, interval=3600, paths=self.w.paths)

    async def to_stuck_row(self, app, pilot):
        app.current.set_all(True)
        app.current.move_to(app.current._order[0])
        for _ in range(len(app.current._order)):
            node = app.current.current()
            if node is not None and node.session == "Stuck Session" and node.tell and node.question is None:
                return
            await pilot.press("down")
        self.fail("no Stuck Session row")

    def test_ctrl_t_in_the_boards_finder_sends_then_jumps_and_closes_the_finder(self):
        async def go():
            app = self.board()
            async with app.run_test(size=(120, 40)) as pilot:
                await boot(app, pilot)
                await pilot.press("ctrl+k")
                await settle(pilot, lambda: isinstance(app.screen, fapp.FindScreen) and app.screen.shown, "the finder")
                for ch in "robin":
                    await pilot.press(ch)
                await settle(pilot, lambda: [e["name"] for e in app.screen.shown] == ["Stuck Session"], "the filter")
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: not isinstance(app.screen, fapp.FindScreen), "the finder to close")
        asyncio.run(go())
        self.assertEqual(self.events, [("send", "s1", send.DEFAULT_REVIEW_MESSAGE), ("jump", TTY)])

    def test_tab_in_the_boards_finder_is_unchanged_by_ctrl_t(self):
        """Tab never reaches the board's tab switch while the finder is open (a modal screen shuts out the
        app's bindings, priority ones included); Ctrl-T is a binding of the finder itself, so it needs none
        of that. Tab keeps doing what it did: nothing, with the finder still open and the same tab shown."""
        async def go():
            app = self.board()
            async with app.run_test(size=(120, 40)) as pilot:
                await boot(app, pilot)
                await pilot.press("tab")
                await settle(pilot, lambda: app.active == 1, "Tab to switch tabs with no finder open")
                await pilot.press("ctrl+k")
                await settle(pilot, lambda: isinstance(app.screen, fapp.FindScreen), "the finder")
                await pilot.press("tab")
                await pilot.pause(0.3)
                self.assertEqual(app.active, 1)
                self.assertIsInstance(app.screen, fapp.FindScreen)
                self.assertEqual(app.screen.query_one("#query").value, "")
        asyncio.run(go())
        self.assertEqual(self.events, [])

    def test_ctrl_t_on_a_session_row_sends_to_that_session_then_jumps(self):
        async def go():
            app = self.board()
            async with app.run_test(size=(120, 40)) as pilot:
                await boot(app, pilot)
                await self.to_stuck_row(app, pilot)
                app.status_text = ""
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: "jumped to Stuck Session" in (app.status_text or ""), "the footer")
        asyncio.run(go())
        self.assertEqual(self.events, [("send", "s1", send.DEFAULT_REVIEW_MESSAGE), ("jump", TTY)])

    def test_a_refused_send_from_the_board_still_jumps_and_the_footer_says_why(self):
        self.refusal = REFUSAL

        async def go():
            app = self.board()
            async with app.run_test(size=(120, 40)) as pilot:
                await boot(app, pilot)
                await self.to_stuck_row(app, pilot)
                app.status_text = ""
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: REFUSAL in (app.status_text or ""), "the footer")
                self.assertIn("jumped to Stuck Session", app.status_text)
        asyncio.run(go())
        self.assertEqual([e[0] for e in self.events], ["send", "jump"])

    def test_ctrl_t_on_a_row_that_names_no_session_types_nothing(self):
        async def go():
            app = self.board()
            async with app.run_test(size=(120, 40)) as pilot:
                await boot(app, pilot)
                await pilot.press("5")
                await settle(pilot, lambda: app.active == 4, "the Indexes tab")
                app.status_text = ""
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: bool(app.status_text), "the footer")
        asyncio.run(go())
        self.assertEqual(self.events, [])


class Documented(unittest.TestCase):
    def test_the_help_and_the_finders_hint_name_ctrl_t(self):
        for width in (80, 120):
            self.assertIn("Ctrl-T", "\n".join(fapp.help_lines(width)))
        self.assertIn("Ctrl-T", fapp.FindScreen.PLACEHOLDER)

    def test_the_readme_documents_the_key_and_the_setting(self):
        with open(os.path.join(os.path.dirname(__file__), "..", "README.md")) as fh:
            text = fh.read()
        self.assertIn("review_message", text)
        self.assertIn(send.DEFAULT_REVIEW_MESSAGE, text)
        self.assertIn("Ctrl-T", text)


if __name__ == "__main__":
    unittest.main()
