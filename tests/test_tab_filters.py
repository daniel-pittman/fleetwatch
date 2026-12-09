"""Per-tab filters select source rows and compose with the live board's sort and grouping."""
import asyncio
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from rich.text import Text

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import standin  # noqa: E402
from test_app import World, boot  # noqa: E402
from waiting import settle  # noqa: E402
from fleetwatch import app as fapp, data, index_health, views  # noqa: E402


class Predicates(unittest.TestCase):
    def test_todo_options(self):
        now = standin.NOW
        today = datetime.fromtimestamp(now, data.LOCAL_TZ)
        rows = {
            "past": {"due": today - timedelta(days=1), "red": True, "kind": "todo"},
            "today": {"due": today, "red": False, "kind": "todo"},
            "week": {"due": today + timedelta(days=5), "red": False, "kind": "checkin"},
            "later": {"due": today + timedelta(days=10), "red": False, "kind": "todo"},
            "none": {"due": None, "red": False, "kind": "todo"},
        }
        expected = {"overdue": {"past"}, "due today": {"today"},
                    "this week": {"today", "week"}, "later": {"later"},
                    "undated": {"none"}, "check-ins": {"week"}, "held": set(),
                    "all": set(rows)}
        self.check(views.TODO_TAB, rows, expected, now)

    def test_session_options(self):
        def row(*, working=False, quiet=False, live=True, qs=(), tasks=(), persona=None, children=()):
            return {"working": working, "quiet": quiet, "r": {"live": live, "children": children},
                    "qs": qs, "tasks": tasks, "stuck": None, "helper_stuck": [], "persona": persona}
        rows = {"work": row(working=True), "idle": row(), "quiet": row(working=True, quiet=True),
                "question": row(qs=("Which?",)), "due": row(tasks=({"what": "Review"},)),
                "stopped": row(live=False), "persona": row(persona="Scout"),
                "helper": row(working=True, children=({"name": "Assistant"},))}
        rows["blocked"] = row()
        rows["blocked"]["stuck"] = 10
        expected = {"working": {"work", "helper"},
                    "idle": {"idle", "question", "due", "persona"}, "quiet": {"quiet"},
                    "needs you": {"question", "due", "blocked"}, "not running": {"stopped"},
                    "personas": {"persona"}, "helpers": {"helper"}, "all": set(rows)}
        self.check(views.SESSIONS_TAB, rows, expected, standin.NOW)

    def test_resume_options(self):
        now = standin.NOW
        base = {"path": "/tmp/example.jsonl", "cwd": "/tmp", "folder_ok": True, "archived": False,
                "held": None, "named": True, "last": now - 3600}
        rows = {"ready": base, "missing": dict(base, folder_ok=False),
                "archive": dict(base, archived=True, last=now - 10 * 86400),
                "unnamed": dict(base, named=False, last=now - 3 * 86400),
                "recent": dict(base, last=now - 10),
                "old": dict(base, last=now - 10 * 86400)}
        expected = {"can resume here": {"ready", "archive", "unnamed", "old"},
                    "folder missing": {"missing"}, "archived only": {"archive"},
                    "named": {"ready", "missing", "archive", "recent", "old"}, "unnamed": {"unnamed"},
                    "last 24 hours": {"ready", "missing", "recent"},
                    "last 7 days": {"ready", "missing", "unnamed", "recent"},
                    "hidden": set(), "all": set(rows)}
        self.check(views.RESUME_TAB, rows, expected, now)

    def test_index_and_settings_options(self):
        now = standin.NOW
        health = index_health.Health
        rows = {"failed": health("Failed", "team", "plain", "failed"),
                "stale": health("Stale", "team", "plain", "ok", finished=now - 100,
                                stale_after=10),
                "refreshing": health("Refreshing", "team", "plain", "ok", refresh_state="refreshing"),
                "waiting": health("Waiting", "team", "plain", "ok", refresh_state="waiting"),
                "new": health("New", "team", "plain", "never"),
                "healthy": health("Healthy", "team", "plain", "ok"),
                "plain": health("Plain", "team", "plain", "ok", protection="plain"),
                "protected": health("Protected", "secure", "session", "ok", protection="ok")}
        self.check(views.INDEXES_TAB, rows,
                   {"problems": {"failed", "stale"}, "refreshing": {"refreshing", "waiting"},
                    "healthy": {"healthy", "protected", "plain"},
                    "protected groups": {"protected", "plain"},
                    "all": set(rows)}, now)
        settings = {"changed": views.Node("changed", Text("* changed"), changed=True),
                    "default": views.Node("default", Text("  default"))}
        self.check(views.SETTINGS_TAB, settings,
                   {"changed from default": {"changed"}, "all": set(settings)}, now)

    def check(self, tab, rows, expected, now):
        self.assertEqual(set(expected), {label for label, _key, _predicate in views.FILTERS[tab]})
        for label, wanted in expected.items():
            with self.subTest(tab=tab, label=label):
                got = {name for name, row in rows.items() if views.filter_row(tab, label, row, now)}
                self.assertEqual(got, wanted)


class BoardFilters(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        patch = mock.patch.dict(os.environ, {"HOME": self.home.name,
                                           "FLEETWATCH_CONFIG_DIR": self.home.name})
        patch.start()
        self.addCleanup(patch.stop)
        self.world = World(bare=True)
        self.addCleanup(self.world.close)
        for name, sid, state, fields in (
            ("Atlas", "aa1", "idle", {"upcoming": [{"what": "Past review", "due": "2026-10-10", "yours": True}]}),
            ("Beacon", "bb1", "idle", {"upcoming": [{"what": "Today's review", "due": "2026-10-18", "yours": True}]}),
            ("Cedar", "cc1", "busy", {"upcoming": [{"what": "Weekly check", "kind": "checkin", "due": "2026-10-21", "yours": True}]}),
            ("Delta", "dd1", "idle", {"upcoming": [{"what": "Later review", "due": "2026-11-02", "yours": True}]}),
            ("Ember", "ee1", "idle", {"upcoming": [{"what": "Undated review", "yours": True}]}),
            ("Fable", "ff1", "idle", {"questions": ["Approve the plan?"]}),
            ("Grove", "gg1", "idle", {"upcoming": [{"what": "Hold me", "yours": True}]}),
            ("Haze", "hh1", "idle", {"cadence_min": 1, "persona": "Guide", "_updated": -600}),
            ("Ivory", "ii1", "idle", {"_pid": standin.DEAD_PID}),
        ):
            self.world.reg(name, sid, state, pid=fields.pop("_pid", standin.PARENT_PID))
            self.world.status(sid + ".json", session=name, sessionId=sid,
                              updated=standin.iso(fields.pop("_updated", -60)), **fields)
        self.world.reg("wt-helper-1", "helper1", "busy", pid=standin.CHILD_PID)
        with open(os.path.join(self.home.name, "settings.toml"), "w") as fh:
            fh.write('[jump]\nreview_message = "Please review the plan."\n')
        self.state = os.path.join(self.home.name, "state.json")

    def app(self):
        def loader():
            snap = self.world.snapshot()
            snap.indexes = index_health.Result([
                index_health.Health("Archive", "team", "plain", "failed", reason="build"),
                index_health.Health("Library", "team", "session", "ok", protection="ok"),
                index_health.Health("Stable", "public", "plain", "ok"),
                index_health.Health("Refresh", "public", "plain", "ok", refresh_state="refreshing")])
            snap.derive(None)
            return snap
        return fapp.FleetwatchApp(loader, interval=3600, state_path=self.state)

    @staticmethod
    def shown_count(tab, nodes):
        if tab == views.SESSIONS_TAB:
            return sum(len(group.children) for group in nodes)
        field = {views.TODO_TAB: "todo", views.RESUME_TAB: "resume",
                 views.INDEXES_TAB: "index", views.SETTINGS_TAB: "setting"}[tab]

        def visit(node):
            return int(bool(getattr(node, field))) + sum(visit(child) for child in node.children)
        return sum(visit(node) for node in nodes)

    def test_needs_table_predicates_match_child_filter(self):
        snap = self.world.snapshot()
        for label, _key, _predicate in views.FILTERS[0]:
            selected = views.filtered_needs(snap.view, label)["for_you"]
            expected = {row["name"] for row in selected}
            actual = {row["name"] for row in snap.view["for_you"]
                      if views.filter_row(0, label, row, snap.now)}
            self.assertEqual(actual, expected, label)

    def test_held_rows_follow_filter_sort_and_header_total(self):
        async def go():
            app = self.app()
            before = self.world.snapshot()
            keys = [row["keys"][0] for row in data.timeline_rows(before.view["timeline"])
                    if row["what"] in ("Hold me", "Later review")]
            for key in keys:
                app.holds.done([key])
            async with app.run_test(size=(80, 24)) as pilot:
                await boot(app, pilot)
                await pilot.press("2", "u")
                self.assertIn("Snoozed and done", app.current.visible_text())
                self.assertIn("showing: all (", app.sortline_plain[views.TODO_TAB])
                await pilot.press("f", "o")
                self.assertNotIn("Snoozed and done", app.current.visible_text())
                await pilot.press("f", "h", "s", "s")
                group = next(n for n in app.current.nodes if n.key == "todo-held")
                self.assertEqual([n.session for n in group.children], ["Delta", "Grove"])
                self.assertIn("showing: held (2 of 6)", app.sortline_plain[views.TODO_TAB])
        asyncio.run(go())

    def test_index_load_error_wins_over_empty_filter(self):
        async def go():
            app = self.app()
            async with app.run_test(size=(80, 24)) as pilot:
                await boot(app, pilot)
                app.snapshot.indexes = index_health.Result(note="The index registry could not be read.")
                app.rebuild()
                await pilot.press("5", "f", "p")
                self.assertEqual(app.current.empty, "The index registry could not be read.")
        asyncio.run(go())

    def test_picker_counts_sort_group_cursor_and_restart(self):
        async def go(size):
            app = self.app()
            before = self.world.snapshot()
            held_key = next(key for row in data.timeline_rows(before.view["timeline"])
                            if row["what"] == "Hold me" for key in row["keys"])
            app.holds.done([held_key])
            async with app.run_test(size=size) as pilot:
                await boot(app, pilot)
                now = time.time()
                base = {"cwd": self.home.name, "folder_ok": True, "path": "/tmp/example.jsonl",
                        "archived": False, "persona": None, "left": None, "parked": False,
                        "note": "", "parked_at": None, "held": None, "job": None,
                        "last": now - 1800, "named": True}
                entries = [dict(base, sid="resume-a", name="Harbor"),
                           dict(base, sid="resume-b", name="Iris", folder_ok=False),
                           dict(base, sid="resume-c", name="Juniper", archived=True, last=now - 10 * 86400),
                           dict(base, sid="resume-d", name="Unnamed", named=False, last=now - 3 * 86400)]
                app.resume_data = SimpleNamespace(entries=lambda include_unnamed=False: entries)
                app.rebuild_resume()
                app.update_sortlines()
                for tab, key in enumerate(("o", "w", "n", "n", "p", "c")):
                    target = next(label for label, letter, _predicate in views.FILTERS[tab] if letter == key)
                    target_key = None
                    await pilot.press(str(tab + 1))
                    if tab != views.SETTINGS_TAB:
                        await pilot.press("s")
                    if tab == views.TODO_TAB:
                        while app.todo_group != "folder":
                            await pilot.press("G")
                    elif not app.grouped:
                        await pilot.press("G")
                    await pilot.press("f")
                    self.assertIsInstance(app.screen, fapp.NeedsFilterScreen)
                    options = {o.id: str(o.prompt) for o in app.screen.query_one("#choices").options}
                    for label, letter, _predicate in views.FILTERS[tab]:
                        self.assertIn("(%d)" % app.filter_count(tab, label), options[letter])
                        if tab and label != "hidden":
                            self.assertGreater(app.filter_count(tab, label), 0, (tab, label))
                    if tab:
                        await pilot.press("escape")
                        for label, letter, _predicate in views.FILTERS[tab]:
                            await pilot.press("f", letter)
                            await pilot.pause()
                            self.assertEqual(self.shown_count(tab, app.lists[tab].nodes),
                                             app.filter_count(tab, label), (tab, label))
                            for node in app.lists[tab].nodes:
                                if node.section:
                                    self.assertTrue(node.children, (tab, label, node.key))
                            if label == target:
                                target_key = next((row_key for row_key in app.lists[tab]._order
                                                   if not app.lists[tab]._by_key[row_key].section), None)
                        await pilot.press("f")
                        if target_key in app.lists[tab]._by_key:
                            app.lists[tab].move_to(target_key)
                    await pilot.press(key)
                    await pilot.pause()
                    self.assertEqual(app.filters[tab], target)
                    if target_key:
                        self.assertEqual(app.lists[tab].cursor, target_key)
                    shown = app.filter_count(tab, app.filters[tab])
                    summary = (app.query_one("#top", fapp.Static).render().plain
                               if tab == views.SETTINGS_TAB else app.sortline_plain[tab])
                    self.assertIn("showing: %s (%d of" % (app.filters[tab], shown), summary)
                    self.assertLessEqual(len(summary.split("  ·")[0]), size[0] - 2)
                    current = app.current.current()
                    old_key = current.key if current else None
                    await pilot.press("s", "s", "G")
                    await pilot.pause()
                    self.assertEqual(app.filters[tab], next(label for label, letter, _predicate in views.FILTERS[tab]
                                                             if letter == key))
                    if old_key and old_key in app.current._by_key:
                        self.assertEqual(app.current.cursor, old_key)
                self.assertEqual(app.tab_counts()[0], app.needs_filter_summary_total())
            newer = self.app()
            self.assertEqual(newer.filters, ["all"] * len(views.TAB_TITLES))
            self.assertEqual(newer.sorts[views.TODO_TAB], app.sorts[views.TODO_TAB])

        asyncio.run(go((80, 24)))
        asyncio.run(go((160, 48)))

    def test_filter_sort_orders_keep_cursor_and_finder_rows(self):
        async def go(tab, letter, target, filter_first):
            app = self.app()
            async with app.run_test(size=(80, 24)) as pilot:
                await boot(app, pilot)
                now = time.time()
                base = {"cwd": self.home.name, "folder_ok": True, "path": "/tmp/example.jsonl",
                        "archived": False, "persona": None, "left": None, "parked": False,
                        "note": "", "parked_at": None, "held": None, "job": None,
                        "last": now - 1800, "named": True}
                entries = [dict(base, sid="resume-a", name="Harbor"),
                           dict(base, sid="resume-b", name="Iris", named=False)]
                app.resume_data = SimpleNamespace(entries=lambda include_unnamed=False: entries)
                app.rebuild_resume()
                await pilot.press(str(tab + 1))
                if not app.grouped:
                    await pilot.press("G")
                if tab == views.SESSIONS_TAB:
                    idle = {r["name"] for r in app.snapshot.view["rows"]
                            if views.filter_row(tab, "idle", r, app.snapshot.now)}
                    target = next(n.key for group in app.current.nodes for n in group.children
                                  if n.session in idle)
                app.current.move_to(target)
                self.assertEqual(app.current.cursor, target)
                if filter_first:
                    await pilot.press("f", letter, "s")
                else:
                    await pilot.press("s", "f", letter)
                self.assertEqual(app.current.cursor, target)
                self.assertIn(target, app.current._by_key)
                if tab == views.RESUME_TAB:
                    found = app.resume_find_entries()
                elif tab == views.INDEXES_TAB:
                    found = app.index_find_entries()
                else:
                    found = app.row_find_entries()
                self.assertIn(target, {e.get("key", "res:" + e.get("sid", "")) for e in found})
                if tab == views.RESUME_TAB:
                    self.assertNotIn("resume-b", {e["sid"] for e in found})
                if tab == views.INDEXES_TAB:
                    self.assertNotIn("idx:Stable", {e["key"] for e in found})
                if tab == views.SESSIONS_TAB:
                    self.assertNotIn("Cedar", {e["name"] for e in found})

        for tab, letter, target in ((views.SESSIONS_TAB, "i", None),
                                    (views.RESUME_TAB, "n", "res:resume-a"),
                                    (views.INDEXES_TAB, "p", "idx:Archive")):
            for filter_first in (True, False):
                with self.subTest(tab=tab, filter_first=filter_first):
                    asyncio.run(go(tab, letter, target, filter_first))


if __name__ == "__main__":
    unittest.main()
