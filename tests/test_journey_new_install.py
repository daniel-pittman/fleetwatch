"""A new install: the board on an empty HOME at 80x24 (L2-12).

On a machine with no sessions, no parked sessions and no indexes yet, every tab shows its
empty-state line. That line is what tells a new user the tab works and what it would hold, so it
must be readable in full at 80 columns, not cut to a fragment.
"""
import asyncio
import os
import sys
import unittest
from unittest import mock

from tests.fixtures.messy import harness

sys.path.insert(0, os.path.dirname(__file__))
from waiting import settle  # noqa: E402
from fleetwatch import app as fapp, data, iterm, settings  # noqa: E402
from fleetwatch.memory import refresh  # noqa: E402

TABS = {"1": "Needs you", "2": "To-dos", "3": "Sessions", "4": "Resume", "5": "Indexes"}


class NewInstallBoard(unittest.TestCase):
    def test_every_empty_tab_says_its_whole_line_at_80_columns(self):
        h = harness.Home(self)
        env = dict(h.env, FLEETWATCH_OSASCRIPT="false", FLEETWATCH_TTY_CMD="true")
        self.enterContext(mock.patch.dict(os.environ, env, clear=True))
        self.enterContext(mock.patch.object(iterm, "_list_cache", None))
        # The indexer fixes its folders at import, so an earlier test module can leave another registry in place.
        self.addCleanup(refresh.configure, refresh.SETTINGS)
        refresh.configure(settings.indexer(cfg_dir=h.config))
        paths = data.default_paths()

        async def go():
            app = fapp.FleetwatchApp(lambda: fapp.gather(paths, 24 * 3600, 21), 3600, paths=paths)
            async with app.run_test(size=(80, 24)) as pilot:
                await settle(pilot, lambda: app.refreshes, "the first refresh")
                await pilot.pause()
                for key, tab in TABS.items():
                    with self.subTest(tab=tab):
                        await pilot.press(key)
                        await settle(pilot, lambda: app.current.loaded or key in "12", "the tab to load")
                        await pilot.pause()
                        lst = app.current
                        shown = " ".join(" ".join(lst.render_line(y).text.split())
                                         for y in range(lst.size.height))
                        self.assertIn(" ".join(lst.empty.split()), shown,
                                      "the %s tab's empty line is cut at 80 columns" % tab)

        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()
