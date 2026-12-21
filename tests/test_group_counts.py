"""Tests for #60: per-kind counts in group headers (Needs you, To-dos folder, Sessions)."""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import standin  # noqa: E402
import test_app  # noqa: E402,F401
from test_app import World, boot, refresh  # noqa: E402
from fleetwatch import app as fapp, config, data, holds, index_health, views, watches  # noqa: E402

HOME = os.path.expanduser("~")
LONG_GROUP = "alpha-bravo-charlie-delta-echo-foxtrot-g"   # 40 characters


def run(coro):
    return asyncio.run(coro)


class GroupCountsCase(unittest.TestCase):
    """Isolated bare World with temp config dir and groups.toml."""

    def setUp(self):
        self.cfg = tempfile.TemporaryDirectory()
        self.envpatch = mock.patch.dict(os.environ, {"FLEETWATCH_CONFIG_DIR": self.cfg.name})
        self.envpatch.start()
        self.w = World(bare=True)
        self.state = os.path.join(self.cfg.name, "state.json")
        self.groups_path = os.path.join(self.cfg.name, "groups.toml")

    def tearDown(self):
        self.envpatch.stop()
        self.w.close()
        self.cfg.cleanup()

    def write_groups(self, text):
        with open(self.groups_path, "w") as fh:
            fh.write(text)

    def reg(self, name, sid, cwd, status="idle", age=60, pid=standin.DEAD_PID):
        d = {
            "name": name, "sessionId": sid, "pid": pid, "kind": "interactive", "cwd": cwd,
            "status": status, "statusUpdatedAt": standin.ms(-age), "updatedAt": standin.ms(-age),
            "startedAt": standin.ms(-age),
        }
        with open(os.path.join(self.w.paths["sessions"], sid + ".json"), "w") as fh:
            json.dump(d, fh)

    def app(self):
        return fapp.FleetwatchApp(self.w.snapshot, interval=3600, state_path=self.state)

    def lines_for_key(self, lst, key):
        return [ln.plain.rstrip() for k, ln in lst._lines if k == key]


class BreakdownAndExactTextTests(GroupCountsCase):
    def test_silent_sessions_count_even_without_prompts_or_questions(self):
        self.write_groups('[[group]]\nname = "widget"\npaths = ["/Users/alex/widget"]\n')
        self.reg("Builder", "s1", "/Users/alex/widget", pid=standin.PARENT_PID)
        self.w.status("builder.json", session="Builder", sessionId="s1", updated=standin.iso(-3600),
                      cadence_min=10)
        snap = self.w.snapshot()
        tabs, _ = views.build_tabs(snap.view, snap.stale, snap.now, grouping=snap.grouping)
        self.assertEqual(tabs[0][0].head.plain, "widget · 1 silent")
        self.assertEqual(tabs[2][0].head.plain, "widget · 1 session · 1 silent")
        self.assertIn("~1", tabs[0][0].head_forms[-1].plain)

    def test_top_and_group_headers_count_parent_and_stuck_helper(self):
        self.write_groups('[[group]]\nname = "widget"\npaths = ["/Users/alex/widget"]\n')
        self.reg("Builder", "s1", "/Users/alex/widget", status="waiting", age=300, pid=standin.PARENT_PID)
        self.reg("wt-helper-1", "s2", "/Users/alex/widget", status="waiting", age=120, pid=standin.CHILD_PID)

        async def go():
            app = self.app()
            async with app.run_test(size=(140, 30)) as pilot:
                await boot(app, pilot)
                await pilot.press("G")
                self.assertIn("2 stuck", app.snapshot.header.plain)
                self.assertEqual(self.lines_for_key(app.lists[0], "grp:0:widget"), ["▾ widget · 2 prompts"])
        run(go())

    def test_sessions_counts_distinguish_live_sessions_with_the_same_name(self):
        self.reg("Deploy", "s1", "/Users/alex/widget", status="busy", pid=os.getpid())
        self.reg("Deploy", "s2", "/Users/alex/widget", pid=os.getpid())
        self.w.status("deploy.json", session="Deploy", sessionId="s1", updated=standin.iso(-60),
                      upcoming=[{"what": "Rotate staging key", "due": "2026-10-10", "kind": "todo"}])

        async def go():
            app = self.app()
            async with app.run_test(size=(140, 30)) as pilot:
                await boot(app, pilot)
                await pilot.press("3")
                sessions = app.lists[2]
                self.assertEqual(sessions._by_key["sesg:working"].head.plain, "Working · 1 session · 1 overdue")
                self.assertEqual(sessions._by_key["sesg:idle"].head.plain, "Idle · 1 session")
        run(go())

    def test_1_one_prompt_helper_two_questions_one_overdue_open_and_folded(self):
        # 1 prompt from a stuck helper, 2 questions on the session, 1 overdue to-do.
        self.write_groups('[[group]]\nname = "widget"\npaths = ["/Users/alex/widget"]\n')
        self.reg("Billing Bot", "s1", "/Users/alex/widget", status="idle", age=300, pid=standin.PARENT_PID)
        self.reg("wt-helper-1", "s2", "/Users/alex/widget", status="waiting", age=120, pid=standin.CHILD_PID)
        self.w.status(
            "billing.json", session="Billing Bot", sessionId="s1", updated=standin.iso(-300),
            questions=["Approve the retry?", "Keep the old timeout?"],
            upcoming=[{"what": "Rotate staging key", "due": "2026-10-10", "kind": "todo", "yours": True}],
        )

        async def go():
            app = self.app()
            async with app.run_test(size=(140, 30)) as pilot:
                await boot(app, pilot)
                await pilot.press("G")
                # Needs you: open
                needs = app.lists[0]
                self.assertEqual(
                    self.lines_for_key(needs, "grp:0:widget"),
                    ["▾ widget · 1 prompt · 2 questions · 1 overdue"],
                )
                # Fold the group header on Needs you: same text folded
                needs.move_to("grp:0:widget")
                await pilot.press("space")
                self.assertEqual(
                    self.lines_for_key(needs, "grp:0:widget"),
                    ["▸ widget · 1 prompt · 2 questions · 1 overdue"],
                )
                # Sessions: open (session count first)
                await pilot.press("3")
                ses = app.lists[2]
                self.assertEqual(
                    self.lines_for_key(ses, "grp:2:widget"),
                    ["▾ widget · 1 session · 1 prompt · 2 questions · 1 overdue"],
                )
                # Fold on Sessions: same text folded
                ses.move_to("grp:2:widget")
                await pilot.press("space")
                self.assertEqual(
                    self.lines_for_key(ses, "grp:2:widget"),
                    ["▸ widget · 1 session · 1 prompt · 2 questions · 1 overdue"],
                )
                # Ungrouped Sessions: Idle head leads with session count + breakdown
                await pilot.press("G")
                self.assertEqual(
                    self.lines_for_key(ses, "sesg:idle"),
                    ["▾ Idle · 1 session · 1 prompt · 2 questions · 1 overdue"],
                )
        run(go())

    def test_sessions_nothing_pending_and_styles(self):
        self.write_groups('[[group]]\nname = "widget"\npaths = ["/Users/alex/widget"]\n')
        self.reg("Alpha", "s1", "/Users/alex/widget", status="busy", age=60)
        self.reg("Beta", "s2", "/Users/alex/widget", status="idle", age=120)
        snap = self.w.snapshot()
        tabs, _ = views.build_tabs(snap.view, snap.stale, snap.now, grouping=snap.grouping)
        ses_grp = tabs[2][0]
        self.assertEqual(ses_grp.head.plain, "widget · 2 sessions")

        # Verify styles: group bold, separator dim, prompt and overdue bold red.
        self.reg("Gamma", "s3", "/Users/alex/widget", status="waiting", age=60, pid=standin.PARENT_PID)
        self.w.status(
            "gamma.json", session="Gamma", sessionId="s3", updated=standin.iso(-60),
            questions=["Ship now?"],
            upcoming=[
                {"what": "Late item", "due": "2026-10-10", "kind": "todo", "yours": True},
                {"what": "Today item", "due": "2026-10-18", "kind": "todo", "yours": True},
                {"what": "Undated item", "yours": True},
            ],
        )
        snap2 = self.w.snapshot()
        tabs2, _ = views.build_tabs(snap2.view, snap2.stale, snap2.now, grouping=snap2.grouping)
        node = tabs2[0][0]
        self.assertEqual(
            node.head.plain,
            "widget · 1 prompt · 1 question · 1 overdue · 1 due today · 1 to-do",
        )
        spans = {(node.head.plain[s.start:s.end], s.style) for s in node.head.spans}
        self.assertIn(("widget", "bold"), spans)
        self.assertIn((" · ", "dim"), spans)
        self.assertIn(("1 prompt", "bold red"), spans)
        self.assertIn(("1 overdue", "bold red"), spans)
        # Also verify breakdown deduplicates shared task IDs across sessions in the same group
        self.w.status(
            "alpha.json", session="Alpha", sessionId="s1", updated=standin.iso(-60),
            upcoming=[{"what": "Late item", "due": "2026-10-10", "kind": "todo", "yours": True}],
        )
        snap3 = self.w.snapshot()
        fy = [x for x in snap3.view["for_you"] if snap3.grouping.of(x["name"]) == "widget"]
        self.assertEqual(views.breakdown(needs=fy), {
            "prompt": 1, "silent": 0, "question": 1, "overdue": 1, "today": 1, "todo": 1,
        })

        # Verify stuck == 0 (0 seconds) still counts as 1 prompt.
        self.assertEqual(
            views.breakdown(needs=[{"stuck": 0, "helper_stuck": [], "qs": [], "tasks": []}]),
            {"prompt": 1, "silent": 0, "question": 0, "overdue": 0, "today": 0, "todo": 0},
        )

    def test_2_todos_folder_groups_count_overdue_today_and_other(self):
        self.write_groups(
            '[[group]]\nname = "widget"\npaths = ["/Users/alex/widget"]\n'
            '[[group]]\nname = "docs"\npaths = ["/Users/alex/docs"]\n'
        )
        self.reg("Builder", "s1", "/Users/alex/widget", status="idle", age=60)
        self.reg("Writer", "s2", "/Users/alex/docs", status="idle", age=60)
        self.w.status(
            "builder.json", session="Builder", sessionId="s1", updated=standin.iso(-60),
            upcoming=[
                {"what": "Missed yesterday", "due": "2026-10-17", "kind": "todo", "yours": True},
                {"what": "Missed earlier today", "due": "2026-10-18T10:00:00-06:00", "kind": "todo", "yours": True},
                {"what": "Due later today", "due": "2026-10-18T18:00:00-06:00", "kind": "todo", "yours": True},
                {"what": "No date yet", "yours": True},
                {"what": "Next week task", "due": "2026-10-25", "kind": "todo", "yours": True},
            ],
        )
        self.w.status(
            "writer.json", session="Writer", sessionId="s2", updated=standin.iso(-60),
            upcoming=[{"what": "Publish guide", "due": "2026-10-22", "kind": "todo", "yours": True}],
        )

        async def go():
            app = self.app()
            async with app.run_test(size=(140, 30)) as pilot:
                await boot(app, pilot)
                await pilot.press("2", "G")      # time -> folder
                todos = app.lists[1]
                self.assertEqual(
                    self.lines_for_key(todos, "grp:1:widget"),
                    ["▾ widget · 2 overdue · 1 due today · 2 to-dos"],
                )
                self.assertEqual(
                    self.lines_for_key(todos, "grp:1:docs"),
                    ["▾ docs · 1 to-do"],
                )
                # Fold widget: same text folded
                todos.move_to("grp:1:widget")
                await pilot.press("space")
                self.assertEqual(
                    self.lines_for_key(todos, "grp:1:widget"),
                    ["▸ widget · 2 overdue · 1 due today · 2 to-dos"],
                )
        run(go())

    def test_3_counts_follow_status_file_change_and_refresh(self):
        self.write_groups('[[group]]\nname = "widget"\npaths = ["/Users/alex/widget"]\n')
        self.reg("Billing Bot", "s1", "/Users/alex/widget", status="idle", age=60)
        self.w.status(
            "billing.json", session="Billing Bot", sessionId="s1", updated=standin.iso(-60),
            questions=["First question?", "Second question?"],
            upcoming=[{"what": "Late task", "due": "2026-10-10", "kind": "todo", "yours": True}],
        )

        async def go():
            app = self.app()
            async with app.run_test(size=(140, 30)) as pilot:
                await boot(app, pilot)
                await pilot.press("G")
                self.assertEqual(
                    self.lines_for_key(app.lists[0], "grp:0:widget"),
                    ["▾ widget · 2 questions · 1 overdue"],
                )
                await pilot.press("2", "G")
                self.assertEqual(
                    self.lines_for_key(app.lists[1], "grp:1:widget"),
                    ["▾ widget · 1 overdue"],
                )
                await pilot.press("3")
                self.assertEqual(
                    self.lines_for_key(app.lists[2], "grp:2:widget"),
                    ["▾ widget · 1 session · 2 questions · 1 overdue"],
                )
                # Update status file: answer one question, clear overdue, add today + future to-do.
                self.w.status(
                    "billing.json", session="Billing Bot", sessionId="s1", updated=standin.iso(-30),
                    questions=["First question?"],
                    upcoming=[
                        {"what": "Today task", "due": "2026-10-18", "kind": "todo", "yours": True},
                        {"what": "Later task", "due": "2026-10-25", "kind": "todo", "yours": True},
                    ],
                )
                await refresh(app, pilot)
                self.assertEqual(
                    self.lines_for_key(app.lists[0], "grp:0:widget"),
                    ["▾ widget · 1 question · 1 due today"],
                )
                self.assertEqual(
                    self.lines_for_key(app.lists[1], "grp:1:widget"),
                    ["▾ widget · 1 due today · 1 to-do"],
                )
                self.assertEqual(
                    self.lines_for_key(app.lists[2], "grp:2:widget"),
                    ["▾ widget · 1 session · 1 question · 1 due today · 1 to-do"],
                )
        run(go())


class WidthAndAccessibilityTests(GroupCountsCase):
    def _seed_full_widget(self, group_name="widget"):
        self.write_groups('[[group]]\nname = "%s"\npaths = ["/Users/alex/widget"]\n' % group_name)
        self.reg("Billing Bot", "s1", "/Users/alex/widget", status="waiting", age=120, pid=standin.PARENT_PID)
        self.w.status(
            "billing.json", session="Billing Bot", sessionId="s1", updated=standin.iso(-120),
            questions=["Q1?", "Q2?", "Q3?"],
            upcoming=[
                {"what": "Over 1", "due": "2026-10-10", "kind": "todo", "yours": True},
                {"what": "Over 2", "due": "2026-10-12", "kind": "todo", "yours": True},
                {"what": "Today 1", "due": "2026-10-18", "kind": "todo", "yours": True},
                {"what": "Todo 1", "yours": True},
                {"what": "Todo 2", "yours": True},
                {"what": "Todo 3", "yours": True},
                {"what": "Todo 4", "yours": True},
            ],
        )

    def test_4_widths_pick_f1_f1_f1_f2_f3_and_resize_repicks(self):
        self._seed_full_widget("widget")
        f1 = "▾ widget · 1 prompt · 3 questions · 2 overdue · 1 due today · 4 to-dos"
        f2 = "▾ widget · 1 stuck · 3 q · 2 overdue · 1 today · 4 to-do"
        f3 = "▾ widget · !1 ?3 ⏰2 ◷1 ✎4"
        expected = [(140, f1), (100, f1), (78, f1), (60, f2), (47, f3)]

        for width, want in expected:
            async def go(w=width, exp=want):
                app = fapp.FleetwatchApp(self.w.snapshot, interval=3600,
                                         state_path=os.path.join(self.cfg.name, "state-w%d.json" % w))
                async with app.run_test(size=(w, 30)) as pilot:
                    await boot(app, pilot)
                    await pilot.press("G")
                    lines = self.lines_for_key(app.lists[0], "grp:0:widget")
                    self.assertEqual(lines, [exp], "width=%d" % w)
            run(go())

        # Also check live resize re-picks across widths without rebuilding nodes.
        async def resize_go():
            app = fapp.FleetwatchApp(self.w.snapshot, interval=3600,
                                     state_path=os.path.join(self.cfg.name, "state-resize.json"))
            async with app.run_test(size=(140, 30)) as pilot:
                await boot(app, pilot)
                await pilot.press("G")
                for w, exp in ((140, f1), (60, f2), (47, f3), (78, f1)):
                    await pilot.resize_terminal(w, 30)
                    await pilot.pause()
                    self.assertEqual(self.lines_for_key(app.lists[0], "grp:0:widget"), [exp], "resize=%d" % w)
        run(resize_go())

        # Check Sessions F1, F2, F3 formats as well.
        async def sessions_widths():
            app = fapp.FleetwatchApp(self.w.snapshot, interval=3600,
                                     state_path=os.path.join(self.cfg.name, "state-ses.json"))
            async with app.run_test(size=(140, 30)) as pilot:
                await boot(app, pilot)
                await pilot.press("G", "3")
                self.assertEqual(
                    self.lines_for_key(app.lists[2], "grp:2:widget"),
                    ["▾ widget · 1 session · 1 prompt · 3 questions · 2 overdue · 1 due today · 4 to-dos"],
                )
                await pilot.resize_terminal(78, 30)
                await pilot.pause()
                self.assertEqual(
                    self.lines_for_key(app.lists[2], "grp:2:widget"),
                    ["▾ widget · 1 · 1 stuck · 3 q · 2 overdue · 1 today · 4 to-do"],
                )
                await pilot.resize_terminal(47, 30)
                await pilot.pause()
                self.assertEqual(
                    self.lines_for_key(app.lists[2], "grp:2:widget"),
                    ["▾ widget · 1 · !1 ?3 ⏰2 ◷1 ✎4"],
                )
        run(sessions_widths())

    def test_5_forty_char_group_name_at_47_wraps_and_is_not_cut(self):
        self.assertEqual(len(LONG_GROUP), 40)
        self._seed_full_widget(LONG_GROUP)

        async def go():
            app = self.app()
            async with app.run_test(size=(47, 30)) as pilot:
                await boot(app, pilot)
                await pilot.press("G")
                lines = self.lines_for_key(app.lists[0], "grp:0:" + LONG_GROUP)
                self.assertGreater(len(lines), 1, lines)
                joined = " ".join(ln.strip() for ln in lines)
                self.assertIn(LONG_GROUP, joined)
                self.assertIn("!1", joined)
                self.assertIn("?3", joined)
                self.assertIn("⏰2", joined)
                self.assertIn("◷1", joined)
                self.assertIn("✎4", joined)
        run(go())

    def test_6_no_color_keeps_meaning_in_f1_and_f2_words(self):
        self._seed_full_widget("widget")
        from rich.color import Color
        from textual.color import Color as TC

        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            for width, words in (
                (100, ("widget", "1 prompt", "3 questions", "2 overdue", "1 due today", "4 to-dos")),
                (60, ("widget", "1 stuck", "3 q", "2 overdue", "1 today", "4 to-do")),
            ):
                async def go(w=width, want=words):
                    app = fapp.FleetwatchApp(self.w.snapshot, interval=3600,
                                             state_path=os.path.join(self.cfg.name, "state-nc%d.json" % w))
                    async with app.run_test(size=(w, 30)) as pilot:
                        await boot(app, pilot)
                        await pilot.press("G")
                        self.assertTrue(app.no_color)
                        colors = set()
                        for strip in app.screen._compositor.render_strips():
                            for flt in app._filters:
                                strip = strip.apply_filter(flt, TC.parse("black"))
                            for seg in strip:
                                if seg.style:
                                    colors |= {seg.style.color, seg.style.bgcolor}
                        self.assertEqual(colors - {None, Color.default()}, set())
                        text = "\n".join(self.lines_for_key(app.lists[0], "grp:0:widget"))
                        for word in want:
                            self.assertIn(word, text)
                run(go())

        # F3 legend is documented in HELP_NOTES.
        help_text = "\n".join(fapp.HELP_NOTES)
        for marker in views.BREAKDOWN_MARKERS.values():
            self.assertIn(marker, help_text)

    def test_7_unchanged_headers_still_read_dot_n(self):
        # Indexes (tab and Needs you problem section)
        idx = index_health.Health(
            name="notes", group="shared", kind="session", state="failed", reason="build",
            finished=standin.NOW - 600, stale_after=172800, owner="Billing Bot", owner_id="s1",
        )
        self.assertEqual(views.index_problem_group([idx], standin.NOW).head.plain, "Indexes · 1")
        self.assertEqual(views.index_nodes([idx], standin.NOW)[0].head.plain, "shared · 1")

        # Watches
        wrow = watches.BoardRow(
            key="watch:s1", sid="s1", owner="Billing Bot", owner_state="active",
            repo="example-org/widget", parts=["1 PR"], error=None, kind="pr", checked=standin.NOW - 60,
        )
        self.assertEqual(views.watch_group([wrow], standin.NOW).head.plain, "Watches · 1")

        # Resume (Parked and folder group)
        groups = config.Groups(rules=[("widget", ["/Users/alex/widget"])])
        entries = [
            {"name": "Parked One", "sid": "r1", "persona": None, "last": standin.NOW - 100,
             "cwd": "/Users/alex/widget", "parked": True, "parked_at": standin.NOW - 50,
             "note": "waiting", "path": None, "status": None, "held": False,
             "folder_ok": True, "archived": False, "kind": "interactive"},
            {"name": "Stopped One", "sid": "r2", "persona": None, "last": standin.NOW - 200,
             "cwd": "/Users/alex/widget", "parked": False, "parked_at": None,
             "note": None, "path": None, "status": None, "held": False,
             "folder_ok": True, "archived": False, "kind": "interactive"},
        ]
        res = views.resume_nodes(entries, standin.NOW, groups=groups)
        self.assertEqual([n.head.plain for n in res], ["Parked · 1", "widget · 1"])

        # Snoozed and done, Stale, Unattached helpers, To-dos time slots
        self.reg("Billing Bot", "s1", "/Users/alex/widget", status="idle", age=60)
        self.reg("wt-orphan-1", "s2", "/Users/alex/widget", status="idle", age=60)   # unattached helper
        self.reg("Old One", "s3", "/Users/alex/widget", status="idle", age=5 * 86400)   # stale
        self.w.status(
            "billing.json", session="Billing Bot", sessionId="s1", updated=standin.iso(-60),
            upcoming=[
                {"what": "Late item", "due": "2026-10-10", "kind": "todo", "yours": True},
                {"what": "Today item", "due": "2026-10-18", "kind": "todo", "yours": True},
                {"what": "Held item", "due": "2026-10-22", "kind": "todo", "yours": True},
            ],
        )
        sections, stale, _ = standin.collect_view(self.w.paths, show_all=True)
        raw_view = data.build_view(sections, standin.NOW, 21, stale)
        held_row = next(r for r in data.timeline_rows(raw_view["timeline"]) if r["what"] == "Held item")
        h = holds.Holds()
        h.done(held_row["keys"])
        view = data.build_view(sections, standin.NOW, 21, stale, h)

        self.assertEqual(views.held_group(view, h, standin.NOW).head.plain, "Snoozed and done · 1")
        ses_nodes = views.sessions_nodes(view, stale, standin.NOW)
        by_key = {n.key: n.head.plain for n in ses_nodes}
        self.assertEqual(by_key["sesg:orphans"], "Unattached helpers · 1")
        self.assertEqual(by_key["sesg:stale"], "Stale · 1")

        time_nodes = views.todo_nodes(view, standin.NOW, mode="time")
        time_by_key = {n.key: n.head.plain for n in time_nodes}
        self.assertEqual(time_by_key["grp:1:t:overdue"], "Overdue · 1")
        self.assertEqual(time_by_key["grp:1:t:today"], "Today · Sun Oct 18 · 1")


if __name__ == "__main__":
    unittest.main()
