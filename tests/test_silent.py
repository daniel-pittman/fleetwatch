"""A status gone silent past 3x its cadence reaches Needs you, the text board and `notify` (kind quiet)."""
import asyncio
import atexit
import os
import sys
import tempfile
import unittest
from unittest import mock

_CONFIG = tempfile.TemporaryDirectory()
os.environ["FLEETWATCH_CONFIG_DIR"] = _CONFIG.name
os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")
atexit.register(_CONFIG.cleanup)

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import standin  # noqa: E402
from test_app import World, boot  # noqa: E402
from test_fleetwatch import NOW, Env, iso  # noqa: E402
from fleetwatch import app as fapp, data, notify, render_text  # noqa: E402

WORDING = "no status for 50 min (expected every 15 min): possibly waiting on a prompt in its session"


def view_of(e):
    sections, stale, _w = e.run()
    return data.build_view(sections, NOW, stale=stale)


def fleet(**kw):
    e = Env()
    for name, sid, age, cad in (("Fresh One", "f1", 5, 15), ("Silent One", "s1", 50, 15),
                                ("Quiet Only", "q1", 30, 15), ("No Cadence", "n1", 600, None)):
        e.reg(name, sid, status="idle")
        extra = {} if cad is None else {"cadence_min": cad}
        e.status(sid + ".json", session=name, sessionId=sid, updated=iso(-age * 60), **extra)
    return e


class Rows(unittest.TestCase):
    def test_silent_row_needs_you_with_the_wording(self):
        view = view_of(fleet())
        by = {x["name"]: x for x in view["rows"]}
        self.assertEqual([x["name"] for x in view["for_you"]], ["Silent One"])
        self.assertTrue(by["Silent One"]["for_you"])
        self.assertEqual(data.silent_text(by["Silent One"]), WORDING)

    def test_quiet_but_not_silent_stays_on_the_sessions_tab(self):
        view = view_of(fleet())
        by = {x["name"]: x for x in view["rows"]}
        self.assertEqual(by["Quiet Only"]["quiet"], 15)
        self.assertIsNone(by["Quiet Only"]["silent"])
        self.assertFalse(by["Quiet Only"]["for_you"])
        self.assertIn("Quiet Only", [x["name"] for x in view["quiet"]])
        self.assertEqual(by["Silent One"]["quiet"], 15)       # the 1.5x mark is unchanged

    def test_no_cadence_is_never_silent(self):
        by = {x["name"]: x for x in view_of(fleet())["rows"]}
        self.assertIsNone(by["No Cadence"]["silent"])
        self.assertIsNone(by["Fresh One"]["silent"])

    def test_stopped_session_with_cadence_stays_out_of_needs(self):
        e = Env()
        self.addCleanup(e.tmp.cleanup)
        e.reg("Ended Loop", "s1", pid=2 ** 22 + 12345, age=3000)
        e.status("s1.json", session="Ended Loop", sessionId="s1", updated=iso(-3000), cadence_min=15)
        view = view_of(e)
        row, = view["rows"]
        self.assertFalse(row["r"]["live"])
        self.assertEqual(row["quiet"], 15)
        self.assertIsNone(row["silent"])
        self.assertFalse(row["for_you"])
        self.assertEqual(view["for_you"], [])
        with mock.patch.object(notify, "index_items", return_value=[]), \
                mock.patch.object(notify, "watch_items", return_value=[]):
            self.assertEqual(notify.observe(e.paths, NOW, ppids=e.ppids), [])

    def test_the_header_counts_silent_rows(self):
        from fleetwatch import views
        self.assertEqual(views.needs_parts(view_of(fleet())), [("1 silent", views.RED)])

    def test_age_words(self):
        self.assertEqual(data.age_words(130), "2 h 10 min")
        self.assertEqual(data.age_words(120), "2 h")
        self.assertEqual(data.age_words(40), "40 min")
        self.assertEqual(data.age_words(60 * 72), "3 d")

    def test_urgent_and_blocked_filters_include_it(self):
        from fleetwatch import views
        view = view_of(fleet())
        for choice in ("urgent", "blocked"):
            self.assertEqual([x["name"] for x in views.filtered_needs(view, choice)["for_you"]], ["Silent One"])
        self.assertEqual(views.filtered_needs(view, "questions")["for_you"], [])


class TextBoard(unittest.TestCase):
    def test_text_output_prints_the_needs_line(self):
        e = fleet()
        sections, stale, w = e.run()
        out = render_text.render(sections, stale, NOW, False, w, width=140)
        self.assertIn(WORDING, out)
        self.assertEqual(out.count("no status for"), 1)


class Notifying(unittest.TestCase):
    def cfg(self, kinds):
        return notify.NotifySettings(True, tuple(kinds), False, None, 20)

    def poll(self, e, n, now):
        paths = e.paths
        with mock.patch.object(notify, "index_items", return_value=[]), \
                mock.patch.object(notify, "watch_items", return_value=[]):
            return n.tick(notify.observe(paths, now, ppids=e.ppids), now)

    def test_default_kinds_leave_quiet_off(self):
        self.assertNotIn("quiet", notify.parse_settings({}).kinds)
        self.assertEqual(notify.parse_settings({"notify": {"kinds": ["quiet"]}}).kinds, ("quiet",))

    def test_one_notification_per_crossing(self):
        sent = []
        backend = mock.Mock(send=lambda m: sent.append(m) or True)
        e = Env()
        e.reg("Silent One", "s1")
        n = notify.Notifier(self.cfg(["quiet"]), backend, state={})

        def write(updated):
            e.status("s1.json", session="Silent One", sessionId="s1", cadence_min=15,
                     updated=data.datetime.fromtimestamp(updated, data.LOCAL_TZ).isoformat())
        t = NOW + 3600
        write(t - 5 * 60)
        self.poll(e, n, t)
        out = self.poll(e, n, t + 46 * 60)
        self.assertEqual([m.text for m in out], ["Silent One has sent no status for a while"])
        self.assertEqual(self.poll(e, n, t + 47 * 60), [])
        write(t + 48 * 60)
        self.assertEqual(self.poll(e, n, t + 48 * 60), [])
        out = self.poll(e, n, t + 94 * 60)
        self.assertEqual(len(out), 1)

    def test_not_sent_when_kinds_omits_quiet(self):
        backend = mock.Mock()
        e = Env()
        e.reg("Silent One", "s1")
        e.status("s1.json", session="Silent One", sessionId="s1", cadence_min=15, updated=iso(-3000))
        n = notify.Notifier(self.cfg(["stuck"]), backend, state={"version": notify.STATE_VERSION})
        self.assertEqual(self.poll(e, n, NOW), [])
        backend.send.assert_not_called()


class Board(unittest.TestCase):
    def test_needs_tab_shows_the_silent_row(self):
        w = World(bare=True)
        w.status("s1.json", session="Silent One", sessionId="s1", updated=standin.iso(-50 * 60), cadence_min=15)
        w.reg("Silent One", "s1", pid=os.getpid())

        async def go():
            app = fapp.FleetwatchApp(w.snapshot, interval=3600)
            app.prune_clock = lambda: standin.NOW
            async with app.run_test(size=(140, 40)) as pilot:
                await boot(app, pilot)
                lst = app.lists[0]
                await pilot.press("e")
                await pilot.pause()
                text = lst.visible_text()
                self.assertIn("Silent One", text)
                self.assertIn(WORDING, text)
        try:
            asyncio.run(go())
        finally:
            w.close()


if __name__ == "__main__":
    unittest.main()
