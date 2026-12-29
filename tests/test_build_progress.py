"""A refresh stops a build that no longer advances, lets a slow one that advances finish, and tries an
index whose build timed out once more at the end of a run over all indexes."""
import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")

from fleetwatch import index_health  # noqa: E402
from fleetwatch.memory import refresh  # noqa: E402
from fleetwatch.search import build_progress, engine  # noqa: E402
import test_refresh_reconcile as reconcile  # noqa: E402
from test_search_library import GARDEN, make_index  # noqa: E402

REPO = Path(refresh.__file__).resolve().parents[2]
FAKE = Path(__file__).resolve().parent / "fixtures" / "fake_encoder"


def running(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class Limit(unittest.TestCase):
    """run_bounded, with small programs that report progress the way a build does."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = Path(t.name).resolve()
        self.progress = self.dir / "progress"
        self.progress.touch()
        self.beats = []

    def run_bounded(self, body, timeout, watched=True):
        env = dict(os.environ, PYTHONPATH=str(REPO), **{build_progress.PROGRESS_ENV: str(self.progress)})
        src = "import time\nfrom fleetwatch.search.build_progress import report\n" + body
        watch = dict(progress=self.progress, beat=lambda: self.beats.append(1)) if watched else {}
        return refresh.run_bounded([sys.executable, "-c", src], self.dir, timeout=timeout, env=env, **watch)

    def test_a_slow_command_that_advances_outlives_the_timeout(self):
        t0 = time.monotonic()
        r = self.run_bounded("for _ in range(12):\n    time.sleep(0.5)\n    report()\nprint('done')\n", timeout=4)
        self.assertGreater(time.monotonic() - t0, 5)
        self.assertEqual((r.returncode, r.stdout), (0, "done\n"))
        self.assertGreater(len(self.beats), 2)

    def test_a_command_that_advances_forever_ends_at_the_ceiling(self):
        with mock.patch.object(refresh, "BUILD_CEILING_S", 5), self.assertRaises(refresh.BuildTimedOut) as cm:
            # The command ends by itself, so without a ceiling this fails instead of never ending.
            self.run_bounded("end = time.monotonic() + 20\nwhile time.monotonic() < end:\n    report()\n",
                             timeout=4)
        self.assertIn("timed out after 5s: ", str(cm.exception))

    def test_a_command_that_stops_advancing_is_stopped(self):
        with self.assertRaises(refresh.BuildTimedOut) as cm:
            self.run_bounded("report()\nwhile True:\n    print('alive', flush=True)\n    time.sleep(0.05)\n",
                             timeout=3)
        self.assertIn("timed out after 3s without progress", str(cm.exception))

    def test_output_is_not_progress(self):
        with self.assertRaises(refresh.BuildTimedOut) as cm:
            self.run_bounded("while True:\n    print('alive', flush=True)\n    time.sleep(0.05)\n", timeout=2)
        self.assertIn("timed out after 2s: ", str(cm.exception))
        self.assertEqual(self.beats, [])

    def test_an_unwatched_command_has_the_limit_in_total_even_when_it_reports(self):
        with self.assertRaises(refresh.BuildTimedOut) as cm:
            self.run_bounded("while True:\n    report()\n    time.sleep(0.1)\n", timeout=2, watched=False)
        self.assertIn("timed out after 2s: ", str(cm.exception))

    def test_a_report_without_a_watcher_does_nothing(self):
        gone = self.dir / "gone"
        for path in (str(gone), str(self.dir), ""):
            with mock.patch.dict(os.environ, {build_progress.PROGRESS_ENV: path}):
                build_progress.report()
        self.assertFalse(gone.exists())
        self.assertEqual(build_progress.advances(gone), 0)


@unittest.skipIf(engine.np is None, "numpy is not installed")
class Builds(unittest.TestCase):
    """Real engine builds, started by a session index's own build(), with a stand-in model."""

    WRAPPER = ("import sys, time\nfrom pathlib import Path\n"
               "from fleetwatch.search import cli, engine\n"
               "engine.ENCODE_SLICE = 2\n%s\n"
               "cli.main(Path(__file__).parent, argv=['build'])\n")

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve()
        self.log = self.root / "encoded.jsonl"
        self.d = make_index(self.root, "garden", GARDEN)
        self.similarity(backend="sentence-transformers", model="stand-in")
        self.wrapper()
        for p in (mock.patch.object(refresh, "ROOT", self.root),
                  mock.patch.object(refresh, "BUILD_PY", sys.executable),
                  mock.patch.dict(os.environ, {"PYTHONPATH": os.pathsep.join((str(FAKE), str(REPO))),
                                               "HF_HUB_OFFLINE": "1", "FAKE_ENCODER_LOG": str(self.log)})):
            p.start()
            self.addCleanup(p.stop)

    def similarity(self, **values):
        path = self.d / "search_config.yaml"
        cfg = engine.yaml.safe_load(path.read_text())
        cfg["similarity"].update(values)
        path.write_text(engine.yaml.safe_dump(cfg))

    def wrapper(self, extra=""):
        (self.d / "search.py").write_text(self.WRAPPER % extra)

    def index(self):
        ix = refresh.Index.__new__(refresh.Index)
        ix.name, ix.dir, ix.state = "garden", self.d, self.d / "state"
        ix.index_file = self.d / "index" / "garden.sqlite"
        return ix

    def build(self, timeout, **env):
        with mock.patch.dict(os.environ, env), mock.patch.object(refresh, "BUILD_TIMEOUT_S", timeout):
            return self.index().build()

    def encoders(self):
        return [json.loads(ln)["pid"] for ln in self.log.read_text().splitlines()]

    def borrow(self):
        """Another interpreter embeds: the build's own Python cannot import the model."""
        self.similarity(embedding_pythons=[sys.executable])
        self.wrapper("sys.modules['sentence_transformers'] = None")

    def test_a_slow_build_that_advances_finishes(self):
        for borrowed in (False, True):
            with self.subTest(borrowed=borrowed):
                if borrowed:
                    self.borrow()
                (self.d / "index" / "garden.sqlite").unlink(missing_ok=True)
                for i in range(6):
                    (self.d / "corpus" / "notes" / ("bed%d.md" % i)).write_text(
                        "# Bed %d\n\nBed number %d holds a row of beans and a stake." % (i, i))
                seconds, line = self.build(8, FAKE_ENCODER_DELAY="2")
                self.assertGreater(seconds, 8)
                self.assertIn("0 windows reused, 11 embedded", line)

    def assert_stopped(self, message, timeout=5, **env):
        with self.assertRaises(refresh.BuildTimedOut) as cm:
            self.build(timeout, **env)
        self.assertIn(message, str(cm.exception))
        self.assertEqual([p.name for p in (self.d / "index").iterdir() if p.name.endswith(".sqlite")], [])
        for pid in self.encoders():
            deadline = time.monotonic() + 5
            while running(pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(running(pid), "process %d outlived its build" % pid)

    def test_a_build_that_hangs_is_stopped_wherever_it_hangs(self):
        for borrowed in (False, True):
            if borrowed:
                self.borrow()
            for calls, where in (("0", "loading the model"), ("1", "between two batches")):
                with self.subTest(where=where, borrowed=borrowed):
                    self.log.unlink(missing_ok=True)
                    self.assert_stopped("timed out after 5s without progress", FAKE_ENCODER_HANG_AFTER=calls)

    def test_a_build_that_hangs_after_embedding_is_stopped(self):
        self.wrapper("engine.os.replace = lambda *a: time.sleep(60)")
        self.assert_stopped("timed out after 5s without progress")

    def test_waiting_for_the_build_lock_is_not_progress(self):
        import fcntl
        (self.d / "index").mkdir()
        self.log.touch()
        with open(self.d / "index" / "garden.sqlite.lock", "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            self.assert_stopped("timed out after 3s: ", timeout=3)

    def test_the_refresh_lock_stays_fresh_while_a_build_advances(self):
        ix, beats = self.index(), []
        ix.beat = lambda: beats.append(1)
        with mock.patch.dict(os.environ, {"FAKE_ENCODER_DELAY": "1.5"}):
            ix.build()
        self.assertTrue(beats)

    def test_full_makes_the_build_embed_everything(self):
        ix = self.index()
        self.assertIn("5 embedded", ix.build()[1])
        self.assertIn("5 windows reused, 0 embedded", ix.build()[1])
        ix.embed_afresh = True
        self.assertIn("0 windows reused, 5 embedded", ix.build()[1])

    def test_a_plain_indexs_command_has_the_limit_in_total_and_gets_full(self):
        entry = {"kind": "plain", "sources": [str(self.d / "corpus")], "index_file": str(self.root / "none"),
                 "refresh": [["{python}", str(self.d / "search.py"), "build"]]}
        reg = {"defaults": {}, "indexes": {"garden": entry}}

        def run(full, timeout=60, **env):
            opts = argparse.Namespace(full=full, build=True)
            self.log.unlink(missing_ok=True)
            with mock.patch.dict(os.environ, env), mock.patch.object(refresh, "BUILD_TIMEOUT_S", timeout), \
                    contextlib.redirect_stdout(io.StringIO()):
                ok = refresh.run_one(reg, "garden", opts)
            info = json.loads((self.d / "state" / "last_run.json").read_text())
            return ok, info, len(self.encoders()) if self.log.exists() else 0
        self.assertEqual(run(False)[::2], (True, 3))
        self.assertEqual(run(False)[::2], (True, 0))
        self.assertEqual(run(True)[::2], (True, 3))
        ok, info, _ = run(True, timeout=5, FAKE_ENCODER_DELAY="2.5")
        self.assertEqual((ok, info["timed_out"]), (False, True))
        self.assertIn("timed out after 5s: ", info["error"])


class Retry(unittest.TestCase):
    """`refresh --all` over indexes whose refreshes end as scripted: "ok", "timeout" or "error"."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve()
        self.log = self.root / "logs" / "failures.log"
        for attr, value in (("ROOT", self.root), ("REGISTRY", self.root / "no-registry.yaml"),
                            ("REGISTRY_DIR", self.root / "no-registry.d"), ("FAILURES_LOG", self.log)):
            p = mock.patch.object(refresh, attr, value)
            p.start()
            self.addCleanup(p.stop)
        self.ran, self.markers, self.hooks = [], [], {}

    def go(self, script, argv=(), code=None):
        """Run over the indexes of `script` ({name: [outcome of each attempt]}); returns the output."""
        self.reg = {"defaults": {}, "indexes": {n: {"group": "team"} for n in script}}
        left = {n: list(v) for n, v in script.items()}

        def make(name, entry, defaults):
            def one(opts, beat, plan=None):
                time.sleep(0.02)        # past the start of the run on a file system with coarse times
                self.ran.append(name)
                self.markers.append(refresh.read_run_marker())
                outcome = left[name].pop(0)
                self.hooks.get((name, self.ran.count(name)), lambda: None)()
                if outcome == "ok":
                    self.succeed(name)
                    raise Done
                if outcome == "stop":
                    raise SystemExit(143)
                raise {"timeout": refresh.BuildTimedOut("timed out after 1800s without progress: index build"),
                       "error": RuntimeError("engine build failed: timed out talking to a disk")}[outcome]
            return mock.Mock(state=self.root / name / "state", refresh=one)

        class Done(BaseException):
            """Ends run_one early: the summary it prints of a good run is not what is tested."""
        real = refresh.run_one

        def run_one(*a, **k):
            try:
                return real(*a, **k)
            except Done:
                return True
        out = io.StringIO()
        with mock.patch.object(refresh, "Index", make), mock.patch.object(refresh, "run_one", run_one), \
                mock.patch.object(refresh, "load_registry", return_value=self.reg), \
                mock.patch.object(refresh, "resolve_routing", return_value=refresh.routing.RoutingPlan()), \
                contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
            refresh._main(list(argv))
        self.assertEqual(cm.exception.code, code)
        self.assertTrue(argv or refresh.read_run_marker()["ended"])
        return out.getvalue()

    def succeed(self, name):
        state = self.root / name / "state"
        state.mkdir(parents=True, exist_ok=True)
        (state / "last_run.json").write_text(json.dumps(dict(index=name, ok=True, finished=refresh.now_iso())))

    def streak(self, name):
        return index_health.read_streak(self.root, name)[0]

    def failures(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_an_index_that_timed_out_runs_once_more_after_all_the_others(self):
        out = self.go({"alder": ["timeout", "ok"], "birch": ["ok"], "cedar": ["ok"]}, code=0)
        self.assertEqual(self.ran, ["alder", "birch", "cedar", "alder"])
        self.assertIn("3 ok, 0 skipped, 0 failed", out)
        self.assertEqual((self.streak("alder"), self.failures()), (0, []))
        self.assertEqual(refresh.read_run_marker()["finished"], ["birch", "cedar", "alder"])

    def test_a_second_timeout_is_one_failed_run_and_ends_it(self):
        out = self.go({"alder": ["timeout", "timeout"], "birch": ["ok"]}, code=1)
        self.assertEqual(self.ran, ["alder", "birch", "alder"])
        self.assertIn("1 ok, 0 skipped, 1 failed (alder)", out)
        self.assertEqual((self.streak("alder"), len(self.failures())), (1, 1))
        self.assertEqual(refresh.read_run_marker()["finished"], ["birch"])
        self.go({"alder": ["timeout", "error"]}, code=1)
        self.assertEqual((self.streak("alder"), len(self.failures())), (2, 2))
        self.assertIn("talking to a disk", self.failures()[-1])

    def test_a_streak_ends_when_the_second_attempt_succeeds(self):
        self.go({"alder": ["error"]}, code=1)
        self.go({"alder": ["timeout", "ok"]}, code=0)
        self.assertEqual(self.streak("alder"), 0)
        self.assertIn("recovered after 1 failed run(s)", self.failures()[-1])

    def test_a_failure_for_another_reason_is_not_retried(self):
        self.go({"alder": ["error"], "birch": ["ok"]}, code=1)      # its message says "timed out" too
        self.assertEqual((self.ran, self.streak("alder")), (["alder", "birch"], 1))

    def test_a_timeout_an_earlier_run_recorded_is_not_retried(self):
        self.go({"alder": ["timeout", "timeout"]}, code=1)
        self.ran.clear()
        os.utime(self.root / "alder" / "state" / "last_run.json", (1, 1))
        broken = mock.Mock(side_effect=ValueError("bad entry"))     # a failure that records nothing
        with mock.patch.object(refresh, "load_registry", return_value=self.reg), \
                mock.patch.object(refresh, "Index", broken), mock.patch.object(refresh, "resolve_routing"), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            refresh._main([])
        self.assertEqual((broken.call_count, self.streak("alder")), (1, 2))

    def test_the_marker_names_the_retry_and_offers_none_to_a_helping_run(self):
        self.go({"alder": ["timeout", "ok"], "birch": ["timeout", "ok"], "cedar": ["ok"]}, code=0)
        self.assertEqual([(m["current"], m["left"], m["ended"]) for m in self.markers[3:]],
                         [("alder", [], None), ("birch", [], None)])

    def test_a_scheduled_run_during_the_retries_adds_no_second_failure(self):
        out = io.StringIO()

        def scheduled():
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
                refresh._main([])
            self.assertEqual(cm.exception.code, 0)
        self.hooks["alder", 2] = scheduled
        self.go({"alder": ["timeout", "timeout"], "birch": ["timeout", "timeout"]}, code=1)
        self.assertEqual(self.ran, ["alder", "birch", "alder", "birch"])
        self.assertIn("nothing started", out.getvalue())
        self.assertEqual((self.streak("alder"), self.streak("birch")), (1, 1))

    def test_an_index_removed_before_its_retry_is_passed_over(self):
        self.hooks["birch", 1] = lambda: self.reg["indexes"].pop("alder")
        with mock.patch.object(refresh, "current_entry", lambda reg, name: self.reg["indexes"].get(name)):
            out = self.go({"alder": ["timeout"], "birch": ["ok"]}, code=0)
        self.assertIn("[alder] removed from the registry", out)
        self.assertIn("1 ok, 1 skipped, 0 failed", out)
        self.assertEqual(self.streak("alder"), 0)

    def test_an_index_another_run_refreshed_before_its_retry_is_passed_over(self):
        self.hooks["birch", 1] = lambda: self.succeed("alder")
        out = self.go({"alder": ["timeout"], "birch": ["ok"]}, code=0)
        self.assertIn("1 ok, 1 skipped, 0 failed", out)
        self.assertEqual(self.streak("alder"), 0)

    def test_an_index_whose_lock_is_held_at_its_retry_stays_failed(self):
        self.hooks["birch", 1] = lambda: (self.root / "alder" / "state" / "refresh.lock.d").mkdir()
        out = self.go({"alder": ["timeout"], "birch": ["ok"]}, code=1)
        self.assertIn("1 ok, 0 skipped, 1 failed (alder)", out)
        self.assertEqual(self.streak("alder"), 1)

    def test_a_run_stopped_before_or_during_the_retry_still_counts_the_failure_once(self):
        self.go({"alder": ["timeout"], "birch": ["stop"]}, code=143)
        self.assertEqual((self.streak("alder"), len(self.failures())), (1, 1))
        self.go({"alder": ["timeout", "stop"], "birch": ["ok"]}, code=143)
        self.assertEqual((self.streak("alder"), len(self.failures())), (2, 2))
        self.assertIn("interrupted", refresh.read_run_marker()["error"])

    def test_a_stopped_run_counts_no_failure_for_an_index_refreshed_since(self):
        self.hooks["birch", 1] = lambda: self.succeed("alder")
        self.go({"alder": ["timeout"], "birch": ["stop"]}, code=143)
        self.assertEqual((self.streak("alder"), self.failures()), (0, []))

    def test_a_stopped_run_counts_no_failure_for_an_index_that_left_the_registry(self):
        self.hooks["birch", 1] = lambda: self.reg["indexes"].pop("alder")
        with mock.patch.object(refresh, "current_entry", lambda reg, name: self.reg["indexes"].get(name)):
            self.go({"alder": ["timeout"], "birch": ["stop"]}, code=143)
        self.assertEqual((self.streak("alder"), self.failures()), (0, []))

    def test_a_stopped_run_counts_the_failure_when_the_registry_cannot_be_read(self):
        def broken(reg, name):
            if "birch" in self.ran:
                raise ValueError("the registry does not parse")
            return reg["indexes"][name]
        with mock.patch.object(refresh, "current_entry", broken):
            self.go({"alder": ["timeout"], "birch": ["stop"]}, code=143)
        self.assertEqual(self.streak("alder"), 1)
        self.assertTrue(refresh.read_run_marker()["ended"])

    def test_a_refresh_of_one_index_is_not_retried(self):
        self.go({"alder": ["timeout"]}, argv=["--index", "alder"], code=1)
        self.assertEqual((self.ran, self.streak("alder")), (["alder"], 1))


class SecondAttempt(unittest.TestCase):
    """What the second attempt at an index does, with the real refresh and stand-in builds."""

    def setUp(self):
        reconcile.Reconcile.setUp(self)
        refresh.REGISTRY.parent.mkdir(parents=True, exist_ok=True)

    def run_all(self, **indexes):
        refresh.REGISTRY.write_text(engine.yaml.safe_dump(
            {"defaults": {"tag": True, "tag_budget_per_run": 7}, "indexes": indexes}))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
            refresh._main([])
        return cm.exception.code, out.getvalue()

    def test_it_finishes_the_build_and_tags_nothing(self):
        budgets, builds = [], []

        def tag(live, cache, tc, tags_path, usage_path, budget, *a, **kw):
            budgets.append(budget)
            return dict(attempted=budget, tagged=0, failed=0, deferred=0)

        def build(ix):
            builds.append(ix.name)
            if len(builds) == 1:
                raise refresh.BuildTimedOut("timed out after 1800s without progress: index build")
            return 0.1, "Indexed"
        with mock.patch.object(refresh.session_tagger, "tag_records", tag), \
                mock.patch.object(refresh.Index, "build", build):
            code, out = self.run_all(demo=self.entry)
        self.assertEqual((code, builds, budgets), (0, ["demo", "demo"], [7]), out)

    def test_it_runs_a_plain_indexs_commands_even_when_the_first_attempt_published(self):
        folder = refresh.ROOT / "library"
        folder.mkdir(parents=True)
        source, index_file, log = folder / "page.md", folder / "library.sqlite", folder / "ran.txt"
        source.write_text("# Page\n")
        os.utime(source, (1_700_000_000, 1_700_000_000))
        note = "import sys, time\nopen(%r, 'a').write(%%r + '\\n')\n" % str(log)
        publish = note % "publish" + "open(%r, 'w').write('db')\n" % str(index_file)
        check = note % "check" + "time.sleep(%s)\n"
        for slow, code in (("60 if open(%r).read().count('check') == 1 else 0" % str(log), 0), ("60", 1)):
            with self.subTest(code=code):
                index_file.unlink(missing_ok=True)
                log.unlink(missing_ok=True)
                entry = {"kind": "plain", "group": "team", "sources": [str(source)],
                         "index_file": str(index_file),
                         "refresh": [["{python}", "-c", publish], ["{python}", "-c", check % slow]]}
                with mock.patch.object(refresh, "BUILD_TIMEOUT_S", 3):
                    got, out = self.run_all(library=entry)
                self.assertEqual((got, log.read_text().split()), (code, ["publish", "check"] * 2), out)

    def test_a_refresh_gives_its_build_the_touch_of_its_lock(self):
        ages = []

        def build(ix):
            lock = ix.state / "refresh.lock.d"
            os.utime(lock, (1, 1))
            ix.beat()
            ages.append(time.time() - lock.stat().st_mtime)
            return 0.1, "Indexed"
        with mock.patch.object(refresh.Index, "build", build), \
                mock.patch.object(refresh.session_tagger, "tag_records",
                                  return_value=dict(attempted=0, tagged=0, failed=0, deferred=0)):
            self.run_all(demo=self.entry)
        self.assertEqual(len(ages), 1)
        self.assertLess(ages[0], 600)


if __name__ == "__main__":
    unittest.main()
