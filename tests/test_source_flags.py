"""Source watch flags on the board: labels and flag words only, tolerant of old and odd state files."""
import asyncio
import json
import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import standin  # noqa: E402,F401  (pins the zone and a clean config folder first)
from fleetwatch import app as fapp, data, demo, source_flags, views, watches  # noqa: E402
from waiting import first_scan  # noqa: E402

SID = "bbbb0001-0000-4000-8000-000000000001"
URL = "https://example.edu/senate/bylaws/"


def src(label, flag, **kw):
    d = {"label": label, "state": "unchanged", "changed_at": None, "fetched_at": None, "due": False, "flag": flag}
    d.update(kw)
    return d


class Fixture(unittest.TestCase):
    def setUp(self):
        self.saved = dict(os.environ)
        self.tmp, self.paths = demo.prepare()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved)
        self.tmp.cleanup()

    def write_state(self, doc, sid=SID):
        """Write a watch state file; a `sources` list in `doc` becomes source entries in the `watches` map,
        keyed as the watch run keys them, and anything that is not a dict is kept as an odd entry."""
        os.makedirs(watches.state_dir(), exist_ok=True)
        doc = dict(doc)
        entries = {}
        for i, s in enumerate(doc.pop("sources", [])):
            if isinstance(s, dict):
                entries["source:%s" % s.get("label", i)] = dict(s, kind="source")
            else:
                entries["source:odd-%d" % i] = s
        base = {"version": 1, "sessionId": sid, "session": "Example Session", "owner_state": "stopped",
                "checked": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "watches": entries}
        base.update(doc)
        Path(watches.state_path(sid)).write_text(json.dumps(base))

    def board(self, size, script):
        async def go():
            app = fapp.FleetwatchApp(
                lambda: fapp.gather(self.paths, data.parse_window("24h"), data.DEFAULT_HORIZON_DAYS),
                3600, paths=self.paths)
            async with app.run_test(size=size) as pilot:
                await first_scan(app, pilot)
                return await script(app, pilot)
        return asyncio.run(go())

    def text(self, size=(160, 48)):
        async def script(app, pilot):
            return app.lists[0].visible_text(), app.snapshot.watches
        return self.board(size, script)

    def senate_row(self, text):
        return [line for line in text.splitlines() if "Example Session" in line]


class FlagTests(Fixture):
    def test_long_label_child_and_failure_flags(self):
        label = "a" * 100
        self.write_state({"sources": [src(label, "failed", child={"flag": "blocked"})]})
        parts = source_flags.source_parts(watches.load_state(SID))
        self.assertEqual(parts, [label + " failed", label + " linked file blocked"])

    def test_retargeted_and_collision_flags_render_in_words_without_urls(self):
        self.write_state({"sources": [
            src("bylaws", None, child={"flag": "retargeted", "target_url": URL + "a.pdf",
                                       "pending_target_url": URL + "b.pdf",
                                       "reason": "now links b.pdf, was a.pdf"}),
            src("catalog", None, child={"flag": "collision",
                                        "reason": "3 follow targets resolve to " + URL + "shared.pdf"}),
        ]})
        text, rows = self.text()
        row = " ".join(self.senate_row(text))
        self.assertIn("bylaws linked file retargeted", row)
        self.assertIn("catalog linked file collision", row)
        self.assertNotIn("example.edu", text)
        self.assertNotIn("shared.pdf", text)
        self.assertNotIn("b.pdf", text)
        self.assertEqual([r.parts for r in rows if r.sid == SID],
                         [["bylaws linked file retargeted", "catalog linked file collision"]])

    def test_each_flag_shows_with_its_label(self):
        self.write_state({"sources": [
            src("bylaws", "changed"), src("beta sheet", "due"), src("catalog", "gone"), src("minutes", "new"),
            src("policy", "blocked"), src("sharepoint", "needs-signin"), src("roster", "stale"),
            src("quiet page", None)]})
        text, rows = self.text()
        row = " ".join(self.senate_row(text))
        for want in ("bylaws changed", "beta sheet due", "catalog gone", "minutes new", "policy blocked",
                     "sharepoint needs sign-in", "roster stale"):
            self.assertIn(want, row)
        self.assertNotIn("quiet page", row)
        self.assertIn("Example Session (stopped)", row)

    def test_a_narrow_board_shows_the_row(self):
        self.write_state({"sources": [src("bylaws", "changed")]})
        text, _rows = self.text((80, 24))
        self.assertIn("bylaws changed", text)

    def test_source_flags_count_in_the_watch_badge(self):
        before = len(self.text()[1])
        self.write_state({"sources": [src("bylaws", "changed"), src("beta sheet", "due")]})
        after = len(self.text()[1])
        self.assertEqual(after, before + 1)       # one row per session, however many flagged sources

    def test_no_url_or_fetched_text_reaches_the_row(self):
        self.write_state({"sources": [
            src("bylaws", "changed", url=URL, text="CANARY-FETCHED-TEXT", title="CANARY-TITLE"),
            src(URL, "changed"), src("a/b", "due")]})
        text, rows = self.text()
        self.assertNotIn("example.edu", text)
        self.assertNotIn("https://", " ".join(self.senate_row(text)))
        for canary in ("CANARY-FETCHED-TEXT", "CANARY-TITLE"):
            self.assertNotIn(canary, text)
        self.assertEqual([r.parts for r in rows if r.sid == SID], [["bylaws changed"]])


class TolerantTests(Fixture):
    def test_a_state_file_without_sources_shows_nothing_new(self):
        before = self.text()[0]
        self.write_state({})
        text, rows = self.text()
        self.assertEqual([r for r in rows if r.sid == SID], [])
        self.assertEqual(text, before)

    def test_an_unknown_flag_is_ignored(self):
        self.write_state({"sources": [src("bylaws", "exploded"), src("beta sheet", ["due"]), "junk", None,
                                      src("catalog", "gone")]})
        _text, rows = self.text()
        self.assertEqual([r.parts for r in rows if r.sid == SID], [["catalog gone"]])

    def test_a_malformed_watches_value_does_not_crash(self):
        for bad in ("bylaws", ["source:x"], 7, None, {"source:x": "junk"}):
            self.assertEqual(source_flags.source_parts({"watches": bad}), [])
        for bad in ("bylaws", ["source:x"], 7):
            self.write_state({"watches": bad})
            self.assertEqual([r for r in self.text()[1] if r.sid == SID], [])

    def test_the_row_goes_to_the_owner_like_a_github_watch_row(self):
        self.write_state({"sources": [src("bylaws", "changed")]})
        group = views.watch_group(source_flags.board_rows(), time.time(), ())
        node = group.children[0]
        self.assertEqual(node.watch, (SID, "Example Session"))


if __name__ == "__main__":
    unittest.main()
