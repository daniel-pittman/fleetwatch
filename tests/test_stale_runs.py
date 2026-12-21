"""An index is not stale just because one long scheduled `refresh --all` run finished it early; a
schedule that stopped still shows as stale."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from fleetwatch import index_health  # noqa: E402
from test_indexes_tab import CanaryTree, iso  # noqa: E402

H = 3600

ROOT_VARS = ("FLEETWATCH_CONFIG_DIR", "XDG_STATE_HOME", "XDG_DATA_HOME")


def isolate(test):
    """Give one test its own config, state and data folders and its own indexer settings, with
    no routing sources and no catch-all, so a settings.toml, launch ledger or placements file on
    the machine running the suite can neither change the result nor be written. Restores the
    environment and the indexer settings on cleanup."""
    from fleetwatch import indexes, settings
    from fleetwatch.memory import refresh
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    base = Path(tmp.name).resolve()
    saved = dict(os.environ)
    test.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
    for var, sub in zip(ROOT_VARS, ("config", "state", "data")):
        (base / sub).mkdir()
        os.environ[var] = str(base / sub)
    for var in ("FLEETWATCH_DEMO", "FLEETWATCH_LAUNCH_LEDGER", "FLEETWATCH_PROJECTS_DIR"):
        os.environ.pop(var, None)
    test.addCleanup(refresh.configure, refresh.SETTINGS)
    refresh.configure(settings.indexer(raw={
        "paths": {"data_dir": str(base / "data"), "projects_dir": str(base / "projects")},
        "routing": {"sources": {"codex": [], "antigravity": []}}}, cfg_dir=base / "config"))
    test.enterContext(mock.patch.object(indexes, "calling_session", return_value=None))
    return base


class RunMarkerCase(unittest.TestCase):
    def setUp(self):
        isolate(self)
        self.tree = CanaryTree()
        self.addCleanup(self.tree.close)

    def own(self, name, ago):
        path = self.tree.root / name / "state" / "last_run.json"
        info = json.loads(path.read_text())
        info["finished"] = iso(ago)
        path.write_text(json.dumps(info))

    def marker(self, started_ago, ended_ago, finished):
        now = time.time()
        logs = self.tree.root / "logs"
        logs.mkdir(exist_ok=True)
        (logs / "refresh_run.json").write_text(json.dumps(dict(
            started=now - started_ago, ended=None if ended_ago is None else now - ended_ago,
            finished=list(finished))))

    def stale(self, name):
        rows = {h.name: h for h in self.tree.load(scheduled=True).rows}
        return "stale" in rows[name].problems(time.time())


class LongRun(RunMarkerCase):
    def test_an_index_finished_early_is_not_stale_while_the_run_is_going(self):
        self.own("alpha", 2.5 * H)
        self.marker(3 * H, None, ["alpha"])
        self.assertFalse(self.stale("alpha"))

    def test_nor_right_after_the_run_ends(self):
        self.own("alpha", 2 * H)
        self.marker(3 * H + 300, 300, ["alpha"])
        self.assertFalse(self.stale("alpha"))

    def test_an_index_the_run_skipped_is_stale_past_the_threshold(self):
        self.own("alpha", 2 * H)
        self.own("gamma", 3 * H)
        self.marker(3 * H + 300, 300, ["alpha"])
        self.assertTrue(self.stale("gamma"))

    def test_a_stopped_schedule_still_flags_the_index(self):
        self.own("alpha", 4 * H)
        self.marker(5 * H, 4 * H, ["alpha"])
        self.assertTrue(self.stale("alpha"))

    def test_a_dead_run_does_not_hide_a_stale_index_forever(self):
        self.own("gamma", 5 * H)
        self.marker(6 * H, None, [])
        path = self.tree.root / "logs" / "refresh_run.json"
        old = time.time() - 2 * H
        os.utime(path, (old, old))
        self.assertTrue(self.stale("gamma"))

    def test_a_long_run_widens_the_threshold_by_its_duration(self):
        M = 60
        self.own("gamma", 3 * H)
        self.marker(87 * M, 70 * M, ["gamma"])    # a 17-minute run that finished gamma and ended 70 minutes ago
        self.assertFalse(self.stale("gamma"))     # 70 < 60 + 17
        self.marker(104 * M, 87 * M, ["gamma"])
        self.assertTrue(self.stale("gamma"))      # 87 > 77

    def test_no_marker_keeps_the_plain_threshold(self):
        self.own("gamma", 65 * 60)
        self.assertTrue(self.stale("gamma"))

    def test_a_run_with_no_end_adds_nothing(self):
        self.marker(20 * 60, None, [])
        path = self.tree.root / "logs" / "refresh_run.json"
        old = time.time() - 2 * H
        os.utime(path, (old, old))
        self.own("gamma", 65 * 60)
        self.assertTrue(self.stale("gamma"))

    def test_an_absurd_run_duration_is_clamped(self):
        self.own("gamma", 9 * H)
        self.marker(5 * H + 110 * 60, 110 * 60, ["gamma"])     # claims a 5-hour run, ended 110 minutes ago
        self.assertFalse(self.stale("gamma"))                  # 110 < 60 + 60
        self.marker(5 * H + 125 * 60, 125 * 60, ["gamma"])
        self.assertTrue(self.stale("gamma"))                   # 125 > 120

    def test_the_printed_threshold_is_the_widened_one(self):
        self.marker(22 * 60, 5 * 60, ["gamma"])
        rows = {h.name: h for h in self.tree.load(scheduled=True).rows}
        self.assertEqual(rows["gamma"].stale_after, 3600 + 17 * 60)

    def raw_marker(self, **fields):
        logs = self.tree.root / "logs"
        logs.mkdir(exist_ok=True)
        (logs / "refresh_run.json").write_text(json.dumps(fields))

    def test_a_non_finite_marker_is_unreadable_and_keeps_the_base_threshold(self):
        now = time.time()
        done, began = now - 65 * 60, now - 87 * 60
        for fields in (dict(started="nan", ended=done, finished=["gamma"]),
                       dict(started=began, ended="nan", finished=["gamma"]),
                       dict(started="inf", ended=done, finished=["gamma"]),
                       dict(started=began, ended="-inf", finished=["gamma"])):
            self.raw_marker(**fields)
            self.own("gamma", 65 * 60)
            rows = {h.name: h for h in self.tree.load(scheduled=True).rows}
            self.assertEqual(rows["gamma"].stale_after, 3600, fields)
            self.assertTrue(self.stale("gamma"), fields)

    def test_the_threshold_text_survives_a_nan_marker(self):
        from fleetwatch import views
        self.raw_marker(started="nan", ended=time.time() - 300, finished=["gamma"])
        rows = {h.name: h for h in self.tree.load(scheduled=True).rows}
        text = views._age_text(rows["gamma"].stale_after)
        self.assertEqual(text, "60m")

    def test_an_index_the_run_skipped_gets_the_base_threshold(self):
        self.marker(22 * 60, 5 * 60, ["alpha"])      # a 17-minute run that finished only alpha
        rows = {h.name: h for h in self.tree.load(scheduled=True).rows}
        self.assertEqual(rows["alpha"].stale_after, 3600 + 17 * 60)
        self.assertEqual(rows["gamma"].stale_after, 3600)
        self.own("gamma", 65 * 60)
        self.assertTrue(self.stale("gamma"))

    def test_a_run_that_failed_in_routing_adds_nothing(self):
        now = time.time()
        self.own("alpha", 3 * H)
        self.raw_marker(started=now - 87 * 60, ended=now - 65 * 60, finished=["alpha"], error="routing failed")
        rows = {h.name: h for h in self.tree.load(scheduled=True).rows}
        self.assertEqual(rows["alpha"].stale_after, 3600)
        self.assertTrue(self.stale("alpha"))      # 65 > 60, though 65 < 60 + 22 for a completed run

    def test_a_failed_index_is_still_failed(self):
        self.marker(3 * H, None, ["alpha"])
        rows = {h.name: h for h in self.tree.load(scheduled=True).rows}
        self.assertTrue(any(p.startswith("last refresh failed") for p in rows["beta"].problems(time.time())))


class Marker(unittest.TestCase):
    def setUp(self):
        isolate(self)

    def run_all(self, root, fail=()):
        from fleetwatch.memory import refresh
        reg = {"defaults": {}, "indexes": {"one": {}, "two": {}, "bad": {}}}
        seen = []

        def run_one(_reg, name, _opts):
            if name == "bad":
                return False
            state = root / name / "state"
            state.mkdir(parents=True, exist_ok=True)
            (state / "last_run.json").write_text(json.dumps(dict(ok=True, finished=refresh.now_iso())))
            path = root / "logs" / "refresh_run.json"
            seen.append(json.loads(path.read_text()))
            return True
        with mock.patch.object(refresh, "ROOT", root), mock.patch.object(refresh, "FAILURES_LOG", root / "logs" / "f.log"), \
                mock.patch.object(refresh, "load_registry", return_value=reg), \
                mock.patch.object(refresh, "run_one", run_one), \
                mock.patch.object(refresh, "record_streak"), mock.patch.object(refresh, "last_error", return_value="x"), \
                self.assertRaises(SystemExit):
            refresh._main([])
        return seen

    def test_the_marker_holds_only_times_and_names_and_is_replaced_atomically(self):
        from fleetwatch.memory import refresh
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.object(os, "replace", wraps=os.replace) as replace:
                seen = self.run_all(root)
            final = json.loads((root / "logs" / "refresh_run.json").read_text())
            self.assertEqual(set(final), {"started", "started_ns", "ended", "finished", "routing_s", "current", "left"})
            self.assertEqual(final["started"], final["started_ns"] / 10**9)
            self.assertEqual(final["finished"], ["one", "two"])
            self.assertEqual((final["current"], final["left"]), (None, []))
            self.assertEqual((seen[0]["current"], seen[0]["left"]), ("one", ["two", "bad"]))
            self.assertIsInstance(final["started"], float)
            self.assertIsInstance(final["routing_s"], (int, float))
            self.assertGreaterEqual(final["routing_s"], 0.0)
            self.assertGreaterEqual(final["ended"], final["started"])
            self.assertIsNone(seen[0]["ended"])
            self.assertEqual(seen[1]["finished"], ["one"])
            # Atomic replacement leaves no temporary file; the run lock is the run's own file.
            self.assertEqual(sorted(os.listdir(root / "logs")), ["refresh-run.lock", "refresh_run.json"])
            self.assertGreaterEqual(replace.call_count, 5)
            self.assertTrue(hasattr(refresh, "write_run_marker"))

    def test_a_single_index_refresh_writes_no_marker(self):
        from fleetwatch.memory import refresh
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reg = {"defaults": {}, "indexes": {"one": {}}}
            with mock.patch.object(refresh, "ROOT", root), mock.patch.object(refresh, "load_registry", return_value=reg), \
                    mock.patch.object(refresh, "run_one", return_value=True), mock.patch.object(refresh, "record_streak"), \
                    self.assertRaises(SystemExit):
                refresh._main(["--index", "one"])
            self.assertFalse((root / "logs" / "refresh_run.json").exists())

    def test_sigterm_during_index_loop_closes_the_run_marker(self):
        from fleetwatch.memory import refresh
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reg = {"defaults": {}, "indexes": {"one": {}, "two": {}}}

            def interrupt(_reg, name, _opts):
                if name == "two":
                    raise SystemExit(143)
                state = root / name / "state"
                state.mkdir(parents=True, exist_ok=True)
                (state / "last_run.json").write_text(json.dumps(dict(ok=True, finished=refresh.now_iso())))
                return True

            with mock.patch.object(refresh, "ROOT", root), mock.patch.object(refresh, "FAILURES_LOG", root / "logs" / "f.log"), \
                    mock.patch.object(refresh, "load_registry", return_value=reg), \
                    mock.patch.object(refresh, "run_one", interrupt), \
                    mock.patch.object(refresh, "record_streak"), \
                    self.assertRaises(SystemExit) as cm:
                refresh._main([])
            self.assertEqual(cm.exception.code, 143)
            marker = json.loads((root / "logs" / "refresh_run.json").read_text())
            self.assertIsNotNone(marker["ended"])
            self.assertGreaterEqual(marker["ended"], marker["started"])
            self.assertEqual(marker["finished"], ["one"])
            self.assertIn("interrupted", marker["error"])


if __name__ == "__main__":
    unittest.main()
