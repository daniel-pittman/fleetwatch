"""Journey J1: the dashboard refreshing and jumping while sessions come and go (L0-01, #153).

Every iTerm2 session-list read starts one `osascript`, which costs a WindowServer port on recent
macOS, so the board must read the list only when the set of terminals changes or a slow backstop
passes, while a jump stays one process per press. A cached list can go stale: a session closes and
its terminal is reused by a program outside iTerm2. Enter on the row then fails with its normal
message (never a silent no-op, never "jumped"), and the next refresh shows the current state.

The board runs under Textual's pilot with its real snapshot function (`app.gather`) in a temp HOME.
`osascript` and `ps` are stand-ins (tests/fixtures/messy/board/fake_iterm.py) that log every start;
the sessions are real sleeping processes, so their records are live.
"""
import asyncio
import json
import os
import subprocess
import sys
import time
import unittest
from unittest import mock

from tests.fixtures.messy import harness

sys.path.insert(0, os.path.dirname(__file__))
from waiting import settle  # noqa: E402
from fleetwatch import app as fapp, data, iterm  # noqa: E402

FAKE = harness.MESSY / "board" / "fake_iterm.py"
TTY_A, TTY_B, TTY_C = "/dev/ttys101", "/dev/ttys102", "/dev/ttys103"


class DashboardJourney(unittest.TestCase):
    def setUp(self):
        self.h = harness.Home(self)
        self.world_file = self.h.root / "iterm-world.json"
        self.log = self.h.root / "osascript.log"
        self.log.write_text("")
        env = dict(self.h.env, FAKE_ITERM_WORLD=str(self.world_file), FAKE_ITERM_LOG=str(self.log),
                   FLEETWATCH_OSASCRIPT="%s %s osascript" % (sys.executable, FAKE),
                   FLEETWATCH_TTY_CMD="%s %s ps" % (sys.executable, FAKE))
        self.enterContext(mock.patch.dict(os.environ, env, clear=True))
        self.enterContext(mock.patch.object(iterm, "_list_cache", None))
        self.world = {"ttys": {}, "iterm": {}}
        self.procs = {}

    def save(self):
        self.world_file.write_text(json.dumps(self.world))

    def start(self, name, sid, tty, in_iterm=True):
        proc = subprocess.Popen(["sleep", "600"])
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        self.procs[name] = proc
        self.h.record(name, sid, proc.pid, status="idle", updatedAt=int(time.time() * 1000),
                      statusUpdatedAt=int(time.time() * 1000))
        self.world["ttys"][str(proc.pid)] = tty
        if in_iterm:
            self.world["iterm"][tty] = name
        self.save()

    def stop(self, name, tty):
        proc = self.procs.pop(name)
        proc.kill()
        proc.wait()
        del self.world["ttys"][str(proc.pid)]
        self.world["iterm"].pop(tty, None)
        (self.h.sessions / ("%d.json" % proc.pid)).unlink()
        self.save()

    def starts(self, kind):
        return [line for line in self.log.read_text().splitlines() if line.split(" ")[0] == kind]

    async def refresh(self, app, pilot):
        before = app.refreshes
        app.refresh_now()
        await settle(pilot, lambda: app.refreshes > before, "the refresh to finish")
        await pilot.pause()

    async def select(self, app, pilot, name):
        """Highlight the Sessions tab row of session `name`."""
        await pilot.press("3")
        await pilot.pause()
        lst = app.current
        key = next((k for k in lst._order if lst._by_key[k].session == name
                    and not lst._by_key[k].section), None)
        self.assertIsNotNone(key, "no row for %s" % name)
        lst.move_to(key)
        await pilot.pause()

    async def enter(self, app, pilot, name):
        await self.select(app, pilot, name)
        jumps = len(self.starts("jump"))
        app.status_text = None
        await pilot.press("enter")
        await settle(pilot, lambda: app.status_text, "a message after Enter")
        await settle(pilot, lambda: len(self.starts("jump")) > jumps or "jumped" not in app.status_text,
                     "the jump process")
        return app.status_text

    def test_sessions_come_and_go_and_a_reused_terminal(self):
        self.start("Widget API", harness.AAAA, TTY_A)
        self.start("Widget Docs", harness.BBBB, TTY_B)
        paths = data.default_paths()

        async def go():
            app = fapp.FleetwatchApp(lambda: fapp.gather(paths, 24 * 3600, 21), 3600, paths=paths)
            async with app.run_test(size=(120, 36)) as pilot:
                await settle(pilot, lambda: app.refreshes, "the first refresh")
                self.assertEqual(len(self.starts("list")), 1)
                for _ in range(10):
                    await self.refresh(app, pilot)
                self.assertEqual(len(self.starts("list")), 1, "an unchanged terminal set re-read the list")

                # A session opens on a new terminal: exactly one re-read.
                self.start("Widget Tests", harness.CCCC, TTY_C)
                await self.refresh(app, pilot)
                await self.refresh(app, pilot)
                self.assertEqual(len(self.starts("list")), 2, self.log.read_text())
                self.assertEqual(await self.enter(app, pilot, "Widget Tests"), "jumped to Widget Tests")
                self.assertEqual(self.starts("jump")[-1], "jump %s Widget Tests" % TTY_C)

                # Widget Docs closes; a program outside iTerm2 takes its terminal, so the set of
                # terminals is unchanged and the cached list still names it.
                self.stop("Widget Docs", TTY_B)
                self.start("Widget Lint", "dddddddd-dddd-4ddd-8ddd-dddddddddddd", TTY_B, in_iterm=False)
                await self.refresh(app, pilot)
                message = await self.enter(app, pilot, "Widget Lint")
                self.assertNotIn("jumped", message)
                self.assertTrue(message.strip(), "Enter must never be a silent no-op")

                # The next refresh is current: Widget Lint is known to be outside iTerm2, and Enter
                # says so without starting a jump.
                lists = len(self.starts("list"))
                await self.refresh(app, pilot)
                self.assertEqual(len(self.starts("list")), lists + 1, "the failed jump kept the stale list")
                jumps = len(self.starts("jump"))
                message = await self.enter(app, pilot, "Widget Lint")
                self.assertNotIn("jumped", message)
                self.assertEqual(len(self.starts("jump")), jumps)

                # Every jump that ran was one process per press; the list stayed within its bound.
                self.assertEqual(len(self.starts("other")), 0)
                self.assertLessEqual(len(self.starts("list")), 4)

        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()
