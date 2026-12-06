"""Ctrl-T: send a session the review message, then jump to it. In the live-session finder (Ctrl-K, and
`fleetwatch jump`) and on a session row of the board."""
import asyncio
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import test_app  # noqa: E402,F401  (sets FLEETWATCH_CONFIG_DIR before fleetwatch reads it)
from test_app import TTY, World, boot  # noqa: E402
from fleetwatch import app as fapp, iterm, send  # noqa: E402
from textual import events  # noqa: E402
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

    def board(self):
        return fapp.FleetwatchApp(self.w.snapshot, interval=3600, paths=self.w.paths)

    async def pick(self, app, pilot, query="robin"):
        await settle(pilot, lambda: app.loaded and app.screen.shown, "the finder rows")
        for ch in query:
            await pilot.press(ch)
        await settle(pilot, lambda: [e["name"] for e in app.screen.shown] == ["Stuck Session"], "the filter")

    def note(self, app):
        return str(app.screen.query_one("#note").render())


class FinderKey(Review):
    def review_notice(self, app):
        return self.note(app) if isinstance(app, fapp.JumpApp) else app.status_text

    async def open_finder(self, app, pilot):
        if isinstance(app, fapp.FleetwatchApp):
            await boot(app, pilot)
            await pilot.press("ctrl+k")
        await settle(pilot, lambda: isinstance(app.screen, fapp.FindScreen) and app.screen.shown, "the finder rows")

    def test_ctrl_t_refuses_a_displaced_highlight_once_then_works_without_an_arrow_key(self):
        refusal = "the highlighted row changed; check it, then press Ctrl-T again"

        async def displace(app, pilot):
            await self.open_finder(app, pilot)
            screen = app.screen
            listed = screen.query_one("#results")
            listed.highlighted = next(i for i, row in enumerate(screen.shown) if row["name"] == "Stuck Session")
            self.w.drop(sid="s1", fname="stuck.json")
            self.w.reg("Atlas", "atlas", age=1, pid=test_app.standin.PARENT_PID)
            if isinstance(app, fapp.JumpApp):
                app.reload()
            else:
                app.refresh_now()
            await settle(pilot, lambda: screen.highlighted_entry()["name"] == "Atlas", "the replacement row")
            return screen

        async def go(app, then):
            async with app.run_test(size=(100, 30)) as pilot:
                screen = await displace(app, pilot)
                await pilot.press("ctrl+t")
                self.assertEqual(self.review_notice(app), refusal)
                self.assertEqual(self.events, [])
                self.assertFalse(screen.displaced)
                await then(pilot)
                await settle(pilot, lambda: len(self.events) == 2, "the send and jump")
                self.assertEqual(self.events, [("send", "atlas", send.DEFAULT_REVIEW_MESSAGE), ("jump", TTY)])

        async def again(pilot):
            await pilot.press("ctrl+t")

        async def arrow(pilot):
            await pilot.press("down", "up", "ctrl+t")

        for build in (self.jump_app, self.board):
            for name, then in (("a second Ctrl-T", again), ("an arrow key", arrow)):
                with self.subTest(surface=build.__name__, then=name):
                    self.events.clear()
                    self.w.close()
                    self.w = World()
                    self.addCleanup(self.w.close)
                    asyncio.run(go(build(), then))

    def test_typing_clears_a_displaced_highlight_before_any_refusal(self):
        async def go(app):
            async with app.run_test(size=(100, 30)) as pilot:
                await self.open_finder(app, pilot)
                screen = app.screen
                listed = screen.query_one("#results")
                listed.highlighted = next(i for i, row in enumerate(screen.shown) if row["name"] == "Stuck Session")
                self.w.drop(sid="s1", fname="stuck.json")
                self.w.reg("Atlas", "atlas", age=1, pid=test_app.standin.PARENT_PID)
                if isinstance(app, fapp.JumpApp):
                    app.reload()
                else:
                    app.refresh_now()
                await settle(pilot, lambda: screen.displaced, "the displaced highlight")
                for ch in "atl":
                    await pilot.press(ch)
                await settle(pilot, lambda: [e["name"] for e in screen.shown] == ["Atlas"], "the filter")
                self.assertFalse(screen.displaced)
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: len(self.events) == 2, "the send and jump")
                self.assertEqual(self.events[0], ("send", "atlas", send.DEFAULT_REVIEW_MESSAGE))

        for build in (self.jump_app, self.board):
            with self.subTest(surface=build.__name__):
                self.events.clear()
                self.w.close()
                self.w = World()
                self.addCleanup(self.w.close)
                asyncio.run(go(build()))

    def test_demo_ctrl_t_names_the_session_and_leaves_the_finder_open(self):
        async def go(app):
            async with app.run_test(size=(100, 30)) as pilot:
                await self.open_finder(app, pilot)
                for ch in "robin":
                    await pilot.press(ch)
                await settle(pilot, lambda: [e["name"] for e in app.screen.shown] == ["Stuck Session"], "the filter")
                screen = app.screen
                await pilot.press("ctrl+t")
                self.assertIs(app.screen, screen)
                self.assertEqual(self.review_notice(app), "demo: Ctrl-T would send to Stuck Session")
                self.assertEqual(self.events, [])

        with mock.patch.dict(os.environ, {"FLEETWATCH_DEMO": "1"}):
            for build in (self.jump_app, self.board):
                with self.subTest(surface=build.__name__):
                    asyncio.run(go(build()))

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
        for part in ("pending questions", "only the to-dos that are overdue or due today", "one at a time", "Leave to-dos due later", "AskUserQuestion"):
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

    def test_a_settings_syntax_error_is_reported_when_using_the_default(self):
        self.assertEqual(send.review_message(), (send.DEFAULT_REVIEW_MESSAGE, None))
        self.settings('[jump]\nreview_message = "Unclosed\n')
        self.assertEqual(send.review_message(), (send.DEFAULT_REVIEW_MESSAGE,
                         "settings.toml could not be read (TOMLDecodeError); using the default"))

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


class Gate:
    """A deliver() that holds each send until the test lets it finish."""

    def __init__(self, test):
        self.release, self.calls = threading.Event(), []
        test.addCleanup(self.release.set)

    def __call__(self, name, pid, sid, tty, text, paths):
        self.calls.append(text)
        self.release.wait(10)
        return True, ""


class InFlight(Review):
    """A second Ctrl-T while one is being sent does nothing; a request that ends, however it ends, frees the key."""

    def test_a_second_press_in_the_jump_window_delivers_nothing_more(self):
        gate = Gate(self)

        async def go():
            app = self.jump_app()
            async with app.run_test(size=(100, 30)) as pilot:
                await self.pick(app, pilot)
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: gate.calls, "the send to start")
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: "already being sent" in self.note(app), "the note")
                gate.release.set()
                await settle(pilot, lambda: app._exit, "the exit")
        with mock.patch.object(send, "deliver", gate):
            asyncio.run(go())
        self.assertEqual(gate.calls, [send.DEFAULT_REVIEW_MESSAGE])
        self.assertEqual([e for e in self.events if e[0] == "jump"], [("jump", TTY)])

    def test_a_second_press_during_the_tab_lookup_delivers_nothing_more(self):
        gate, lookups = Gate(self), []
        lookup_release = threading.Event()
        self.addCleanup(lookup_release.set)
        self.w.iterm = None             # the first read of the tabs failed, so Ctrl-T looks them up again

        def slow_lookup():
            lookups.append(1)
            lookup_release.wait(10)
            return {"ttys": dict(self.w.ttys), "iterm": {TTY}, "err": None}

        async def go():
            app = self.jump_app()
            async with app.run_test(size=(100, 30)) as pilot:
                await self.pick(app, pilot)
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: lookups, "the lookup to start")
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: "already being sent" in self.note(app), "the note")
                lookup_release.set()
                gate.release.set()
                await settle(pilot, lambda: app._exit, "the exit")
        with mock.patch.object(send, "deliver", gate), mock.patch.object(iterm, "jump_context", slow_lookup):
            asyncio.run(go())
        self.assertEqual(len(gate.calls), 1)
        self.assertEqual(len(lookups), 1)

    def test_a_refused_request_frees_the_key(self):
        self.refusal = REFUSAL

        async def go():
            app = self.jump_app()
            async with app.run_test(size=(100, 30)) as pilot:
                await self.pick(app, pilot)
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: REFUSAL in self.note(app) and not app.review_busy, "the reason")
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: len([e for e in self.events if e[0] == "send"]) == 2, "the second send")
        asyncio.run(go())

    def test_a_request_that_fails_frees_the_key(self):
        calls = []

        def broken_then_fine(name, pid, sid, tty, text, paths):
            calls.append(text)
            if len(calls) == 1:
                raise RuntimeError("boom")
            return True, ""

        async def go():
            app = self.jump_app()
            async with app.run_test(size=(100, 30)) as pilot:
                await self.pick(app, pilot)
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: calls and not app.review_busy, "the failed request to end")
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: len(calls) == 2, "the second send")
        with mock.patch.object(send, "deliver", broken_then_fine), \
                mock.patch.object(threading, "excepthook", lambda args: None):
            asyncio.run(go())

    def test_a_second_press_in_the_boards_finder_delivers_nothing_more(self):
        gate = Gate(self)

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
                await settle(pilot, lambda: gate.calls, "the send to start")
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: "already being sent" in (app.status_text or ""), "the footer")
                gate.release.set()
                await settle(pilot, lambda: not isinstance(app.screen, fapp.FindScreen) and not app.review_busy,
                             "the finder to close")
        with mock.patch.object(send, "deliver", gate):
            asyncio.run(go())
        self.assertEqual(len(gate.calls), 1)

    def test_a_second_press_on_a_board_row_delivers_nothing_more(self):
        gate = Gate(self)

        async def go():
            app = self.board()
            async with app.run_test(size=(120, 40)) as pilot:
                await boot(app, pilot)
                await BoardKey.to_stuck_row(self, app, pilot)
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: gate.calls, "the send to start")
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: "already being sent" in (app.status_text or ""), "the footer")
                gate.release.set()
                await settle(pilot, lambda: not app.review_busy, "the request to end")
        with mock.patch.object(send, "deliver", gate):
            asyncio.run(go())
        self.assertEqual(len(gate.calls), 1)


class Note(Review):
    """The jump window's note: a reason is read before it goes, and a warning is read before the window leaves."""

    def loads(self):
        count = []

        def loader():
            count.append(1)
            return self.w.snapshot()
        return count, loader

    def test_a_refusal_survives_the_reload_a_focus_return_triggers_and_a_key_press_clears_it(self):
        self.refusal = REFUSAL
        count, loader = self.loads()

        async def go():
            app = fapp.JumpApp(loader, paths=self.w.paths)
            async with app.run_test(size=(100, 30)) as pilot:
                await self.pick(app, pilot)
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: REFUSAL in self.note(app) and not app.review_busy, "the reason")
                before = len(count)
                app.post_message(events.AppFocus())
                await settle(pilot, lambda: len(count) > before and not app.reading, "the reload")
                await pilot.pause()
                self.assertIn(REFUSAL, self.note(app))
                await pilot.press("x")
                await settle(pilot, lambda: self.note(app) == "", "the note to clear on a key press")
        asyncio.run(go())

    def test_a_refusal_goes_when_the_next_ctrl_t_is_pressed(self):
        self.refusal = REFUSAL

        async def go():
            app = self.jump_app()
            async with app.run_test(size=(100, 30)) as pilot:
                await self.pick(app, pilot)
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: REFUSAL in self.note(app) and not app.review_busy, "the reason")
                self.refusal = "a different reason"
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: "a different reason" in self.note(app), "the new reason")
                self.assertNotIn(REFUSAL, self.note(app))
        asyncio.run(go())

    def test_a_passing_note_does_not_outlive_the_load(self):
        gate = threading.Event()
        self.addCleanup(gate.set)

        def loader():
            gate.wait(10)
            return self.w.snapshot()

        async def go():
            app = fapp.JumpApp(loader, paths=self.w.paths)
            async with app.run_test(size=(100, 30)) as pilot:
                await settle(pilot, lambda: isinstance(app.screen, fapp.FindScreen), "the finder")
                app.say("still loading")
                gate.set()
                await settle(pilot, lambda: app.loaded and self.note(app) == "", "the load to clear the note")
        asyncio.run(go())

    def test_a_successful_ctrl_t_on_the_default_message_holds_the_warning_before_leaving(self):
        self.settings("[jump]\nreview_message = 7\n")

        async def go():
            app = self.jump_app()
            async with app.run_test(size=(100, 30)) as pilot:
                await self.pick(app, pilot)
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: "using the default" in self.note(app), "the warning")
                self.assertFalse(app._exit, "the window left before the warning could be read")
                self.assertTrue(app.review_busy)
                await settle(pilot, lambda: app._exit, "the exit after the hold")
        asyncio.run(go())
        self.assertEqual(self.events, [("send", "s1", send.DEFAULT_REVIEW_MESSAGE), ("jump", TTY)])

    def test_a_clean_success_leaves_at_once(self):
        async def go():
            app = self.jump_app()
            async with app.run_test(size=(100, 30)) as pilot:
                await self.pick(app, pilot)
                await pilot.press("ctrl+t")
                await settle(pilot, lambda: app._exit, "the exit", bound=1.5)
        with mock.patch.object(fapp, "WARNING_HOLD_S", 30):
            asyncio.run(go())

    def test_a_long_reason_takes_two_rows_and_ends_in_an_ellipsis_when_it_needs_more(self):
        async def go():
            app = self.jump_app()
            async with app.run_test(size=(80, 16)) as pilot:
                await self.pick(app, pilot)
                note = app.screen.query_one("#note")
                self.assertEqual(note.region.height, 2)
                middling = "m" * 60 + " " + "n" * 60
                app.say(middling, True)
                await pilot.pause()
                self.assertEqual(self.note(app), middling)
                app.say(" ".join(["word%03d" % i for i in range(60)]), True)
                await pilot.pause()
                shown = self.note(app)
                self.assertTrue(shown.endswith("…"), shown)
                self.assertLess(len(shown), 160)
        asyncio.run(go())


class BoardKey(Review):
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
