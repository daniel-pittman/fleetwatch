"""Textual pilot tests for the live app. Run with the fleetwatch venv's Python."""
import asyncio
import atexit
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

# Nothing in these tests may touch the real ~/.config/fleetwatch.
_CONFIG = tempfile.TemporaryDirectory()
os.environ["FLEETWATCH_CONFIG_DIR"] = _CONFIG.name
atexit.register(_CONFIG.cleanup)

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import rowkeys  # noqa: E402
import standin  # noqa: E402
from waiting import settle  # noqa: E402
from fleetwatch import app as fapp, config, data, iterm, prune  # noqa: E402

TTY = "/dev/ttys099"


class World:
    """The stand-in fleetwatch on disk, editable between refreshes."""

    def __init__(self, bare=False):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = standin.build(self.tmp.name)
        if bare:
            for d in ("sessions", "status"):
                for f in os.listdir(self.paths[d]):
                    os.remove(os.path.join(self.paths[d], f))
        self.iterm = {TTY}
        self.ttys = {standin.PARENT_PID: TTY}

    def reg(self, name, sid, status="idle", age=60, pid=standin.DEAD_PID):
        d = {"name": name, "sessionId": sid, "pid": pid, "kind": "interactive", "cwd": "/x",
             "status": status, "statusUpdatedAt": standin.ms(-age), "updatedAt": standin.ms(-age),
             "startedAt": standin.ms(-age)}
        with open(os.path.join(self.paths["sessions"], sid + ".json"), "w") as fh:
            json.dump(d, fh)

    def status(self, fname, **d):
        with open(os.path.join(self.paths["status"], fname), "w") as fh:
            json.dump(d, fh)

    def drop(self, sid=None, fname=None):
        if sid:
            os.remove(os.path.join(self.paths["sessions"], sid + ".json"))
        if fname:
            os.remove(os.path.join(self.paths["status"], fname))

    def snapshot(self):
        sections, stale, warnings = standin.collect_view(self.paths, show_all=True)
        jump = {"ttys": dict(self.ttys), "iterm": None if self.iterm is None else set(self.iterm), "err": None}
        groups, bad = config.load_groups()
        recs = data.build_records(self.paths, standin.NOW, [], ppids=standin.PPIDS)
        plan = prune.make_plan(self.paths, standin.NOW, recs, config.default_prune())
        return fapp.Snapshot(sections, stale, standin.NOW, warnings, 21, jump, groups, bad, plan)

    def close(self):
        self.tmp.cleanup()


def run(coro):
    return asyncio.run(coro)


async def refresh(app, pilot):
    before = app.refreshes
    app.refresh_now()
    await settle(pilot, lambda: app.refreshes > before, "the refresh to finish")


async def boot(app, pilot):
    await settle(pilot, lambda: app.refreshes, "the first refresh")
    await pilot.pause()


class PruneModalTests(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.w.status("old.json", session="Old Done", sessionId="od1", updated=standin.iso(-9 * 86400))
        self.w.status("openq.json", session="Old Asker", sessionId="oa1", updated=standin.iso(-9 * 86400),
                      questions=["Still open?"])
        self.old = os.path.join(self.w.paths["status"], "old.json")
        for sid in ("od1", "oa1"):
            self.transcript(sid)

    def transcript(self, sid, title=None):
        folder = os.path.join(self.w.paths["projects"], "-some-project")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, sid + ".jsonl")
        with open(path, "w") as fh:
            fh.write("{}\n")
            if title:
                fh.write(json.dumps({"type": "custom-title", "customTitle": title}, separators=(",", ":")) + "\n")
        os.utime(path, (standin.NOW - 9 * 86400, standin.NOW - 9 * 86400))

    def tearDown(self):
        self.w.close()

    def app(self):
        app = fapp.FleetwatchApp(self.w.snapshot, interval=3600)
        app.prune_clock = lambda: standin.NOW
        return app

    def add_named_and_unknown(self):
        self.w.status("named.json", session="Pricing Page", sessionId="nm1", updated=standin.iso(-9 * 86400))
        self.transcript("nm1", "Pricing Page")
        self.w.status("lost.json", session="Lost Name", sessionId="ls1", updated=standin.iso(-9 * 86400))

    def dialog_text(self, app):
        return "\n".join(str(w.render()) for w in app.screen.query("Static"))

    def test_refresh_footer_callback_after_exit_and_unmount(self):
        async def go():
            app = self.app()
            async with app.run_test(size=(120, 40)) as pilot:
                await boot(app, pilot)
                footer = app.query_one("#footer")
                callback = app.lists[0].on_move
                before = app.footer_plain
                refreshes = app.refreshes
                app.exit()
                with mock.patch.object(footer, "update") as update:
                    callback()
                    app.apply(self.w.snapshot())
                    update.assert_not_called()
            callback()
            self.assertEqual(before, app.footer_plain)
            self.assertEqual(refreshes, app.refreshes)
        run(go())

    def test_refresh_footer_callback_with_unmounted_footer(self):
        async def go():
            app = self.app()
            async with app.run_test(size=(120, 40)) as pilot:
                await boot(app, pilot)
                await app.query_one("#footer").remove()
                before = app.footer_plain
                callback = app.lists[0].on_move
                callback()
            callback()
            self.assertEqual(before, app.footer_plain)
        run(go())

    def test_the_dialog_lists_only_unnamed_sessions_and_keeps_the_others_apart(self):
        self.add_named_and_unknown()

        async def go():
            app = self.app()
            async with app.run_test(size=(120, 40)) as pilot:
                await boot(app, pilot)
                await pilot.press("P")
                await settle(pilot, lambda: isinstance(app.screen, fapp.PruneScreen) and "ready" in self.dialog_text(app), "the prune dialog")
                text = self.dialog_text(app)
                self.assertIn("1 ready · unnamed sessions only", text)
                self.assertLess(text.index("Old Done"), text.index("Kept: named session (1)"))
                self.assertIn("Kept: could not tell if named (1)", text)
                self.assertIn("n include named sessions", text)
                self.assertLess(text.index("Kept: named session"), text.index("Pricing Page"))
        run(go())

    def test_n_includes_named_sessions_and_y_prunes_them_but_never_the_unknown(self):
        self.add_named_and_unknown()

        async def go():
            app = self.app()
            async with app.run_test(size=(120, 40)) as pilot:
                await boot(app, pilot)
                await pilot.press("P")
                await settle(pilot, lambda: isinstance(app.screen, fapp.PruneScreen) and "ready" in self.dialog_text(app), "the prune dialog")
                await pilot.press("n")
                await settle(pilot, lambda: "2 ready · named sessions included" in self.dialog_text(app), "the named sessions to be included")
                text = self.dialog_text(app)
                self.assertIn("2 ready · named sessions included", text)
                self.assertNotIn("Kept: named session", text)
                self.assertIn("n leave out named sessions", text)
                self.assertIn("named session, not live", text)
                await pilot.press("n")
                await settle(pilot, lambda: "1 ready · unnamed sessions only" in self.dialog_text(app), "the named sessions to be left out")
                self.assertIn("1 ready · unnamed sessions only", self.dialog_text(app))
                await pilot.press("n", "y")
                status = self.w.paths["status"]
                await settle(pilot, lambda: not os.path.exists(os.path.join(status, "named.json")), "the prune")
                await settle(pilot, lambda: "pruned" in (app.status_text or ""), "the prune message")  # the app's refresh must finish before it exits
                self.assertFalse(os.path.exists(os.path.join(status, "named.json")))
                self.assertFalse(os.path.exists(self.old))
                self.assertTrue(os.path.exists(os.path.join(status, "lost.json")))
        run(go())

    def test_the_default_y_leaves_a_named_session_alone(self):
        self.add_named_and_unknown()

        async def go():
            app = self.app()
            async with app.run_test(size=(120, 40)) as pilot:
                await boot(app, pilot)
                await pilot.press("P")
                await settle(pilot, lambda: isinstance(app.screen, fapp.PruneScreen) and "ready" in self.dialog_text(app), "the prune dialog")
                await pilot.press("y")
                await settle(pilot, lambda: not os.path.exists(self.old), "the prune")
                await settle(pilot, lambda: "pruned" in (app.status_text or ""), "the prune message")  # the app's refresh must finish before it exits
                self.assertTrue(os.path.exists(os.path.join(self.w.paths["status"], "named.json")))
        run(go())

    def test_p_lists_candidates_and_escape_cancels(self):
        async def go():
            app = self.app()
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                await pilot.press("P")
                await settle(pilot, lambda: isinstance(app.screen, fapp.PruneScreen) and "ready" in self.dialog_text(app), "the prune dialog")
                self.assertIsInstance(app.screen, fapp.PruneScreen)
                text = "\n".join(str(w.render()) for w in app.screen.query("Static"))
                self.assertIn("Old Done", text)
                self.assertIn("Kept: has open items", text)
                self.assertIn("Old Asker", text)
                await pilot.press("escape")
                await settle(pilot, lambda: not isinstance(app.screen, fapp.PruneScreen), "the prune dialog to close")
                self.assertNotIsInstance(app.screen, fapp.PruneScreen)
                self.assertTrue(os.path.isfile(self.old))
        run(go())

    def test_y_prunes_and_stale_header_counts_ready_files(self):
        async def go():
            app = self.app()
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                await pilot.press("3")
                self.assertIn("1 ready to prune (P)", app.lists[2].visible_text())
                await pilot.press("P")
                await settle(pilot, lambda: isinstance(app.screen, fapp.PruneScreen) and "ready" in self.dialog_text(app), "the prune dialog")
                await pilot.press("y")
                await settle(pilot, lambda: not os.path.exists(self.old), "the prune")
                self.assertFalse(os.path.exists(self.old))
                self.assertTrue(os.path.isfile(os.path.join(self.w.paths["status"], ".pruned", "old.json")))
                self.assertTrue(os.path.isfile(os.path.join(self.w.paths["status"], "openq.json")))
                await settle(pilot, lambda: "pruned 1" in (app.status_text or ""), "the prune message")
                self.assertIn("pruned 1", app.status_text or "")
        run(go())

    def test_help_lists_the_key(self):
        self.assertTrue(any(l.lstrip().startswith("P ") for l in fapp.HELP_LINES))


class AppTests(unittest.TestCase):
    def setUp(self):
        self.w = World()

    def tearDown(self):
        self.w.close()

    def app(self):
        return fapp.FleetwatchApp(self.w.snapshot, interval=3600)

    def test_tab_switch_keys_tab_and_click(self):
        async def go():
            app = self.app()
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                self.assertEqual(app.active, 0)
                for key, want in (("2", 1), ("3", 2), ("4", 3), ("5", 4), ("6", 5), ("1", 0)):
                    await pilot.press(key)
                    self.assertEqual(app.active, want)
                await pilot.press("tab")
                self.assertEqual(app.active, 1)
                await pilot.press("shift+tab", "shift+tab")
                self.assertEqual(app.active, 5)
                await pilot.press("tab")
                self.assertEqual(app.active, 0)
                tabs = app.query_one(fapp.TabBar)
                x = tabs._spans[2][0] + 2
                await pilot.click(fapp.TabBar, offset=(x, 0))
                self.assertEqual(app.active, 2)
        run(go())

    def test_tab_labels_carry_counts(self):
        async def go():
            app = self.app()
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                plain = app.query_one(fapp.TabBar).plain
                snap = app.snapshot
                self.assertEqual(snap.counts[0], 3)   # stuck, asker, and Quiet One's undated task
                for i, (title, n) in enumerate(zip(("Needs you", "Your to-dos", "Sessions"),
                                                   snap.counts)):
                    self.assertIn("%d %s · %d" % (i + 1, title, n), plain)
                self.assertEqual(snap.counts[1], 8)   # 6 dated and 2 undated items
        run(go())

    def test_narrow_terminal_keeps_tab_bar_whole(self):
        async def go():
            app = self.app()
            async with app.run_test(size=(60, 20)) as pilot:
                await boot(app, pilot)
                plain = app.query_one(fapp.TabBar).plain
                self.assertLessEqual(len(plain), 58)
                for i in "12345":
                    self.assertIn(i + " ", plain)
        run(go())

    def test_a_header_too_long_for_the_width_ends_in_an_ellipsis(self):
        async def go():
            app = self.app()
            async with app.run_test(size=(100, 20)) as pilot:
                await boot(app, pilot)
                for h in (app.snapshot.header, app.snapshot.header_mid, app.snapshot.header_short):
                    h.append(" · " + "x" * 120)
                app.show_header()
                await pilot.pause()
                line = "".join(seg.text for seg in app.query_one("#top").render_line(0)).rstrip()
                self.assertLessEqual(len(line), 100)
                self.assertTrue(line.endswith("\u2026"), line)
        run(go())

    def test_stuck_row_sorts_first(self):
        # Asker has more questions than the stuck session; stuck still comes first.
        self.w.status("asker2.json", session="Asker", persona="Piper",
                      updated=standin.iso(-40 * 60),
                      questions=["a?", "b?", "c?", "d?", "e?"])
        async def go():
            app = self.app()
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                keys = app.lists[0]._order
                self.assertEqual(keys[0], rowkeys.needs("s1"))
                self.assertEqual(app.lists[0].cursor, rowkeys.needs("s1"))
                self.assertIn("stuck on a prompt 6m", app.lists[0].visible_text())
        run(go())

    def test_expand_collapse_and_all(self):
        async def go():
            app = self.app()
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                lst = app.lists[0]
                self.assertNotIn("1. Which branch", lst.visible_text())
                await pilot.press("space")
                text = lst.visible_text()
                self.assertIn("▾ Stuck Session", text)
                self.assertIn("1. Which branch should the fix land on?", text)
                self.assertIn("2. Helper question that rolls up [wt-helper-1]", text)
                await pilot.press("left")
                self.assertNotIn("1. Which branch", lst.visible_text())
                await pilot.press("right")
                self.assertIn("1. Which branch", lst.visible_text())
                await pilot.press("left", "c")
                self.assertNotIn("1. Which branch", lst.visible_text())
                await pilot.press("e")
                text = lst.visible_text()
                self.assertIn("1. Which branch", text)
                self.assertIn("1. Approve the schema change? · 3.0h", text)
                self.assertIn("Needs a date: Email the registrar about the term dates", text)
                await pilot.press("c")
                self.assertNotIn("1. Approve the schema change", lst.visible_text())
        run(go())

    def test_todos_tab_orders_undated_then_all_dated_items(self):
        async def go():
            app = fapp.FleetwatchApp(self.w.snapshot, interval=3600,
                                     state_path=os.path.join(self.w.tmp.name, "state.json"))
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                await pilot.press("2", "G", "G")           # the flat list: time, folder, then no groups
                lst = app.current
                text = lst.visible_text()
                order = [text.index(w) for w in ("Email the registrar", "Write the ITS ticket", "Overdue thing",
                                                 "Team meeting", "Pens down", "Dev deploy", "Faculty interviews",
                                                 "Spring launch")]
                self.assertEqual(order, sorted(order))
                keys = lst._order
                self.assertTrue(all(k.startswith("todo:") for k in keys[:2]))
                self.assertEqual(len(keys), 8)
                self.assertTrue(all(k.startswith("up:") for k in keys[2:]))
                self.assertIn("Dev deploy  Asker+Worker", text)
                spring_key = keys[-1]
                lst.move_to(spring_key)
                await refresh(app, pilot)
                self.assertIn("Spring launch", lst.visible_text())
                self.assertEqual(lst.cursor, spring_key)
        run(go())

    def test_sessions_groups_and_helper_count(self):
        async def go():
            app = self.app()
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                await pilot.press("3")
                lst = app.current
                text = lst.visible_text()
                for head in ("▾ Working · 2", "▾ Gone quiet · 1", "▾ Idle · 2", "▸ Stale · 1"):
                    self.assertIn(head, text)
                self.assertIn("1 helper", text)
                lst.move_to(rowkeys.ses("s1"))
                await pilot.press("space")
                self.assertIn("↳ wt-helper-1", lst.visible_text())
        run(go())

    def test_empty_states(self):
        w = World(bare=True)
        self.addCleanup(w.close)
        async def go():
            app = fapp.FleetwatchApp(w.snapshot, interval=3600, paths=w.paths)
            async with app.run_test(size=(80, 24)) as pilot:
                await boot(app, pilot)
                await settle(pilot, lambda: app.resume_data is not None, "empty Resume scan")
                for key, msg in (("1", "Nothing waiting on you"), ("2", "No to-dos for you"),
                                 ("3", "No sessions found"), ("4", "No custom-named session is parked or stopped"),
                                 ("5", "No indexes are registered")):
                    await pilot.press(key)
                    self.assertIn(msg, app.current.render_line(0).text)
        run(go())

    def test_cursor_and_expansion_survive_a_refresh_that_adds_and_removes(self):
        self.w.reg("Newcomer", "n1", status="waiting", age=3000)
        self.w.status("n.json", session="Newcomer", updated=standin.iso(-3000), questions=["hello?"])
        async def go():
            app = self.app()
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                lst = app.lists[0]
                await pilot.press("down")
                self.assertEqual(lst.cursor, rowkeys.needs("s2"))
                await pilot.press("space")
                await pilot.press("2")
                await pilot.press("down", "down")
                cursor2 = app.lists[1].cursor
                await pilot.press("1")
                # a new session appears above, another vanishes
                self.w.reg("Another", "n2", status="waiting", age=10)
                self.w.status("n2.json", session="Another", updated=standin.iso(-10), questions=["x?", "y?"])
                self.w.drop(sid="n1", fname="n.json")
                await refresh(app, pilot)
                self.assertEqual(app.active, 0)
                self.assertEqual(lst.cursor, rowkeys.needs("s2"))
                self.assertIn("1. Approve the schema change?", lst.visible_text())
                self.assertIn(rowkeys.needs("n2"), lst._order)
                self.assertNotIn(rowkeys.needs("n1"), lst._order)
                self.assertEqual(app.lists[1].cursor, cursor2)
        run(go())

    def test_tied_rows_keep_their_order_when_update_times_change(self):
        self.w.status("a1.json", session="Alpha", updated=standin.iso(-500), questions=["q?"])
        self.w.status("b1.json", session="Beta", updated=standin.iso(-100), questions=["q?"])
        self.w.reg("Alpha", "al", status="idle", age=500)
        self.w.reg("Beta", "be", status="idle", age=100)
        self.w.status("asker.json", session="Asker", persona="Piper", updated=standin.iso(-2400),
                      questions=["a?", "b?"])
        async def go():
            app = self.app()
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                await pilot.press("s")      # most questions: Alpha and Beta tie on one question each
                self.assertEqual(app.sorts[0], "count")
                before = list(app.lists[0]._order)
                self.assertLess(before.index(rowkeys.needs("al")), before.index(rowkeys.needs("be")))
                self.w.status("a1.json", session="Alpha", updated=standin.iso(-5), questions=["q?"])
                self.w.reg("Alpha", "al", status="idle", age=5)
                await refresh(app, pilot)
                self.assertEqual(app.lists[0]._order, before)
        run(go())

    def test_cursor_moves_to_neighbour_when_its_session_vanishes(self):
        async def go():
            app = self.app()
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                lst = app.lists[0]
                await pilot.press("down")
                self.assertEqual(lst.cursor, rowkeys.needs("s2"))
                self.w.drop(fname="asker.json")
                await refresh(app, pilot)
                self.assertEqual(lst.cursor, rowkeys.needs("s4"))
                self.assertNotIn(rowkeys.needs("s2"), lst._order)
        run(go())

    def test_scroll_offset_and_screen_position_survive_a_refresh(self):
        for i in range(40):
            self.w.reg("Idle%02d" % i, "idle%d" % i, status="idle", age=600 + i)
        async def go():
            app = self.app()
            async with app.run_test(size=(80, 14)) as pilot:
                await boot(app, pilot)
                await pilot.press("3")
                lst = app.current
                await pilot.press("pagedown", "pagedown")
                await settle(pilot, lambda: lst.scroll_y > 0, "the list to scroll")
                scroll, cursor = lst.scroll_y, lst.cursor
                self.assertGreater(scroll, 0)
                row = lst._spans[cursor][0] - lst.scroll_y
                await refresh(app, pilot)
                self.assertEqual(lst.cursor, cursor)
                self.assertEqual(lst.scroll_y, scroll)
                # a session appears above the cursor; the cursor stays on the same screen row
                self.w.reg("Aaa newcomer", "new1", status="busy", age=1)
                await refresh(app, pilot)
                self.assertEqual(lst.cursor, cursor)
                self.assertEqual(lst._spans[lst.cursor][0] - lst.scroll_y, row)
        run(go())

    def test_status_expires_and_refresh_key(self):
        async def go():
            app = self.app()
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                n = app.refreshes
                await pilot.press("r")
                await settle(pilot, lambda: app.refreshes > n, "the refresh")
                self.assertGreater(app.refreshes, n)
        run(go())

    def test_help_opens_and_escape_closes_while_other_keys_do_not(self):
        async def go():
            app = self.app()
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                await pilot.press("question_mark")
                self.assertEqual(type(app.screen).__name__, "HelpScreen")
                await pilot.press("x")             # not a closing key: help scrolls, so it stays up
                self.assertEqual(type(app.screen).__name__, "HelpScreen")
                await pilot.press("escape")
                self.assertEqual(type(app.screen).__name__, "Screen")
                await pilot.press("q")
        run(go())

    def test_untrusted_text_is_cleaned_and_markup_is_literal(self):
        evil = "Evil\x1b]0;pwn\x07[red]x[/red]\x9b"
        self.w.reg(evil, "ev1", status="waiting", age=30)
        self.w.status("ev.json", session=evil, updated=standin.iso(-30),
                      questions=["do it\x1b[31m now [bold]ok[/bold]"])
        async def go():
            app = self.app()
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                await pilot.press("e")
                text = app.lists[0].visible_text()
                self.assertNotIn("\x1b", text)
                self.assertNotIn("\x07", text)
                self.assertIn("[red]x[/red]", text)
                self.assertIn("[bold]ok[/bold]", text)
        run(go())


class JumpAppTests(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.calls = []

        def fake_osascript(script, args=()):
            self.calls.append((script, list(args)))
            return True, "ok"
        self.patch = mock.patch.object(iterm, "osascript", fake_osascript)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.w.close()

    async def wait_calls(self, pilot, app, n=1):
        await settle(pilot, lambda: len(self.calls) >= n, "the osascript call")
        await settle(pilot, lambda: (app.status_text or "").startswith("jumped"), "the jump message")

    def test_g_jumps_with_the_right_tty_as_argv(self):
        async def go():
            app = fapp.FleetwatchApp(self.w.snapshot, interval=3600)
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                await pilot.press("g")
                await self.wait_calls(pilot, app)
                self.assertEqual(len(self.calls), 1)
                script, args = self.calls[0]
                self.assertEqual(args, [TTY])
                self.assertNotIn(TTY, script)
                self.assertEqual(app.status_text, "jumped to Stuck Session")
        asyncio.run(go())

    def test_g_on_a_dated_todo_row_jumps_to_its_session(self):
        self.w.status("stuck2.json", session="Stuck Session", persona="Robin", updated=standin.iso(-6 * 60),
                      questions=["Which branch should the fix land on?"],
                      upcoming=[{"what": "Review the PR", "due": "2026-10-20", "kind": "meeting"}])
        async def go():
            app = fapp.FleetwatchApp(self.w.snapshot, interval=3600)
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                await pilot.press("2")
                await pilot.press("e")
                lst = app.current
                key = next(k for k in lst._order if "Review the PR" in lst._by_key[k].head.plain)
                lst.move_to(key)
                await pilot.press("g")
                await self.wait_calls(pilot, app)
                self.assertEqual(self.calls[-1][1], [TTY])
        asyncio.run(go())

    def test_session_not_in_iterm_gets_a_toast_and_no_call(self):
        self.w.iterm = {"/dev/ttys500"}
        async def go():
            app = fapp.FleetwatchApp(self.w.snapshot, interval=3600)
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                await pilot.press("g")
                await settle(pilot, lambda: "not in an iTerm2 tab" in (app.status_text or ""), "the toast")
                self.assertEqual(self.calls, [])
                self.assertIn("not in an iTerm2 tab", app.status_text)
        asyncio.run(go())

    def test_exited_session_toast_and_unreachable_iterm_toast(self):
        async def go():
            app = fapp.FleetwatchApp(self.w.snapshot, interval=3600)
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                await pilot.press("down", "g")
                self.assertIn("is not running", app.status_text)
                self.w.iterm = None
                snap = self.w.snapshot()
                snap.jump = {"ttys": {}, "iterm": None, "err": "iTerm2 is not running"}
                app.apply(snap)
                await pilot.press("up", "g")
                await settle(pilot, lambda: "could not reach iTerm2" in (app.status_text or ""), "the toast")
                self.assertEqual(app.status_text, "could not reach iTerm2: iTerm2 is not running")
                self.assertEqual(self.calls, [])
        asyncio.run(go())

    def test_osascript_failure_becomes_a_status_line(self):
        self.patch.stop()
        with mock.patch.object(iterm, "osascript", lambda s, a=(): (False, "Not authorized")):
            async def go():
                app = fapp.FleetwatchApp(self.w.snapshot, interval=3600)
                async with app.run_test(size=(100, 30)) as pilot:
                    await boot(app, pilot)
                    await pilot.press("g")
                    await settle(pilot, lambda: "could not reach iTerm2" in (app.status_text or ""), "the toast")
                    self.assertEqual(app.status_text, "could not reach iTerm2: Not authorized")
            asyncio.run(go())
        self.patch.start()


if __name__ == "__main__":
    unittest.main()
