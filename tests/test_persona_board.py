"""Persona checks on the live board, using a private tree and Textual's pilot."""
import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

import rowkeys
import standin
from test_app import World, boot, refresh
from waiting import settle

from fleetwatch import app as fapp, data, index_health, iterm, persona, views


class PersonaBoardTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.world = World(bare=True)
        self.addCleanup(self.world.close)
        paths = self.world.paths
        self.config = root / "config" / "persona"
        self.state = root / "state" / "fleetwatch" / "persona"
        self.config.parent.mkdir(mode=0o700)
        self.config.mkdir(mode=0o700)
        self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(root), "FLEETWATCH_CONFIG_DIR": str(self.config.parent),
            "XDG_STATE_HOME": str(root / "state"), "XDG_DATA_HOME": str(root / "data"),
            "FLEETWATCH_SESSIONS_DIR": paths["sessions"], "FLEETWATCH_STATUS_DIR": paths["status"],
        }))
        os.environ.pop("FLEETWATCH_DEMO", None)
        self.script = root / "reader.sh"
        check_path = persona._path_trust_problem

        def trust(path, is_module=False):
            if is_module and path == str(self.script):
                return None
            return check_path(path, is_module)

        self.enterContext(mock.patch.object(persona, "_path_trust_problem", side_effect=trust))
        self.marker = root / "marker"
        for name, ids in {"support": ("prs", "issues"), "reviews": ("prs", "issues", "notes"),
                          "release": ("notes",)}.items():
            path = self.config / (name + ".toml")
            path.write_text("".join(
                f'[[module]]\nid = "{module}"\npath = {json.dumps(str(self.script))}\n'
                f'args = [{json.dumps(str(self.marker))}]\n' for module in ids))
            path.chmod(0o600)
        self.session("Billing Bot", "billing", "SUPPORT")
        self.session("Review Bot", "review", "reviews")
        self.session("Release Bot", "release", "release", cadence_min=10)
        self.record("support", 4 * 60)
        self.enterContext(mock.patch.object(data, "collect_full", self.collect))
        self.enterContext(mock.patch.object(index_health, "scheduled_now", return_value=False))
        self.enterContext(mock.patch.object(iterm, "jump_context", return_value={
            "iterm": self.world.iterm, "ttys": {os.getpid(): "/dev/ttys099"}, "err": None,
        }))

    def session(self, name, sid, persona_name, running=True, **status):
        self.world.reg(name, sid, pid=os.getpid() if running else standin.DEAD_PID)
        self.world.status(sid + ".json", session=name, sessionId=sid, persona=persona_name,
                          updated=standin.iso(-60), **status)

    def record(self, name, seconds_ago, *failed):
        folder = self.state / name
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.fromtimestamp(standin.NOW - seconds_ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        file = folder / "last-check.json"
        file.write_text(json.dumps({"v": 1, "at": stamp, "result": "failed" if failed else "quiet",
                                    "failed": [{"module": module, "reason": reason} for module, reason in failed]}))
        file.chmod(0o600)

    def collect(self, window_s, show_all, paths):
        warnings = []
        records = data.build_records(paths, standin.NOW, warnings, ppids={})
        sections, stale = data.classify(records, standin.NOW, window_s, show_all)
        return sections, stale, standin.NOW, warnings, records

    def app(self):
        paths = self.world.paths
        return fapp.FleetwatchApp(lambda: fapp.gather(paths, 86400, 21), interval=3600, paths=paths)

    def test_healthy_persona_is_on_the_second_session_line(self):
        (self.config / "reviews.toml").write_text("unknown = true\n")

        async def go():
            app = self.app()
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                await pilot.press("3")
                rows = app.current
                head = rows._by_key[rowkeys.ses("billing")].head.plain
                self.assertEqual(head.splitlines()[1:], ["persona support · 2 modules · checked 4m ago"])
                self.assertIn("persona release · 1 module · never checked", rows.visible_text())
                refused = rows._by_key[rowkeys.ses("review")].head
                self.assertIn("persona reviews · config refused: unknown top-level key: unknown", refused.plain)
                self.assertTrue(any("config refused" in refused.plain[s.start:s.end] and "red" in s.style
                                    for s in refused.spans))
                self.assertIn("Personas · 1", app.lists[0].visible_text())
                support = app.snapshot.persona_health["support"]
                health = {"support": support, "Support": dict(support, modules=3)}
                record = {"status": {"persona": "Support"}, "live": True}
                self.assertEqual(views.session_persona(record, health, standin.NOW)["modules"], 3)
                record["status"]["persona"] = "SUPPORT"
                self.assertIsNone(views.session_persona(record, health, standin.NOW))
        asyncio.run(go())

    def test_failure_is_counted_and_shows_the_module_and_reason(self):
        self.record("reviews", 12 * 60, ("prs", "exit 1: request \u202efailed"), ("issues", "timed out"),
                    ("notes", "bad response"))

        async def go():
            app = self.app()
            async with app.run_test(size=(140, 30)) as pilot:
                await boot(app, pilot)
                needs = app.lists[0].visible_text()
                self.assertIn("Personas · 1", needs)
                self.assertIn("Review Bot (reviews) · check failed 12m ago: prs (exit 1: request failed) and 2 more",
                              needs)
                for header, phrase in ((app.snapshot.header, "1 persona check"),
                                       (app.snapshot.header_mid, "1 persona check"),
                                       (app.snapshot.header_short, "1 persona")):
                    self.assertIn(phrase, header.plain)
                    self.assertTrue(any(header.plain[s.start:s.end] == phrase and "red" in s.style
                                        for s in header.spans))
                self.assertEqual(app.tab_counts()[0], 1)
                head = app.lists[2]._by_key[rowkeys.ses("review")].head
                self.assertIn("persona reviews · 3 modules · check failed 12m ago", head.plain)
                self.assertTrue(any("check failed" in head.plain[s.start:s.end] and "red" in s.style
                                    for s in head.spans))
        asyncio.run(go())

    def test_silence_only_flags_live_sessions_with_a_previous_check(self):
        self.session("Billing Bot", "billing", "support", cadence_min=10)
        self.session("Review Bot", "review", "reviews", running=False, cadence_min=10)
        self.record("support", 30 * 60)
        self.record("reviews", 60 * 60, ("prs", "exit 1: request failed"))

        async def go():
            app = self.app()
            async with app.run_test(size=(140, 30)) as pilot:
                await boot(app, pilot)
                self.assertNotIn("Personas ·", app.lists[0].visible_text())
                self.record("support", 60 * 60)
                await refresh(app, pilot)
                needs = app.lists[0].visible_text()
                self.assertIn("Personas · 1", needs)
                self.assertIn("Billing Bot (support) · no check for 1h, expected every 10 min", needs)
                self.assertNotIn("Review Bot", needs)
                self.assertNotIn("Release Bot", needs)
                self.assertEqual(app.tab_counts()[0], 1)
        asyncio.run(go())

    def test_unreadable_record_is_flagged_even_with_a_recent_baseline(self):
        folder = self.state / "support"
        (folder / "last-check.json").write_text("{")
        stamp = datetime.fromtimestamp(standin.NOW - 60, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        (folder / "prs.baseline.json").write_text(json.dumps({"v": 1, "checked_at": stamp, "items": {}}))

        async def go():
            app = self.app()
            async with app.run_test(size=(140, 30)) as pilot:
                await boot(app, pilot)
                self.assertEqual(app.snapshot.persona_health["support"]["source"], "baseline")
                head = app.lists[2]._by_key[rowkeys.ses("billing")].head
                self.assertIn("check record unreadable", head.plain)
                self.assertTrue(any(head.plain[s.start:s.end] == "check record unreadable" and "red" in s.style
                                    for s in head.spans))
                self.assertIn("Billing Bot (support) · check record unreadable", app.lists[0].visible_text())
                self.assertEqual(app.tab_counts()[0], 1)
                header = app.snapshot.header
                self.assertTrue(any(header.plain[s.start:s.end] == "1 persona check" and "red" in s.style
                                    for s in header.spans))
        asyncio.run(go())

    def test_bad_persona_configs_show_causes_and_are_flagged_for_live_sessions(self):
        # The path before the cause is longer than both board reason limits.
        config = self.config.parent.parent / ("nested-" * 20) / "config" / "persona"
        config.mkdir(parents=True, mode=0o700)
        config.parent.chmod(0o700)
        config.parent.parent.chmod(0o700)
        self.enterContext(mock.patch.dict(os.environ, {"FLEETWATCH_CONFIG_DIR": str(config.parent)}))
        (config / "support.toml").write_bytes((self.config / "support.toml").read_bytes())
        (config / "support.toml").chmod(0o622)
        (config / "reviews.toml").write_text("[[module")
        (config / "reviews.toml").chmod(0o600)
        self.session("Stopped Bot", "stopped", "reviews", running=False)

        async def go():
            app = self.app()
            async with app.run_test(size=(140, 30)) as pilot:
                await boot(app, pilot)
                head = app.lists[2]._by_key[rowkeys.ses("billing")].head.plain
                self.assertIn("config refused: group or world writable (…/persona/support.toml)", head)
                needs = app.lists[0]
                billing = needs._by_key[views.node_key("needs-persona", ("s", "billing"))]
                self.assertEqual(billing.sid, "billing")
                self.assertIn("Billing Bot (support) · config refused: group or world writable", billing.head.plain)
                review = needs._by_key[views.node_key("needs-persona", ("s", "review"))]
                self.assertIn("Review Bot (reviews) · config refused: Expected ']]'", review.head.plain)
                self.assertNotIn("Stopped Bot", needs.visible_text())
                self.assertEqual(app.tab_counts()[0], 2)
        asyncio.run(go())

    def test_enter_and_tell_use_the_persona_rows_own_session(self):
        self.record("support", 12 * 60, ("prs", "exit 1: request failed"))
        self.session("Billing Bot", "review", "reviews")  # Same display name, distinct ID.
        jump = self.enterContext(mock.patch.object(iterm, "osascript", return_value=(True, "ok")))

        async def go():
            app = self.app()
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                rows = app.lists[0]
                key = views.node_key("needs-persona", ("s", "billing"))
                self.assertIn(key, rows._order)
                rows.move_to(key)
                with mock.patch.object(app.snapshot, "target", wraps=app.snapshot.target) as target:
                    await pilot.press("enter")
                    await settle(pilot, lambda: app.status_text == "jumped to Billing Bot", "the jump status")
                    target.assert_called_once_with("Billing Bot", None, "billing", None)
                self.assertEqual(jump.call_args.args[1], ["/dev/ttys099"])
                with mock.patch.object(app, "_tell", wraps=app._tell) as tell:
                    await pilot.press("t")
                    self.assertIsInstance(app.screen, fapp.SendScreen)
                    self.assertEqual(tell.call_args.args[0]["sid"], "billing")
                    await pilot.press("escape")
        asyncio.run(go())

    def test_refreshes_read_health_without_running_the_modules(self):
        async def go():
            app = self.app()
            async with app.run_test(size=(100, 30)) as pilot:
                await boot(app, pilot)
                await pilot.press("3")
                self.assertIn("checked 4m ago", app.current.visible_text())
                for age in (5, 6, 7):
                    self.record("support", age * 60)
                    await refresh(app, pilot)
                    self.assertIn(f"checked {age}m ago", app.current.visible_text())
                self.assertFalse(self.marker.exists())
        asyncio.run(go())

    def test_persona_line_wraps_on_narrow_boards_with_and_without_color(self):
        self.session("Billing Bot", "billing", "support", cadence_min=20)
        self.record("support", 3 * 3600)
        expected = "persona support · 2 modules · checked 3h ago, expected every 20 min"

        async def go():
            for width, no_color in ((140, False), (100, False), (78, False), (60, False), (47, False), (47, True)):
                with self.subTest(width=width, no_color=no_color), mock.patch.dict(os.environ):
                    os.environ.pop("NO_COLOR", None)
                    if no_color:
                        os.environ["NO_COLOR"] = "1"
                    app = self.app()
                    async with app.run_test(size=(width, 30)) as pilot:
                        await boot(app, pilot)
                        await pilot.press("3")
                        self.assertEqual(app.no_color, no_color)
                        key = rowkeys.ses("billing")
                        lines = [line for k, line in app.current._lines if k == key]
                        self.assertTrue(all(line.cell_len <= width for line in lines))
                        start = next((i for i, line in enumerate(lines) if line.plain.lstrip().startswith("persona ")),
                                     len(lines))
                        detail = lines[start:]
                        self.assertTrue(all(line.plain.startswith("      ") for line in detail))
                        self.assertEqual(" ".join(line.plain.strip() for line in detail), expected)
                        if width == 47:
                            self.assertGreater(len(detail), 1)
                        if width >= 78:
                            self.assertEqual(len(detail), 1)
        asyncio.run(go())
