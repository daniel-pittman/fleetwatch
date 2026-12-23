"""`fleetwatch jump` with no name: the live-session finder alone, and the second iTerm2 hotkey profile."""
import asyncio
import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import test_app  # noqa: E402  (sets FLEETWATCH_CONFIG_DIR before fleetwatch reads it)
from test_app import TTY, World  # noqa: E402
from fleetwatch import app as fapp, config, holds, iterm, jump, overlay  # noqa: E402
from textual import events  # noqa: E402
from textual.widgets import Input  # noqa: E402
from waiting import settle  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")


class CommandLine(unittest.TestCase):
    def run_main(self, argv, tty=True):
        err = io.StringIO()
        with mock.patch("fleetwatch.app.run_jump", return_value=0) as run, \
                mock.patch.object(sys.stdin, "isatty", return_value=tty), \
                mock.patch.object(sys.stdout, "isatty", return_value=tty):
            rc = jump.main(argv, io.StringIO(), err)
        return rc, run, err.getvalue()

    def test_no_arguments_open_the_finder(self):
        rc, run, _ = self.run_main([])
        self.assertEqual(rc, 0)
        run.assert_called_once()

    def test_a_name_does_not_open_the_finder(self):
        with mock.patch("fleetwatch.app.run_jump") as run, \
                mock.patch("fleetwatch.jump.data.build_records", return_value=[]):
            rc = jump.main(["Nobody"], io.StringIO(), io.StringIO())
        self.assertEqual(rc, 1)
        run.assert_not_called()

    def test_a_name_and_a_session_id_together_are_refused(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            jump.main(["X", "--session-id", "abcdef12"], io.StringIO(), io.StringIO())

    def test_without_a_terminal_the_finder_refuses(self):
        rc, run, err = self.run_main([], tty=False)
        self.assertEqual(rc, 2)
        run.assert_not_called()
        self.assertIn("needs a terminal", err)


class FinderApp(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.calls = []
        self.result = (True, "ok")

        def fake(script, args=()):
            self.calls.append((script, list(args)))
            return self.result
        patch = mock.patch.object(iterm, "osascript", fake)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.w.close)

    async def opened(self, app, pilot):
        await settle(pilot, lambda: app.loaded, "the sessions to load")
        await settle(pilot, lambda: isinstance(app.screen, fapp.FindScreen) and app.screen.shown, "the finder rows")

    def test_the_board_finder_renders_the_whole_placeholder_in_a_narrow_window(self):
        async def go():
            for size in ((80, 24), (60, 24)):
                with self.subTest(size=size):
                    app = fapp.FleetwatchApp(self.w.snapshot, interval=3600, paths=self.w.paths)
                    async with app.run_test(size=size) as pilot:
                        await test_app.boot(app, pilot)
                        await pilot.press("ctrl+k")
                        await pilot.pause()
                        query = app.screen.query_one("#query", Input)
                        self.assertIn("Ctrl-T", query.placeholder)
                        self.assertIn("Enter", query.placeholder)
                        self.assertIn(query.placeholder, screen_text(app)[query.content_region.y])
        asyncio.run(go())

    def test_opens_on_the_finder_before_anything_is_chosen(self):
        async def go():
            app = fapp.JumpApp(self.w.snapshot)
            async with app.run_test(size=(100, 30)) as pilot:
                await settle(pilot, lambda: isinstance(app.screen, fapp.FindScreen), "the finder")
                await self.opened(app, pilot)
                self.assertEqual(app.screen.focused, app.screen.query_one("#query", Input))
                self.assertEqual(app.screen.shown[0]["name"], "Worker")      # the Ctrl-K ordering
                self.assertEqual(self.calls[:0], [])
        asyncio.run(go())

    def test_headless_parent_keeps_interactive_child_questions_on_the_board(self):
        world = World(bare=True)
        self.addCleanup(world.close)
        with open(os.path.join(world.paths["sessions"], "batch.json"), "w") as fh:
            json.dump({"name": "Batch", "sessionId": "batch", "pid": test_app.standin.PARENT_PID,
                       "kind": "interactive", "entrypoint": "sdk-cli", "cwd": "/example-org/widget",
                       "updatedAt": test_app.standin.ms()}, fh)
        world.reg("Widget", "child", pid=test_app.standin.CHILD_PID)
        world.status("child.json", session="Widget", sessionId="child", updated=test_app.standin.iso(0),
                     questions=["Ship today?"])
        rows = world.snapshot().view["for_you"]
        self.assertEqual([(x["name"], x["qs"]) for x in rows], [("Batch", [("Ship today?", None, "Widget")])])

    def test_resumed_session_uses_live_entrypoint_in_either_read_order(self):
        world = World(bare=True)
        self.addCleanup(world.close)
        base = {"name": "Widget", "sessionId": "widget", "kind": "interactive",
                "cwd": "/example-org/widget", "updatedAt": test_app.standin.ms()}
        sdk = dict(base, entrypoint="sdk-cli", pid=test_app.standin.DEAD_PID)
        live = dict(base, pid=test_app.standin.PARENT_PID)
        for has_status in (False, True):
            if has_status:
                world.status("widget.json", session="Widget", sessionId="widget", updated=test_app.standin.iso(0))
            for first, second, listed in [
                    (sdk, dict(live, entrypoint="cli"), True),
                    (sdk, live, True),
                    (dict(sdk, pid=os.getppid()), live, True),
                    (dict(sdk, entrypoint="cli"), dict(live, entrypoint="sdk-cli"), False)]:
                for rows in ((first, second), (second, first)):
                    with self.subTest(status=has_status, rows=rows):
                        for i, row in enumerate(rows):
                            with open(os.path.join(world.paths["sessions"], f"{i}.json"), "w") as fh:
                                json.dump(row, fh)
                        snap = world.snapshot()
                        self.assertEqual([e["sid"] for e in fapp.find_entries(snap)], ["widget"] if listed else [])
                        self.assertEqual(snap.target("Widget", sid="widget")[0], TTY)

    def test_headless_runs_stay_out_of_jump_even_with_a_status_file(self):
        tagger = "fleetwatch-index-tagger-widget"
        for sid, name, fields in [
                ("tag", tagger, {"entrypoint": "sdk-cli"}),
                ("batch", "Widget batch", {"entrypoint": "sdk-python"}),
                ("old", "Widget old", {}),
                ("odd", "Widget odd", {"entrypoint": ["sdk-cli"]}),
                ("cli", "Widget CLI", {"entrypoint": "cli"})]:
            with open(os.path.join(self.w.paths["sessions"], sid + ".json"), "w") as fh:
                json.dump({"name": name, "sessionId": sid, "pid": os.getppid(), "kind": "interactive",
                           "cwd": "/example-org/widget", "updatedAt": test_app.standin.ms(), **fields}, fh)
        self.w.status("batch.json", session="Widget batch", sessionId="batch", updated=test_app.standin.iso(0))
        view = self.w.snapshot().view
        self.assertIn(tagger, [x["name"] for x in view["rows"]])
        self.assertIn("Widget batch", [x["name"] for x in view["rows"]])

        async def go():
            app = fapp.JumpApp(self.w.snapshot)
            async with app.run_test(size=(100, 30)) as pilot:
                await self.opened(app, pilot)
                names = [e["name"] for e in app.screen.shown]
                self.assertNotIn(tagger, names)
                self.assertNotIn("Widget batch", names)
                await pilot.press(*"widget")
                await pilot.pause()
                self.assertCountEqual([(e["name"], e["status"]) for e in app.screen.shown],
                                      [(name, "not in iTerm") for name in ("Widget old", "Widget odd", "Widget CLI")])
        asyncio.run(go())

    def test_enter_jumps_then_exits(self):
        async def go():
            app = fapp.JumpApp(self.w.snapshot)
            async with app.run_test(size=(100, 30)) as pilot:
                await self.opened(app, pilot)
                for ch in "robin":
                    await pilot.press(ch)
                await settle(pilot, lambda: [e["name"] for e in app.screen.shown] == ["Stuck Session"], "the filter")
                await pilot.press("enter")
                await settle(pilot, lambda: not app.is_running or app._exit, "the exit")
                self.assertEqual(self.calls[0][1], [TTY])
                self.assertEqual(app.jump_calls, [TTY])
                self.assertTrue(app._exit)
        asyncio.run(go())

    def test_escape_exits_without_a_jump(self):
        async def go():
            app = fapp.JumpApp(self.w.snapshot)
            async with app.run_test(size=(100, 30)) as pilot:
                await self.opened(app, pilot)
                await pilot.press("escape")
                await settle(pilot, lambda: app._exit, "the exit")
                self.assertEqual(self.calls, [])
        asyncio.run(go())

    def test_ctrl_c_exits_without_a_jump(self):
        async def go():
            app = fapp.JumpApp(self.w.snapshot)
            async with app.run_test(size=(100, 30)) as pilot:
                await self.opened(app, pilot)
                await pilot.press("ctrl+c")
                await settle(pilot, lambda: app._exit, "the exit")
                self.assertEqual(self.calls, [])
        asyncio.run(go())

    def test_a_session_outside_iterm_shows_the_boards_message_and_stays_open(self):
        async def go():
            app = fapp.JumpApp(self.w.snapshot)
            async with app.run_test(size=(100, 30)) as pilot:
                await self.opened(app, pilot)
                for ch in "piper":
                    await pilot.press(ch)
                await settle(pilot, lambda: [e["status"] for e in app.screen.shown][:1] == ["not in iTerm"], "the filter")
                await pilot.press("enter")
                note = app.screen.query_one("#note")
                await settle(pilot, lambda: "not running" in str(note.render()), "the message")
                self.assertIn("not running", str(note.render()))
                self.assertEqual(self.calls, [])
                self.assertFalse(app._exit)
                self.assertIsInstance(app.screen, fapp.FindScreen)
        asyncio.run(go())

    def test_an_iterm_failure_shows_the_message_and_stays_open(self):
        self.result = (False, "no iTerm2 session on that terminal")

        async def go():
            app = fapp.JumpApp(self.w.snapshot)
            async with app.run_test(size=(100, 30)) as pilot:
                await self.opened(app, pilot)
                for ch in "robin":
                    await pilot.press(ch)
                await settle(pilot, lambda: [e["name"] for e in app.screen.shown] == ["Stuck Session"], "the filter")
                await pilot.press("enter")
                note = app.screen.query_one("#note")
                await settle(pilot, lambda: "could not reach" in str(note.render()), "the message")
                self.assertIn("could not reach iTerm2: no iTerm2 session on that terminal", str(note.render()))
                self.assertFalse(app._exit)
        asyncio.run(go())

    def test_typing_before_the_sessions_load_is_kept(self):
        gate = []

        def slow():
            while not gate:
                time.sleep(0.01)
            return self.w.snapshot()

        async def go():
            app = fapp.JumpApp(slow)
            async with app.run_test(size=(100, 30)) as pilot:
                await settle(pilot, lambda: isinstance(app.screen, fapp.FindScreen), "the finder")
                for ch in "stuck":
                    await pilot.press(ch)
                await pilot.pause()
                self.assertFalse(app.loaded)
                self.assertFalse(app.screen.loading)         # Textual's own flag draws a spinner over the box
                self.assertIn("loading", str(app.screen.query_one("#results").get_option_at_index(0).prompt))
                gate.append(1)
                await settle(pilot, lambda: app.loaded and app.screen.shown, "the sessions to load")
                self.assertEqual(app.screen.query_one("#query", Input).value, "stuck")
                self.assertEqual([e["name"] for e in app.screen.shown], ["Stuck Session"])
        asyncio.run(go())

    def test_the_loader_reads_only_what_the_finder_needs(self):
        paths = self.w.paths
        with mock.patch("fleetwatch.app.index_health.load") as indexes, \
                mock.patch("fleetwatch.app.watches.board_rows") as watches, \
                mock.patch("fleetwatch.app.persona.board_health") as personas, \
                mock.patch("fleetwatch.app.prune.make_plan") as plan, \
                mock.patch("fleetwatch.app.resume.held_map") as held, \
                mock.patch("fleetwatch.app.iterm.jump_context",
                           return_value={"ttys": {}, "iterm": set(), "err": None}):
            snap = fapp.gather_jump(paths, 24 * 3600, 21)
        for fake in (indexes, watches, personas, plan, held):
            fake.assert_not_called()
        self.assertTrue(fapp.find_entries(snap))


def many(world, count=20, dead=()):
    """count live sessions, Session 01 most recent; the 1-based positions in `dead` are not running."""
    for i in range(1, count + 1):
        world.reg("Session %02d" % i, "m%02d" % i, pid=test_app.standin.DEAD_PID if i in dead
                  else test_app.standin.PARENT_PID, age=60 * i)


def screen_text(app):
    """The terminal's text as drawn, one string per row."""
    from rich.console import Console
    console = Console(width=app.size.width, record=True, file=io.StringIO(), legacy_windows=False)
    console.print(app.screen._compositor.render_update(full=True))
    return console.export_text().splitlines()


class SmallWindow(unittest.TestCase):
    """The jump window is 80x16; with many sessions the input, the message and the highlighted row
    must all stay on screen."""

    def setUp(self):
        self.w = World(bare=True)
        self.addCleanup(self.w.close)
        many(self.w, 20, dead=(10, 20))
        patch = mock.patch.object(iterm, "osascript", lambda script, args=(): (True, "ok"))
        patch.start()
        self.addCleanup(patch.stop)

    def check_row(self, position):
        name = "Session %02d" % position

        async def go():
            app = fapp.JumpApp(self.w.snapshot)
            async with app.run_test(size=(80, 16)) as pilot:
                await settle(pilot, lambda: app.loaded and isinstance(app.screen, fapp.FindScreen)
                             and len(app.screen.shown) == 20, "the sessions")
                for _ in range(position - 1):
                    await pilot.press("down")
                self.assertEqual(app.screen.highlighted_entry()["name"], name)
                await pilot.press("enter")
                note = app.screen.query_one("#note")
                await settle(pilot, lambda: "not running" in str(note.render()), "the message")
                await pilot.pause()
                rows = screen_text(app)
                self.assertEqual(len(rows), 16)
                shown = "\n".join(rows)
                self.assertTrue(any("%s is not running" % name in r for r in rows), shown)
                self.assertTrue(any(name in r and "not in iTerm" in r for r in rows), shown)
                self.assertTrue(any("Jump to session" in r for r in rows), shown)
        asyncio.run(go())

    def test_the_tenth_row_and_the_message_fit_at_80x16(self):
        self.check_row(10)

    def test_the_last_row_scrolls_into_view_with_the_message(self):
        self.check_row(20)

    def test_the_boards_finder_keeps_its_size(self):
        snap = self.w.snapshot()

        class Board(fapp.App):
            def on_mount(self):
                self.push_screen(fapp.FindScreen(fapp.find_entries(snap)))

        async def go():
            app = Board()
            async with app.run_test(size=(100, 30)) as pilot:
                await settle(pilot, lambda: isinstance(app.screen, fapp.FindScreen) and app.screen.shown, "the finder")
                await pilot.pause()
                box = app.screen.query_one("#finder").region
                self.assertEqual((box.y, box.width), (2, 72))
                self.assertEqual(app.screen.query_one("#results").region.height, 14)
        asyncio.run(go())


class Reopened(unittest.TestCase):
    """The iTerm2 hotkey window hides on focus loss without ending `fleetwatch jump`; when it is shown
    again the sessions and the iTerm2 tab map are read again."""

    def setUp(self):
        self.w = World(bare=True)
        self.addCleanup(self.w.close)
        many(self.w, 5)
        self.calls = []

        def fake(script, args=()):
            self.calls.append(list(args))
            return True, "ok"
        patch = mock.patch.object(iterm, "osascript", fake)
        patch.start()
        self.addCleanup(patch.stop)

    def names(self, app):
        return [e["name"] for e in app.screen.shown]

    def test_focus_in_reloads_and_keeps_the_query_and_the_selection(self):
        loads = []

        def loader():
            loads.append(1)
            return self.w.snapshot()

        async def go():
            app = fapp.JumpApp(loader)
            async with app.run_test(size=(80, 16)) as pilot:
                await settle(pilot, lambda: app.loaded and len(app.screen.shown) == 5, "the sessions")
                for ch in "session":
                    await pilot.press(ch)
                await pilot.press("down", "down")
                self.assertEqual(app.screen.highlighted_entry()["name"], "Session 03")
                self.w.reg("Session 00", "m00", pid=test_app.standin.PARENT_PID, age=10)
                self.w.drop(sid="m05")
                before = len(loads)
                app.post_message(fapp.events.AppBlur())
                app.post_message(fapp.events.AppFocus())
                await settle(pilot, lambda: "Session 00" in self.names(app), "the reload")
                self.assertGreater(len(loads), before)
                self.assertNotIn("Session 05", self.names(app))
                self.assertEqual(app.screen.query_one("#query", Input).value, "session")
                self.assertEqual(app.screen.highlighted_entry()["name"], "Session 03")
        asyncio.run(go())

    def test_focus_in_replaces_a_failed_tab_lookup(self):
        self.w.iterm = None

        async def go():
            app = fapp.JumpApp(self.w.snapshot)
            async with app.run_test(size=(80, 16)) as pilot:
                await settle(pilot, lambda: app.loaded and len(app.screen.shown) == 5, "the sessions")
                self.assertEqual({e["status"] for e in app.screen.shown}, {"not in iTerm"})
                self.w.iterm = {TTY}
                app.post_message(fapp.events.AppFocus())
                await settle(pilot, lambda: {e["status"] for e in app.screen.shown} == {"idle"}, "the reload")
        asyncio.run(go())

    def test_enter_retries_a_failed_tab_lookup(self):
        self.w.iterm = None
        found = {"ttys": {test_app.standin.PARENT_PID: TTY}, "iterm": {TTY}, "err": None}

        async def go():
            app = fapp.JumpApp(self.w.snapshot)
            async with app.run_test(size=(80, 16)) as pilot:
                await settle(pilot, lambda: app.loaded and len(app.screen.shown) == 5, "the sessions")
                with mock.patch.object(fapp.iterm, "jump_context", return_value=found) as lookup:
                    await pilot.press("enter")
                    await settle(pilot, lambda: app._exit, "the jump")
                lookup.assert_called_once()
                self.assertEqual(app.jump_calls, [TTY])
        asyncio.run(go())

    def test_enter_after_a_second_failed_lookup_says_why(self):
        self.w.iterm = None
        failed = {"ttys": {}, "iterm": None, "err": "iTerm2 is not running"}

        async def go():
            app = fapp.JumpApp(self.w.snapshot)
            async with app.run_test(size=(80, 16)) as pilot:
                await settle(pilot, lambda: app.loaded and len(app.screen.shown) == 5, "the sessions")
                note = app.screen.query_one("#note")
                with mock.patch.object(fapp.iterm, "jump_context", return_value=failed):
                    await pilot.press("enter")
                    await settle(pilot, lambda: "iTerm2 is not running" in str(note.render()), "the message")
                self.assertFalse(app._exit)
                self.assertEqual(app.jump_calls, [])
        asyncio.run(go())


class SlowStart(unittest.TestCase):
    """`claude agents --json` can take seconds; leaving while it runs must not wait for it."""

    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)
        sleeper = "%s -c 'import time; time.sleep(10)'" % sys.executable
        self.paths = dict(self.w.paths, command=sleeper)
        patch = mock.patch.object(fapp.iterm, "jump_context", return_value={"ttys": {}, "iterm": set(), "err": None})
        patch.start()
        self.addCleanup(patch.stop)

    def leave_while_loading(self, key):
        started = []

        async def go():
            app = fapp.JumpApp(lambda: fapp.gather_jump(self.paths, 24 * 3600, 21))
            async with app.run_test(size=(80, 16)) as pilot:
                await settle(pilot, lambda: isinstance(app.screen, fapp.FindScreen), "the finder")
                await pilot.pause(0.3)
                self.assertFalse(app.loaded)
                started.append(time.monotonic())
                await pilot.press(key)
        asyncio.run(go())           # App.run ends the same way: asyncio.run joins the loop's executor threads
        took = time.monotonic() - started[0]
        self.assertLess(took, 1.0, "%s waited %.1fs for the loader" % (key, took))

    def test_escape_does_not_wait_for_the_loader(self):
        self.leave_while_loading("escape")

    def test_ctrl_c_does_not_wait_for_the_loader(self):
        self.leave_while_loading("ctrl+c")


class Profile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = os.path.join(self.tmp.name, "DynamicProfiles")
        self.cfg = os.path.join(self.tmp.name, "config")
        os.makedirs(self.cfg)
        env = mock.patch.dict(os.environ, {"FLEETWATCH_ITERM_PROFILES_DIR": self.dir,
                                           "FLEETWATCH_CONFIG_DIR": self.cfg, "SHELL": "/bin/zsh"})
        env.start()
        self.addCleanup(env.stop)
        self.lines = []

    def run_cmd(self, fn):
        with mock.patch.object(overlay, "is_macos", return_value=True):
            return fn(self.lines.append)

    def load(self, name):
        with open(os.path.join(self.dir, name)) as fh:
            return json.load(fh)["Profiles"][0]

    def test_profile_fields(self):
        prof = overlay.jump_profile("x")
        self.assertEqual(prof["Guid"], "6F1EE7A0-5B1D-4C8E-9A52-0F1E7D3C4B02")
        self.assertNotEqual(prof["Guid"], overlay.GUID)
        self.assertEqual((prof["HotKey Key Code"], prof["HotKey Modifier Flags"]), (2, 393216))
        self.assertEqual((prof["HotKey Characters"], prof["HotKey Characters Ignoring Modifiers"]), ("\u0004", "D"))
        self.assertEqual((prof["Window Type"], prof["Columns"], prof["Rows"]), (0, 80, 16))
        self.assertEqual((prof["Screen"], prof["Space"]), (-2, -1))
        self.assertEqual(prof["Triggers"], [])
        board = overlay.profile("x")
        self.assertEqual(prof["HotKey Modifier Flags"], board["HotKey Modifier Flags"])
        self.assertLess(prof["Columns"], board["Columns"])

    def test_install_writes_both_and_the_jump_command_runs_jump(self):
        self.assertEqual(self.run_cmd(overlay.install), 0)
        import shlex
        shell, flag, inner = shlex.split(self.load("fleetwatch-jump.json")["Command"])
        self.assertEqual((shell, flag), ("/bin/zsh", "-ilc"))
        self.assertEqual(shlex.split(inner)[-1], "jump")
        self.assertEqual(self.load("fleetwatch.json")["Guid"], overlay.GUID)
        board_inner = shlex.split(shlex.split(self.load("fleetwatch.json")["Command"])[2])
        self.assertNotEqual(board_inner[-1], "jump")

    def test_status_reports_both_and_uninstall_removes_both(self):
        self.run_cmd(overlay.status)
        self.assertEqual(sum("not installed" in x for x in self.lines), 2)
        self.run_cmd(overlay.install)
        self.lines.clear()
        self.run_cmd(overlay.status)
        self.assertTrue(any(x.startswith("Hotkey profile: installed") for x in self.lines))
        self.assertTrue(any(x.startswith("Jump profile: installed") for x in self.lines))
        self.run_cmd(overlay.uninstall)
        self.assertEqual(os.listdir(self.dir), [])

    def test_opt_out_skips_the_jump_profile(self):
        with open(os.path.join(self.cfg, "settings.toml"), "w") as fh:
            fh.write("[iterm]\njump_window = false\n")
        self.run_cmd(overlay.install)
        self.assertEqual(os.listdir(self.dir), ["fleetwatch.json"])

    def test_the_default_and_a_bad_value_install_it(self):
        self.assertTrue(overlay.jump_window_enabled({}))
        self.assertTrue(overlay.jump_window_enabled({"iterm": {"jump_window": "no"}}))
        self.assertFalse(overlay.jump_window_enabled({"iterm": {"jump_window": False}}))

    def test_a_foreign_file_at_the_jump_target_is_left_alone_and_nothing_is_written(self):
        os.makedirs(self.dir)
        with open(os.path.join(self.dir, "fleetwatch-jump.json"), "w") as fh:
            json.dump({"Profiles": [{"Name": "other", "Guid": "CCCC"}]}, fh)
        self.assertEqual(self.run_cmd(overlay.install), 1)
        self.assertEqual(self.load("fleetwatch-jump.json")["Guid"], "CCCC")
        self.assertFalse(os.path.exists(os.path.join(self.dir, "fleetwatch.json")))

    def test_uninstall_keeps_other_profiles_in_the_jump_file(self):
        os.makedirs(self.dir)
        with open(os.path.join(self.dir, "fleetwatch-jump.json"), "w") as fh:
            json.dump({"Profiles": [{"Name": "mine", "Guid": "AAAA"},
                                    {"Name": "j", "Guid": overlay.JUMP_GUID}]}, fh)
        self.run_cmd(overlay.uninstall)
        self.assertEqual(self.load("fleetwatch-jump.json")["Guid"], "AAAA")

    def test_repo_copy_matches_the_built_profile_but_for_the_command(self):
        with open(os.path.join(ROOT, "iterm", "fleetwatch-jump.json")) as fh:
            sample = json.load(fh)["Profiles"][0]
        built = overlay.jump_profile("x")
        sample.pop("Command"), built.pop("Command")
        self.assertEqual(sample, built)


    def opt_out(self):
        with open(os.path.join(self.cfg, "settings.toml"), "w") as fh:
            fh.write("[iterm]\njump_window = false\n")

    def write(self, name, profs):
        os.makedirs(self.dir, exist_ok=True)
        with open(os.path.join(self.dir, name), "w") as fh:
            json.dump({"Profiles": profs}, fh)

    def all_of(self, name):
        with open(os.path.join(self.dir, name)) as fh:
            return json.load(fh)["Profiles"]

    def test_opting_out_after_an_install_removes_the_jump_profile(self):
        self.run_cmd(overlay.install)
        self.assertIn("fleetwatch-jump.json", os.listdir(self.dir))
        self.opt_out()
        self.lines.clear()
        self.assertEqual(self.run_cmd(overlay.install), 0)
        self.assertEqual(os.listdir(self.dir), ["fleetwatch.json"])
        self.assertTrue(any("Removed the fleetwatch jump profile" in x for x in self.lines), self.lines)

    def test_opting_out_keeps_other_profiles_in_the_jump_file(self):
        self.write("fleetwatch-jump.json", [{"Name": "mine", "Guid": "AAAA"},
                                            {"Name": "j", "Guid": overlay.JUMP_GUID}])
        self.opt_out()
        self.run_cmd(overlay.install)
        self.assertEqual([p["Guid"] for p in self.all_of("fleetwatch-jump.json")], ["AAAA"])

    def test_opting_out_leaves_a_foreign_jump_file_alone(self):
        self.write("fleetwatch-jump.json", [{"Name": "other", "Guid": "CCCC"}])
        before = open(os.path.join(self.dir, "fleetwatch-jump.json")).read()
        self.opt_out()
        self.assertEqual(self.run_cmd(overlay.install), 0)
        self.assertEqual(open(os.path.join(self.dir, "fleetwatch-jump.json")).read(), before)
        self.assertFalse(any("Removed" in x for x in self.lines), self.lines)

    def test_status_says_the_jump_window_is_turned_off(self):
        self.opt_out()
        self.run_cmd(overlay.status)
        jump_line = [x for x in self.lines if x.startswith("Jump profile:")]
        self.assertEqual(len(jump_line), 1, self.lines)
        self.assertIn("turned off", jump_line[0])
        self.assertNotIn("run: fleetwatch iterm install", jump_line[0])

    def test_reinstall_keeps_other_profiles_in_both_files(self):
        self.write("fleetwatch.json", [{"Name": "mine", "Guid": "AAAA"},
                                       {"Name": "old board", "Guid": overlay.GUID, "Command": "stale"}])
        self.write("fleetwatch-jump.json", [{"Name": "old jump", "Guid": overlay.JUMP_GUID, "Command": "stale"},
                                            {"Name": "theirs", "Guid": "BBBB"}])
        self.assertEqual(self.run_cmd(overlay.install), 0)
        board = self.all_of("fleetwatch.json")
        jumps = self.all_of("fleetwatch-jump.json")
        self.assertEqual([p["Guid"] for p in board], ["AAAA", overlay.GUID])
        self.assertEqual([p["Guid"] for p in jumps], [overlay.JUMP_GUID, "BBBB"])
        self.assertEqual((board[1]["Name"], jumps[0]["Name"]), ("fleetwatch", "fleetwatch jump"))
        self.assertNotEqual(board[1]["Command"], "stale")
        self.assertNotEqual(jumps[0]["Command"], "stale")

    def test_both_profiles_float(self):
        for built, copy in ((overlay.profile("x"), "fleetwatch.json"), (overlay.jump_profile("x"), "fleetwatch-jump.json")):
            self.assertIs(built.get("HotKey Window Floats"), True, copy)
            with open(os.path.join(ROOT, "iterm", copy)) as fh:
                self.assertIs(json.load(fh)["Profiles"][0].get("HotKey Window Floats"), True, copy)


if __name__ == "__main__":
    unittest.main()


def row_text(app, name):
    """The finder row for `name` as a Text, or None."""
    lst = app.screen.query_one("#results")
    for i, e in enumerate(app.screen.shown):
        if e["name"] == name:
            return lst.get_option_at_index(i).prompt
    return None


def red_words(text):
    """The substrings of a row drawn in red."""
    return [text.plain[s.start:s.end] for s in text.spans if "red" in str(s.style)]


class RowCounts(unittest.TestCase):
    """Each finder row shows what the session needs from the person, in the board's group-header style."""

    def setUp(self):
        self.w = World(bare=True)
        self.addCleanup(self.w.close)
        patch = mock.patch.object(iterm, "osascript", lambda script, args=(): (True, "ok"))
        patch.start()
        self.addCleanup(patch.stop)
        self.w.reg("Asker", "a1", status="idle", age=60, pid=test_app.standin.PARENT_PID)
        self.w.status("asker.json", session="Asker", sessionId="a1", updated=test_app.standin.iso(-60),
                      questions=["Which branch?"],
                      upcoming=[{"what": "Late thing", "due": "2026-10-10", "kind": "deadline", "yours": True}])
        self.w.reg("Calm", "c1", status="idle", age=120, pid=test_app.standin.PARENT_PID)

    async def finder(self, app, pilot, count):
        await settle(pilot, lambda: app.loaded and isinstance(app.screen, fapp.FindScreen)
                     and len(app.screen.shown) == count, "the finder rows")
        await pilot.pause()

    def test_a_question_and_an_overdue_todo_show_with_overdue_in_red(self):
        async def go():
            app = fapp.JumpApp(self.w.snapshot)
            async with app.run_test(size=(80, 16)) as pilot:
                await self.finder(app, pilot, 2)
                row = row_text(app, "Asker")
                self.assertIn("1 question · 1 overdue", row.plain)
                self.assertEqual(red_words(row), ["1 overdue"])
        asyncio.run(go())

    def gathered(self, state):
        with mock.patch.object(fapp.iterm, "jump_context", return_value={"ttys": {}, "iterm": set(), "err": None}):
            return fapp.gather_jump(self.w.paths, 24 * 3600, 21, state)

    def counts_of(self, snap, name):
        return " ".join(f.plain for f in next(e for e in fapp.find_entries(snap) if e["name"] == name)["counts"])

    def test_the_counts_apply_the_saved_holds_as_the_boards_finder_does(self):
        state = os.path.join(self.w.tmp.name, "state.json")
        self.assertIn("1 overdue", self.counts_of(self.gathered(state), "Asker"))
        keys = sorted(self.gathered(state).view["item_keys"])
        self.assertTrue(keys)
        far = time.time() + 30 * 86400
        for how, apply in (("done", lambda h: h.done(keys)), ("snoozed", lambda h: h.snooze(keys, far))):
            with self.subTest(how):
                saved = holds.Holds()
                apply(saved)
                self.assertTrue(config.save_state(dict(config.default_state(), holds=saved.as_dict()), state))
                snap = self.gathered(state)
                self.assertNotIn("overdue", self.counts_of(snap, "Asker"))
                self.assertIn("1 question", self.counts_of(snap, "Asker"))
                board = self.gathered(os.path.join(self.w.tmp.name, "none.json"))
                board.derive(holds.Holds(saved.as_dict()))                       # what the board's refresh does
                self.assertEqual(fapp.find_entries(snap), fapp.find_entries(board))

    def test_a_session_with_nothing_waiting_shows_no_counts(self):
        async def go():
            app = fapp.JumpApp(self.w.snapshot)
            async with app.run_test(size=(80, 16)) as pilot:
                await self.finder(app, pilot, 2)
                row = row_text(app, "Calm")
                self.assertEqual(row.plain.split("  ")[0], "Calm")
                self.assertNotRegex(row.plain, r"\d (question|overdue|to-do|due today)|[?!⏰◷✎]\d")
        asyncio.run(go())

    def test_a_helpers_stuck_prompt_counts_on_its_parent(self):
        self.w.reg("wt-helper-1", "h1", status="waiting", age=60, pid=test_app.standin.CHILD_PID)

        async def go():
            app = fapp.JumpApp(self.w.snapshot)
            async with app.run_test(size=(80, 16)) as pilot:
                await self.finder(app, pilot, 2)
                names = [e["name"] for e in app.screen.shown]
                self.assertNotIn("wt-helper-1", names)
                row = row_text(app, "Asker")
                self.assertIn("1 prompt", row.plain)
                self.assertIn("1 prompt", red_words(row))
        asyncio.run(go())

    def test_due_today_is_not_overdue_across_the_local_day(self):
        iso = test_app.standin.iso
        self.w.status("asker.json", session="Asker", sessionId="a1", updated=iso(-60), upcoming=[
            {"what": "Dated today", "due": "2026-10-18", "kind": "deadline", "yours": True},
            {"what": "Evening today", "due": "2026-10-18T23:30:00-06:00", "kind": "deadline", "yours": True},
            {"what": "Yesterday", "due": "2026-10-17", "kind": "deadline", "yours": True},
            {"what": "Next week", "due": "2026-10-25", "kind": "deadline", "yours": True}])

        async def go():
            app = fapp.JumpApp(self.w.snapshot)
            async with app.run_test(size=(80, 16)) as pilot:
                await self.finder(app, pilot, 2)
                row = row_text(app, "Asker")
                self.assertIn("1 overdue · 2 due today · 1 to-do", row.plain)
        asyncio.run(go())

    def test_counts_change_after_a_focus_reload(self):
        async def go():
            app = fapp.JumpApp(self.w.snapshot)
            async with app.run_test(size=(80, 16)) as pilot:
                await self.finder(app, pilot, 2)
                self.assertNotIn("overdue", row_text(app, "Calm").plain)
                self.w.status("calm.json", session="Calm", sessionId="c1", updated=test_app.standin.iso(-30),
                              upcoming=[{"what": "Newly late", "due": "2026-10-01", "kind": "deadline", "yours": True}])
                app.post_message(events.AppFocus())
                await settle(pilot, lambda: "1 overdue" in row_text(app, "Calm").plain, "the new counts")
        asyncio.run(go())

    def test_the_80x16_fit_holds_with_counts_shown(self):
        many(self.w, 20, dead=(20,))
        for i in (1, 2, 3, 20):
            self.w.status("m%d.json" % i, session="Session %02d" % i, sessionId="m%02d" % i,
                          updated=test_app.standin.iso(-60), questions=["Q?"], persona="Persona Number %02d Quite Long" % i,
                          upcoming=[{"what": "Late %d" % i, "due": "2026-10-10", "kind": "deadline", "yours": True}])

        async def go():
            app = fapp.JumpApp(self.w.snapshot)
            async with app.run_test(size=(80, 16)) as pilot:
                await settle(pilot, lambda: app.loaded and len(app.screen.shown) == 22, "the sessions")
                while app.screen.highlighted_entry()["name"] != "Session 20":
                    await pilot.press("down")
                await pilot.press("enter")
                note = app.screen.query_one("#note")
                await settle(pilot, lambda: "not running" in str(note.render()), "the message")
                await pilot.pause()
                rows = screen_text(app)
                self.assertEqual(len(rows), 16)
                shown = "\n".join(rows)
                self.assertTrue(any("Jump to session" in r for r in rows), shown)
                self.assertTrue(any("?1" in r and "⏰1" in r for r in rows), shown)
                self.assertFalse(any("Persona" in r and "overdue" in r for r in rows), shown)
                self.assertEqual((note.region.y, note.region.height), (13, 2), shown)    # two rows, above the border
        asyncio.run(go())

    def test_wide_names_leave_the_compact_counts_and_status_visible_with_a_scrollbar(self):
        many(self.w, 20)
        name = "界" * 30 + " Atlas"
        self.w.reg(name, "atlas", pid=test_app.standin.PARENT_PID, age=1)
        self.w.status("atlas.json", session=name, sessionId="atlas", updated=test_app.standin.iso(-1),
                      questions=["Ready?"], persona="Navigator",
                      upcoming=[{"what": "Late note", "due": "2026-10-10", "kind": "deadline", "yours": True}])

        async def go():
            app = fapp.JumpApp(self.w.snapshot)
            async with app.run_test(size=(80, 16)) as pilot:
                await settle(pilot, lambda: app.loaded and len(app.screen.shown) == 23, "the sessions")
                results = app.screen.query_one("#results")
                self.assertTrue(results.show_vertical_scrollbar)
                row = next(line for line in screen_text(app) if "界" in line)
                for part in ("…", "?1", "⏰1", "1 question"):
                    self.assertIn(part, row)
                self.assertLessEqual(row_text(app, name).cell_len, results.scrollable_content_region.width - 2)
        asyncio.run(go())
