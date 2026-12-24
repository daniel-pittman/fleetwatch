"""Index reliability after interruptions and on large docs folders: an interrupted build keeps the
previous database when a run only added text, a refresh lock names its holder and is broken when
that process is gone, an orphaned build that published clears the pending marker, a whole-registry
run goes stalest first and a scheduled run helps a long one, a briefly missing docs folder keeps its
documents, and the docs pass never walks below its include globs' depth. Synthetic transcripts,
registries and folders in temp folders only."""
import argparse
import contextlib
import glob
import io
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")

import test_refresh_reconcile as rr  # noqa: E402
from fleetwatch.memory import refresh  # noqa: E402
from tests import no_system_policy  # noqa: F401  (never this machine's real lock)


def dead_pid():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def grow(path, day, words):
    """Append one exchange to a transcript, keeping its old modification time."""
    def line(d):
        return json.dumps(d, separators=(",", ":")) + "\n"
    with open(path, "a") as fh:
        fh.write(line(dict(type="user", message=dict(role="user", content="Question about the %s?" % words),
                           timestamp="2026-04-%02dT16:00:00Z" % day)))
        fh.write(line(dict(type="assistant", message=dict(id="m%d" % day, content=[
            dict(type="text", text="Answer about the %s." % words)]),
            timestamp="2026-04-%02dT16:00:05Z" % day)))
    os.utime(path, (1_700_000_000, 1_700_000_000))


class InterruptedBuildAfterGrowth(unittest.TestCase):
    """The keep rule holds when a run only added or updated exchanges under the same rules; a
    corpus file no live record backs, or an exchange the scan newly dropped, still drops the old
    database."""
    setUp = rr.Reconcile.setUp
    refresh = rr.Reconcile.refresh

    def test_an_interrupted_build_after_a_transcript_grows_keeps_the_database(self):
        ix, _ = self.refresh()
        self.assertTrue(ix.index_file.exists())
        grow(self.a / (rr.SIDS[0] + ".jsonl"), 5, "kestrel nest")
        with self.assertRaises(RuntimeError):
            self.refresh(fail=True)
        self.assertTrue(ix.index_file.exists())
        self.assertTrue(ix.build_marker().exists())
        ix, info = self.refresh()
        self.assertTrue(info["built"])
        self.assertEqual(len(list((ix.dir / "corpus" / "session").rglob("*.md"))), 3)

    def test_a_corpus_file_no_record_backs_still_drops_the_database(self):
        ix, _ = self.refresh()
        grow(self.a / (rr.SIDS[0] + ".jsonl"), 5, "kestrel nest")
        stray = ix.dir / "corpus" / "session" / "2026-04" / "20260401" / "Sffffff-EX-0001.owner.md"
        stray.write_text("# stray\n")
        with self.assertRaises(RuntimeError):
            self.refresh(fail=True)
        self.assertFalse(ix.index_file.exists())

    def test_an_exchange_the_scan_newly_drops_drops_the_database(self):
        ix, _ = self.refresh()
        grow(self.a / (rr.SIDS[0] + ".jsonl"), 5, "kestrel nest")
        grow(self.a / (rr.SIDS[0] + ".jsonl"), 6, "heron pond")     # kept, so a build runs
        real = refresh.Scanner.scan_records

        def scan(scanner, recs, triage=None):
            out = real(scanner, recs, triage)
            for r in recs:
                if "kestrel" in (r.get("user_text") or ""):
                    r["dropped"] = "anon-id-pairing"
            return out
        with mock.patch.object(refresh.Scanner, "scan_records", scan), \
                self.assertRaises(RuntimeError):
            self.refresh(fail=True)
        self.assertFalse(ix.index_file.exists())

    def test_a_newly_withheld_exchange_without_a_cached_tag_drops_the_database(self):
        self.entry["transcripts"]["withhold_patterns"] = ["qzvex"]
        ix, _ = self.refresh()
        before = set((ix.dir / "corpus" / "session").rglob("*.md"))
        self.assertFalse((ix.state / "tags.jsonl").exists())
        rr.transcript(self.a / (rr.SIDS[0] + ".jsonl"), 1, "panel", " qzvex")
        with self.assertRaisesRegex(RuntimeError, "engine build failed"):
            self.refresh(fail=True, full=True)
        self.assertEqual(set((ix.dir / "corpus" / "session").rglob("*.md")), before)
        self.assertTrue(any(refresh.session_parse.WITHHELD_TEXT in p.read_text() for p in before))
        self.assertFalse(ix.index_file.exists())
        self.assertTrue(ix.build_marker().exists())


class LockHolder(unittest.TestCase):
    """A refresh lock records its holder's process ID; a lock whose holder is gone is broken at
    once, a live holder's lock is kept, and a lock with no recorded holder keeps the age rule."""

    def setUp(self):
        import tempfile
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.state = Path(t.name).resolve() / "demo" / "state"
        self.lock = self.state / "refresh.lock.d"

    def hold(self, pid=None, age=0):
        self.lock.mkdir(parents=True)
        if pid is not None:
            (self.lock / "pid").write_text("%d\n" % pid)
        if age:
            old = time.time() - age
            os.utime(self.lock, (old, old))

    def test_the_lock_records_its_holder_and_releases_only_its_own(self):
        with refresh.Lock(self.state) as lock:
            self.assertIsNotNone(lock)
            self.assertEqual((self.lock / "pid").read_text().strip(), str(os.getpid()))
            self.assertEqual(refresh.lock_holder(self.lock), os.getpid())
        self.assertFalse(self.lock.exists())

    def test_a_lock_whose_holder_is_gone_is_broken_at_once(self):
        self.hold(dead_pid())
        with refresh.Lock(self.state) as lock:
            self.assertIsNotNone(lock)
            self.assertEqual(refresh.lock_holder(self.lock), os.getpid())
        self.assertFalse(self.lock.exists())

    def test_a_live_holders_lock_is_kept(self):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.hold(p.pid, age=refresh.LOCK_STALE_S + 60)
        with refresh.Lock(self.state) as lock:
            self.assertIsNone(lock)
        self.assertEqual(refresh.lock_holder(self.lock), p.pid)

    def test_a_lock_with_no_recorded_holder_keeps_the_age_rule(self):
        self.hold()
        with refresh.Lock(self.state) as lock:
            self.assertIsNone(lock)
        self.lock.rmdir()
        self.hold(age=refresh.LOCK_STALE_S + 60)
        with refresh.Lock(self.state) as lock:
            self.assertIsNotNone(lock)

    def test_a_lock_taken_over_by_another_process_is_not_removed_by_the_first(self):
        with refresh.Lock(self.state) as lock:
            (self.lock / "pid").write_text("%d\n" % (os.getpid() + 1))     # another holder now
        self.assertTrue(self.lock.exists())

    def test_a_lock_retaken_between_the_stale_check_and_break_is_never_displaced(self):
        gone = dead_pid()
        self.hold(gone)
        real_alive = refresh.pid_alive
        real_rename = os.rename
        checked = False
        contenders = []

        def alive(pid):
            nonlocal checked
            if pid == gone and not checked:
                checked = True
                (self.lock / "pid").unlink()
                self.lock.rmdir()                         # another breaker won
                self.hold(os.getpid())                    # that refresh is now live
            return real_alive(pid)

        def rename(src, dst):
            real_rename(src, dst)
            if Path(src) == self.lock:
                contenders.append(refresh.Lock(self.state)._take())

        with mock.patch.object(refresh, "pid_alive", alive), \
                mock.patch.object(refresh.os, "rename", rename):
            with refresh.Lock(self.state) as lock:
                self.assertIsNone(lock)
        self.assertTrue(checked)
        self.assertEqual(contenders, [])
        self.assertEqual(refresh.lock_holder(self.lock), os.getpid())

    def test_twenty_rounds_of_concurrent_stale_breaks_admit_one_holder_each(self):
        gone = dead_pid()
        with ThreadPoolExecutor(max_workers=4) as pool:
            for attempt in range(20):
                with self.subTest(attempt=attempt):
                    self.hold(gone)
                    start = threading.Barrier(4, timeout=5)
                    entered = threading.Barrier(4, timeout=5)

                    def contend(_):
                        start.wait()
                        with refresh.Lock(self.state) as lock:
                            entered.wait()  # The winner stays inside until all contenders try.
                            return lock is not None

                    self.assertEqual(sum(pool.map(contend, range(4))), 1)
                    self.assertFalse(self.lock.exists())

    def test_the_board_does_not_call_a_dead_holders_lock_a_refresh(self):
        from fleetwatch import index_health
        self.hold(dead_pid())
        self.assertIsNone(index_health._lock_age(str(self.state.parent.parent), "demo"))
        self.lock.joinpath("pid").write_text("%d\n" % os.getpid())
        self.assertIsNotNone(index_health._lock_age(str(self.state.parent.parent), "demo"))


class OrphanedBuild(unittest.TestCase):
    """A build outlives a SIGKILLed refresh (it runs in its own session) and can publish on its
    own: the next refresh clears the pending marker instead of building again."""
    setUp = rr.Reconcile.setUp
    refresh = rr.Reconcile.refresh

    def killed_during_build(self):
        """A refresh whose build was cut off, as a SIGKILL leaves it: the marker stays and no
        database was published."""
        ix, _ = self.refresh()
        rr.transcript(self.a / (rr.SIDS[2] + ".jsonl"), 3, "gate hinge")
        with self.assertRaises(RuntimeError):
            self.refresh(fail=True)
        self.assertTrue(ix.build_marker().exists())
        return ix

    def publish(self, ix, identity):
        ix.index_file.unlink(missing_ok=True)
        with contextlib.closing(sqlite3.connect(ix.index_file)) as db, db:
            db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            db.execute("INSERT INTO meta VALUES ('refresh_build', ?)", (json.dumps(identity),))
        later = ix.build_marker().stat().st_mtime + 5
        os.utime(ix.index_file, (later, later))

    def test_a_late_build_cannot_claim_a_different_marker(self):
        ix = self.killed_during_build()
        marker = ix.build_marker()
        rules = ix.build_rules_file().read_bytes()
        fingerprint = ix.rules_fingerprint()
        pending = json.dumps({"build_id": "qzvex", "fingerprint": fingerprint}).encode()
        for build in ({"build_id": "zqvut", "fingerprint": fingerprint},
                      {"build_id": "qzvex", "fingerprint": "different"}):
            with self.subTest(build=build):
                marker.write_bytes(pending)
                self.publish(ix, build)
                self.assertFalse(ix.published_since(marker))
                self.assertEqual(marker.read_bytes(), pending)
                self.assertEqual(ix.build_rules_file().read_bytes(), rules)

    def test_a_build_that_published_after_the_marker_clears_it_without_rebuilding(self):
        ix = self.killed_during_build()
        ix.build_rules_file().unlink()
        pending = json.loads(ix.build_marker().read_text())
        self.publish(ix, {"build_id": pending["build_id"], "fingerprint": pending["fingerprint"]})
        self.builds.clear()
        ix, info = self.refresh()
        self.assertEqual(self.builds, [])
        self.assertFalse(info["built"] or info["build_retried"])
        self.assertFalse(ix.build_marker().exists())
        self.assertEqual(json.loads(ix.build_rules_file().read_text())["fingerprint"],
                         ix.rules_fingerprint())

    def test_a_marker_newer_than_the_database_still_rebuilds(self):
        ix = self.killed_during_build()
        earlier = ix.build_marker().stat().st_mtime - 5
        os.utime(ix.index_file, (earlier, earlier))
        self.builds.clear()
        ix, info = self.refresh()
        self.assertEqual(self.builds, ["demo"])
        self.assertTrue(info["build_retried"])

    def test_a_legacy_marker_rebuilds_even_if_the_database_is_newer(self):
        ix = self.killed_during_build()
        ix.build_marker().write_text("2026-04-01T10:00:00-06:00\n")     # the older plain-text form
        later = ix.build_marker().stat().st_mtime + 5
        os.utime(ix.index_file, (later, later))
        self.builds.clear()
        ix, info = self.refresh()
        self.assertEqual(self.builds, ["demo"])
        self.assertTrue(info["build_retried"])
        self.assertFalse(ix.build_marker().exists())

    def test_the_engine_publishes_the_refresh_identity_with_the_database(self):
        from test_search_library import make_index

        ix = self.killed_during_build()
        make_index(ix.dir.parent, ix.name, {
            "panel.md": "# Panel\n\nA latch holds the panel in place while the cover is open.",
        })
        wrapper = ix.dir / "search.py"
        wrapper.write_text(
            "from pathlib import Path\n"
            "from fleetwatch.search import engine\n"
            "root = Path(__file__).parent\n"
            "engine.Index(root).build()\n"
        )
        with mock.patch.object(refresh, "BUILD_PY", sys.executable):
            self.assertTrue(ix.build_if(True)[0])
        self.assertFalse(ix.build_marker().exists())
        identity = ix.published_build()
        self.assertTrue(identity["build_id"])
        self.assertEqual(identity["fingerprint"], ix.rules_fingerprint())


class DeadTempFiles(unittest.TestCase):
    """Temp databases of builds that are gone are removed before the corpus is read, and under
    the build lock every other build's temp file is from a build that is gone, whatever process
    now has its ID."""

    def test_dead_temp_files_go_even_when_chunk_collection_fails(self):
        import tempfile
        from fleetwatch.search import engine
        from test_search_library import GARDEN, make_index
        with tempfile.TemporaryDirectory() as tmp:
            d = make_index(tmp, "garden", GARDEN)
            (d / "index").mkdir()
            dead = d / "index" / ("garden.sqlite.tmp.%d" % dead_pid())
            reused = d / "index" / ("garden.sqlite.tmp.%d" % os.getppid())     # a live, unrelated process
            for p in (dead, reused):
                p.write_text("left behind")
            with mock.patch.object(engine, "collect_chunks", side_effect=RuntimeError("unreadable")), \
                    self.assertRaises(RuntimeError):
                engine.Index(d).build()
            self.assertFalse(dead.exists())
            self.assertFalse(reused.exists())


class WholeRegistryRuns(unittest.TestCase):
    """A whole-registry run takes the stalest index first; a scheduled run that finds one running
    names its start and what it has left, and refreshes the indexes it has not reached; an index
    moved into a protected group mid-run is checked again before it is touched."""

    def setUp(self):
        import tempfile
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve()
        for attr, value in (("ROOT", self.root), ("REGISTRY", self.root / "no-registry.yaml"),
                            ("REGISTRY_DIR", self.root / "no-registry.d"),
                            ("FAILURES_LOG", self.root / "logs" / "f.log")):
            p = mock.patch.object(refresh, attr, value)
            p.start()
            self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ, {"FLEETWATCH_CONFIG_DIR": str(self.root / "config")})
        env.start()
        self.addCleanup(env.stop)
        self.reg = {"defaults": {}, "indexes": {n: {"group": "team"} for n in ("alder", "birch", "cedar", "dogwood")}}
        self.called = []

    def last_run(self, name, minutes_ago):
        state = self.root / name / "state"
        state.mkdir(parents=True, exist_ok=True)
        when = refresh.datetime.fromtimestamp(time.time() - 60 * minutes_ago, refresh.PARSE_RULES.tz)
        (state / "last_run.json").write_text(json.dumps(dict(ok=True, finished=when.isoformat())))

    def run_one(self, reg, name, opts):
        self.called.append(name)
        self.last_run(name, 0)
        return True

    def main(self, argv=(), run_one=None, caller=None, routing_side_effect=None):
        from fleetwatch import indexes
        out = io.StringIO()
        with mock.patch.object(refresh, "load_registry", return_value=self.reg), \
                mock.patch.object(refresh, "run_one", run_one or self.run_one), \
                mock.patch.object(refresh, "record_streak"), \
                mock.patch.object(refresh, "resolve_routing", side_effect=routing_side_effect) as routing, \
                mock.patch.object(indexes, "classify_caller",
                                  return_value=caller or indexes.Caller("owner")), \
                contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
            refresh._main(list(argv))
        self.routing_calls = routing.call_count
        return cm.exception.code, out.getvalue()

    def marker(self, left, current="alder", started=None, plan=None):
        started = started or time.time() - 3600
        refresh.routing.save_plan(self.root / ".routing-plan.json", started,
                                  plan if plan is not None else refresh.routing.RoutingPlan())
        (self.root / "logs").mkdir(parents=True, exist_ok=True)
        (self.root / "logs" / "refresh_run.json").write_text(json.dumps(dict(
            started=started, ended=None, finished=[], routing_s=1.0,
            current=current, left=left)))

    def test_a_whole_registry_run_takes_the_stalest_index_first(self):
        self.last_run("alder", 5)
        self.last_run("birch", 90)
        self.last_run("dogwood", 30)
        code, out = self.main()
        self.assertEqual(code, 0)
        self.assertEqual(self.called, ["cedar", "birch", "dogwood", "alder"])

    def test_a_rerun_in_the_same_second_still_refreshes_the_index(self):
        second = int(time.time()) - 2
        self.reg["indexes"] = {"alder": self.reg["indexes"]["alder"]}
        self.last_run("alder", 0)
        last_run = self.root / "alder" / "state" / "last_run.json"
        finished = refresh.datetime.fromtimestamp(second, refresh.PARSE_RULES.tz).isoformat()
        last_run.write_text(json.dumps(dict(ok=True, finished=finished)))
        previous_ns = second * 10**9 + 100_000_000
        os.utime(last_run, ns=(previous_ns, previous_ns))
        with mock.patch.object(refresh.time, "time", return_value=second + 0.5), \
                mock.patch.object(refresh.time, "time_ns", return_value=previous_ns + 400_000_000):
            code, out = self.main()
        self.assertEqual((code, self.called), (0, ["alder"]))
        self.assertIn("1 ok, 0 skipped", out)

    def test_a_scheduled_run_names_the_running_runs_start_and_what_it_has_left(self):
        started = time.time() - 7200
        self.marker(["birch", "cedar", "dogwood"], started=started)
        when = refresh.datetime.fromtimestamp(started, refresh.PARSE_RULES.tz).isoformat(timespec="seconds")
        with refresh.run_lock(), refresh.help_lock():
            code, out = self.main()
        self.assertEqual((code, self.called), (0, []))
        self.assertIn("a refresh run is already in progress (started %s, 3 indexes left, and another "
                      "run is already refreshing them); nothing started" % when, out)
        self.assertEqual(self.routing_calls, 0)

    def test_a_scheduled_run_refreshes_what_the_long_run_has_not_reached_from_the_end(self):
        self.marker(["birch", "cedar", "dogwood"])

        def run_one(reg, name, opts):
            if name == "dogwood":       # meanwhile the long run moves on to birch
                self.marker(["cedar", "dogwood"], current="birch",
                            started=refresh.read_run_marker()["started"])
            return self.run_one(reg, name, opts)
        with refresh.run_lock():
            code, out = self.main(run_one=run_one)
        self.assertEqual((code, self.called), (0, ["dogwood", "cedar"]))
        self.assertIn("this run refreshes the indexes it has not reached", out)
        self.assertIn("2 ok, 1 skipped, 0 failed", out)
        self.assertFalse(json.loads((self.root / "logs" / "refresh_run.json").read_text())["ended"])

    def test_a_helper_never_writes_routing_files_while_the_main_run_holds_the_lock(self):
        plan = refresh.routing.RoutingPlan()
        run = refresh.routing.AgentRun("codex", "qzvex", self.root / "session.jsonl", start_time=1)
        plan.add(refresh.routing.Placement(run, "birch", refresh.routing.REASON_FOLDER))
        self.marker(["birch"], plan=plan)
        placements = self.root / "placements.json"
        cache = refresh.routing_cache_path()
        for path in (placements, cache):
            path.write_text("main run")

        def resolve(_reg):
            for path in (placements, cache):
                path.write_text("helper run")

        def run_one(reg, name, opts):
            self.assertEqual(opts.routing_plan.runs_for(name), {"codex": [run]})
            return self.run_one(reg, name, opts)

        with refresh.run_lock() as held:
            self.assertTrue(held)
            code, _ = self.main(run_one=run_one, routing_side_effect=resolve)
        self.assertEqual((code, self.called), (0, ["birch"]))
        self.assertEqual(self.routing_calls, 0)
        for path in (placements, cache):
            self.assertEqual(path.read_text(), "main run")

    def test_main_publishes_routing_before_refreshing_the_first_index(self):
        plan = refresh.routing.RoutingPlan(all_present={"codex": {"qzvex"}})

        def run_one(reg, name, opts):
            started = refresh.read_run_marker()["started"]
            snapshot = refresh.routing.read_plan(self.root / ".routing-plan.json", started)
            self.assertEqual(snapshot.all_present, plan.all_present)
            return self.run_one(reg, name, opts)

        code, _ = self.main(run_one=run_one, routing_side_effect=lambda _reg: plan)
        self.assertEqual(code, 0)
        self.assertEqual(self.routing_calls, 1)

    def test_a_later_scheduled_run_does_not_refresh_again_what_an_earlier_helper_did(self):
        self.marker(["birch", "cedar", "dogwood"])
        self.last_run("cedar", 0)       # an earlier helping run refreshed these two
        self.last_run("dogwood", 0)
        with refresh.run_lock():
            code, out = self.main()
        self.assertEqual((code, self.called), (0, ["birch"]))
        self.called.clear()
        self.last_run("birch", 0)
        with refresh.run_lock():
            code, out = self.main()
        self.assertEqual((code, self.called), (0, []))
        self.assertIn("3 indexes left, each refreshed by another run since it started); nothing "
                      "started", out)

    def test_the_long_run_passes_over_an_index_another_run_refreshed_since_it_started(self):
        real = refresh.refreshed_since

        def run_one(reg, name, opts):
            if name == "cedar":
                self.last_run("dogwood", 0)     # a helping run refreshed it meanwhile
            return self.run_one(reg, name, opts)
        with mock.patch.object(refresh, "refreshed_since", real):
            code, out = self.main(run_one=run_one)
        self.assertNotIn("dogwood", self.called)
        self.assertIn("[dogwood] refreshed by another run since this run started; skipped", out)
        code, out = self.main(["--full"], run_one=run_one)
        self.assertIn("dogwood", self.called[4:])

    def test_an_index_moved_into_a_protected_group_mid_run_is_refused_to_an_agent(self):
        from fleetwatch import indexes
        agent = indexes.Caller("delegated", sign="codex")
        self.assertTrue(indexes.is_agent_caller(agent))

        def run_one(reg, name, opts):
            self.reg["indexes"]["dogwood"]["group"] = "ferpa"
            return self.run_one(reg, name, opts)
        code, out = self.main(run_one=run_one, caller=agent)
        self.assertNotIn("dogwood", self.called)
        self.assertIn("[dogwood] refused: its group is protected", out)

    def test_a_group_settings_newly_protect_mid_run_is_refused_to_an_agent(self):
        from fleetwatch import indexes
        cfg = self.root / "config"
        cfg.mkdir()

        def run_one(reg, name, opts):
            (cfg / "settings.toml").write_text('[groups]\nprotected = ["ferpa", "team"]\n')
            return self.run_one(reg, name, opts)
        code, out = self.main(run_one=run_one, caller=indexes.Caller("delegated", sign="codex"))
        self.assertEqual(len(self.called), 1)
        self.assertIn("refused: its group is protected", out)


_AUDIT = {"on": False, "paths": []}


def _audit_hook(event, args):
    if _AUDIT["on"] and event == "os.scandir":
        _AUDIT["paths"].append(Path(os.fsdecode(args[0]) if args and args[0] is not None else "."))


sys.addaudithook(_audit_hook)  # a hook cannot be removed, so it stays off until a test turns it on


@contextlib.contextmanager
def scandir_audit():
    """The folders os.scandir read while the block ran, by audit event, on every Python."""
    _AUDIT["paths"] = []
    _AUDIT["on"] = True
    try:
        yield _AUDIT["paths"]
    finally:
        _AUDIT["on"] = False


def docs_fixture(cls):
    """Borrow the docs-entry fixture of test_docs_entries (a joined session index, two folders of
    notes, TF-IDF builds) onto `cls`."""
    import test_docs_entries as de
    for attr in ("setUp", "join_peer_group", "run_cli", "entry_file", "entry", "join",
                 "as_owner_session", "digest", "opts", "tfidf", "run_all", "search", "add_docs"):
        setattr(cls, attr, getattr(de.DocsEntries, attr))
    return cls


@docs_fixture
class MissingDocsFolder(unittest.TestCase):
    """A docs folder missing as a whole keeps its documents for the hold, says so in the run,
    `index status` and `docs list`, and loses them only once it has been missing that long."""

    def manifest(self):
        from test_docs_entries import NAME
        return json.loads((refresh.ROOT / NAME / "state" / "docs-manifest.json").read_text())

    def status(self):
        from fleetwatch import indexes
        from test_docs_entries import NAME
        reg = indexes.load_registry()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            refresh.cmd_status(dict(reg, indexes={NAME: reg["indexes"][NAME]}), full_reg=reg)
        return out.getvalue()

    def test_a_folder_renamed_away_keeps_its_documents_and_they_return_with_it(self):
        self.join()
        self.add_docs("--include", "**/*.md")
        self.assertEqual(self.run_all()["docs_changed"], 2)
        away = self.notes.with_name("notes-unmounted")
        self.notes.rename(away)
        info = self.run_all()
        self.assertEqual((info["docs_removed"], info["docs_held"]), (0, 2))
        self.assertTrue(self.search("lanterns"))
        self.assertIn("the folder %s is missing (since " % self.notes, self.out)
        self.assertIn("its 2 documents stay in the index until", self.out)
        self.assertIn("its 2 documents stay in the index until", self.status())
        code, out, err = self.run_cli("docs", "list")
        self.assertIn("its 2 documents stay in the index until", out)
        self.assertEqual(len(self.manifest()["_missing"]), 1)
        away.rename(self.notes)
        info = self.run_all()
        self.assertEqual((info["docs_removed"], info["docs_unchanged"], info["docs_held"]), (0, 2, 0))
        self.assertEqual(self.manifest()["_missing"], {})
        self.assertFalse(info["built"])

    def test_a_folder_missing_past_the_hold_loses_its_documents_with_the_reason(self):
        from fleetwatch.memory import doc_corpus
        from test_docs_entries import NAME
        self.join()
        self.add_docs("--include", "**/*.md")
        self.run_all()
        self.notes.rename(self.notes.with_name("notes-unmounted"))
        self.assertEqual(self.run_all()["docs_held"], 2)
        path = refresh.ROOT / NAME / "state" / "docs-manifest.json"
        m = self.manifest()
        m["_missing"] = {k: v - 73 * 3600 for k, v in m["_missing"].items()}
        path.write_text(json.dumps(m))
        info = self.run_all()
        self.assertEqual((info["docs_held"], info["doc_removed_reasons"]),
                         (0, {doc_corpus.REMOVED_MISSING: 2}))
        self.assertFalse(self.search("lanterns"))
        self.assertIn("its documents are not in the index", self.out)

    def test_a_hold_of_zero_removes_at_once(self):
        import dataclasses
        self.join()
        self.add_docs("--include", "**/*.md")
        self.run_all()
        self.notes.rename(self.notes.with_name("notes-unmounted"))
        with mock.patch.object(refresh, "SETTINGS",
                               dataclasses.replace(refresh.SETTINGS, docs_missing_hold_hours=0)):
            info = self.run_all()
        self.assertEqual((info["docs_held"], info["docs_removed"]), (0, 2))

    def test_missing_folder_hold_rechecks_current_document_selection(self):
        import tempfile
        from fleetwatch.memory import doc_corpus
        from test_never_index import PassScanner, write

        for change, reason in (
            ({"include": ["kept/*.md"]}, doc_corpus.REMOVED_GONE),
            ({"exclude": ["attendance-notes"]}, doc_corpus.REMOVED_EXCLUDED),
            ({"allow_names": []}, doc_corpus.REMOVED_NEVER),
            ({}, doc_corpus.REMOVED_NEVER),
        ):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                folder = root / "notes"
                write(folder / "kept" / "one.md")
                write(folder / "attendance-notes" / "two.md")
                corpus, manifest = root / "corpus", root / "manifest.json"
                scanner = PassScanner()
                spec = dict(path=str(folder), include=["**/*.md"], allow_names=["attendance-notes"])
                result = doc_corpus.convert_docs([spec], corpus, manifest, scanner)
                self.assertEqual(len(result["changed"]), 2)
                folder.rename(root / "unmounted")
                self.assertEqual(doc_corpus.convert_docs([spec], corpus, manifest, scanner)["held"], 2)
                stems = doc_corpus.FILE_WORDS if change else (*doc_corpus.FILE_WORDS, "two")
                with mock.patch.object(doc_corpus, "FILE_WORDS", stems):
                    result = doc_corpus.convert_docs([dict(spec, **change)], corpus, manifest, scanner)
                self.assertEqual(result["held"], 1)
                self.assertEqual(result["removed_reasons"], {reason: 1})
                self.assertEqual([p.name for p in corpus.rglob("*.md")], ["one.md"])

    def test_missing_folder_hold_revokes_a_waiver_for_a_links_resolved_name(self):
        import tempfile
        from fleetwatch.memory import doc_corpus
        from test_never_index import PassScanner, write

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            folder = root / "notes"
            target = folder / "attendance-notes" / "one.md"
            write(target)
            (folder / "linked.md").symlink_to(target)
            corpus, manifest = root / "corpus", root / "manifest.json"
            spec = dict(path=str(folder), include=["*.md"], allow_names=["attendance-notes"])
            opts = ([spec], corpus, manifest, PassScanner())
            self.assertEqual(len(doc_corpus.convert_docs(*opts)["changed"]), 1)
            self.assertNotIn("attendance-notes", manifest.read_text())
            folder.rename(root / "unmounted")
            self.assertEqual(doc_corpus.convert_docs(*opts)["held"], 1)
            spec["allow_names"] = []
            result = doc_corpus.convert_docs(*opts)
            self.assertEqual((result["held"], result["removed_reasons"]),
                             (0, {doc_corpus.REMOVED_NEVER: 1}))

    def test_missing_folder_hold_does_not_store_or_match_against_a_redacted_name(self):
        import tempfile
        from fleetwatch.memory import doc_corpus
        from test_never_index import PassScanner, write

        class Scanner(PassScanner):
            def scan_groups(self, groups, triage=None):
                return [([s.replace("qzvex", "[redacted]") for s in group], {}, None)
                        for group in groups]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            folder = root / "notes"
            write(folder / "qzvex.md")
            corpus, manifest = root / "corpus", root / "manifest.json"
            spec = dict(path=str(folder))
            opts = ([spec], corpus, manifest, Scanner())
            self.assertEqual(len(doc_corpus.convert_docs(*opts)["changed"]), 1)
            self.assertNotIn("qzvex", manifest.read_text())
            folder.rename(root / "unmounted")
            self.assertEqual(doc_corpus.convert_docs(*opts)["held"], 1)
            spec["exclude"] = ["qzvex*"]
            result = doc_corpus.convert_docs(*opts)
            self.assertEqual((result["held"], result["removed_reasons"]),
                             (0, {doc_corpus.REMOVED_UNVERIFIED: 1}))

    def test_a_legacy_manifest_learns_selection_when_the_folder_is_available(self):
        import tempfile
        from fleetwatch.memory import doc_corpus
        from test_never_index import PassScanner, write

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            folder, unmounted = root / "notes", root / "unmounted"
            write(folder / "one.md")
            corpus, manifest = root / "corpus", root / "manifest.json"
            args = ([dict(path=str(folder))], corpus, manifest, PassScanner())
            doc_corpus.convert_docs(*args)
            legacy = json.loads(manifest.read_text())
            for entry in legacy["files"].values():
                del entry["selection"]
            manifest.write_text(json.dumps(legacy))
            result = doc_corpus.convert_docs(*args)
            self.assertEqual((result["unchanged"], result["changed"]), (1, []))
            folder.rename(unmounted)
            self.assertEqual(doc_corpus.convert_docs(*args)["held"], 1)
            manifest.write_text(json.dumps(legacy))
            result = doc_corpus.convert_docs(*args)
            self.assertEqual((result["held"], result["removed_reasons"]),
                             (0, {doc_corpus.REMOVED_UNVERIFIED: 1}))


class ShallowDocsWalk(unittest.TestCase):
    """The docs pass of a refresh reads no folder below the depth its include globs reach, so a
    depth-limited entry never enters the vendored trees beneath it."""

    def test_a_depth_limited_entry_never_reads_below_its_globs(self):
        import tempfile
        from fleetwatch.memory import doc_corpus
        from test_never_index import PassScanner, write
        with tempfile.TemporaryDirectory() as t:
            root = Path(t).resolve()
            src = root / "src"
            write(src / "top.md")
            write(src / "plans" / "plan.md")
            for i in range(3):
                write(src / "vendor" / ("pkg%d" % i) / "docs" / "README.md")
            # Count folder reads with the os.scandir audit event rather than by patching os or
            # pathlib internals, whose shapes change between Python versions (3.14's globber).
            spec = {"path": str(src), "include": ["*.md", "*/*.md"], "label": "notes"}
            with scandir_audit() as scanned:
                res = doc_corpus.convert_docs([spec], root / "corpus", root / "state" / "m.json",
                                              PassScanner())
            self.assertEqual(sorted(res["changed"]), ["notes/plans/plan.md", "notes/top.md"])
            depths = {len(p.relative_to(src).parts) for p in scanned if p.is_relative_to(src)}
            self.assertTrue(depths)
            self.assertLessEqual(max(depths), 1, sorted(str(p) for p in scanned))


@docs_fixture
class DeepOk(unittest.TestCase):
    """`docs list` counts files below the include globs' depth when asked; a very large count
    says the depth globs may be deliberate, and an entry with deep_ok stays silent."""

    def vendored(self, n):
        for i in range(n):
            d = self.notes / "vendor" / ("pkg%03d" % (i // 50))
            d.mkdir(parents=True, exist_ok=True)
            (d / ("f%03d.md" % i)).write_text("# F\n")

    def test_a_very_large_count_says_the_depth_globs_may_be_deliberate(self):
        from fleetwatch.memory import doc_corpus
        self.vendored(1200)
        self.join()
        self.add_docs("--include", "*.md")
        code, out, err = self.run_cli("docs", "list")
        self.assertIn("files in subfolders match '*.md' but no include glob reaches them. Include "
                      "globs that stop at a depth are often deliberate", out)
        self.assertIn("--deep-ok", out)
        with mock.patch.object(doc_corpus, "UNCOVERED_LIMIT", 1100):
            code, out, err = self.run_cli("docs", "list")
        self.assertIn("at least 1100 files in subfolders", out)

    def test_deep_ok_silences_the_warning_and_is_listed(self):
        self.vendored(3)
        self.join()
        out = self.add_docs("--include", "*.md")
        self.assertIn("no include glob reaches", out)
        before = self.entry_file().read_text()
        out = self.add_docs("--deep-ok")
        self.assertIn("widened docs entry notes", out)
        self.assertIn("deep_ok", out)
        self.assertNotIn("no include glob reaches", out)
        self.assertIs(self.entry()["docs"][0]["deep_ok"], True)
        for line in before.splitlines():
            self.assertIn(line, self.entry_file().read_text().splitlines())
        code, out, err = self.run_cli("docs", "list")
        self.assertIn("    deep_ok: files below the include globs' depth are left out on purpose", out)
        self.assertNotIn("no include glob reaches", out)
        code, out, err = self.run_cli("docs", "list", "--json")
        row = json.loads(out)["entries"][0]
        self.assertEqual((row["deep_ok"], row["uncovered"]), (True, None))
        self.assertIn("already has deep_ok", self.add_docs("--deep-ok"))

    def test_deep_ok_false_written_by_hand_is_turned_on_in_place(self):
        self.join()
        self.add_docs("--include", "*.md")
        text = self.entry_file().read_text().replace("    - '*.md'\n", "    - '*.md'\n      deep_ok: false  # for now\n")
        self.entry_file().write_text(text)
        self.assertIs(self.entry()["docs"][0]["deep_ok"], False)
        self.add_docs("--deep-ok")
        self.assertIs(self.entry()["docs"][0]["deep_ok"], True)
        self.assertIn("deep_ok: true  # for now", self.entry_file().read_text())

    def test_a_new_entry_can_start_with_deep_ok(self):
        self.join()
        self.add_docs("--include", "*.md", "--deep-ok")
        self.assertIs(self.entry()["docs"][0]["deep_ok"], True)


@docs_fixture
class SmallDocsItems(unittest.TestCase):
    """docs list shows a hand-written allowed name; the owner approves a name a session
    recorded; a negated character class may start with `]`; `index file` on an excluded file
    names the glob, and on an unselected file in an allowed folder says it is not selected."""

    def course_folder(self):
        folder = self.cfg.parent / "instructor-notes"
        folder.mkdir()
        (folder / "slides.md").write_text("# Slides\n\nThe kestrel chart.\n")
        (folder / "outline.txt").write_text("The kestrel outline.\n")
        return folder

    def write_entry(self, docs):
        import yaml
        from test_docs_entries import NAME
        e = self.entry()
        e["docs"] = docs
        self.entry_file().write_text(yaml.safe_dump({"indexes": {NAME: e}}, sort_keys=False))

    def test_docs_list_shows_an_allowed_name_written_as_a_plain_string(self):
        folder = self.course_folder()
        self.join()
        self.write_entry([{"label": "course", "path": str(folder), "include": ["*.md"],
                           "allow_names": ["instructor-notes"]}])
        name = self.entry_file().stem
        code, out, err = self.run_cli("docs", "list", name)
        self.assertIn("    allowed name: instructor-notes (approved by the owner, by hand)", out)
        row = json.loads(self.run_cli("docs", "list", name, "--json")[1])["entries"][0]
        self.assertEqual(row["allow_names"], [{"name": "instructor-notes"}])

    def test_the_owner_approves_a_name_a_session_recorded(self):
        from fleetwatch import indexes
        from fleetwatch.memory import doc_corpus
        import test_index_cli as base
        folder = self.course_folder()
        self.join()
        session = "session Fleet Dev (%s)" % base.SID
        self.write_entry([{"label": "course", "path": str(folder), "include": ["*.md"],
                           "allow_names": [{"name": "instructor-notes", "approved_by": session}]}])
        text = self.entry_file().read_text().replace("    privacy:", "    # kept note\n    privacy:")
        self.entry_file().write_text(text)
        self.as_owner_session()
        code, out, err = self.run_cli("docs", "add", self.entry_file().stem, "--docs", str(folder),
                                      "--allow-name", "instructor-notes")
        self.assertEqual(code, 3)       # a session still cannot approve one
        self.who = indexes.Caller("owner")
        code, out, err = self.run_cli("docs", "add", self.entry_file().stem, "--docs", str(folder),
                                      "--allow-name", "instructor-notes")
        self.assertEqual(code, 0, err)
        self.assertIn("the owner's approval of allowed name instructor-notes, replacing the one "
                      "recorded by %s" % session, out)
        items = self.entry()["docs"][0]["allow_names"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["approved_by"], doc_corpus.OWNER_APPROVER)
        self.assertIn("    # kept note", self.entry_file().read_text().splitlines())
        self.assertEqual(doc_corpus.allowed_names(self.entry()["docs"][0]), {"instructor-notes"})
        code, out, err = self.run_cli("docs", "add", self.entry_file().stem, "--docs", str(folder),
                                      "--allow-name", "instructor-notes")
        self.assertIn("already has the allowed name 'instructor-notes'", out)

    def test_index_file_on_an_unselected_file_in_an_allowed_folder_is_not_selected(self):
        from fleetwatch.memory import doc_corpus
        from test_never_index import PassScanner
        folder = self.course_folder()
        spec = {"label": "course", "path": str(folder), "include": ["*.md"],
                "allow_names": [{"name": "instructor-notes", "approved_by": doc_corpus.OWNER_APPROVER}]}
        root = self.cfg.parent
        with self.assertRaises(doc_corpus.NotSelected) as cm:
            doc_corpus.convert_docs([spec], root / "c", root / "m.json", PassScanner(),
                                    only=str(folder / "outline.txt"))
        self.assertIs(type(cm.exception), doc_corpus.NotSelected)
        with self.assertRaises(doc_corpus.NeverIndexed):
            doc_corpus.convert_docs([dict(spec, allow_names=[])], root / "c", root / "m.json",
                                    PassScanner(), only=str(folder / "outline.txt"))

    def test_index_file_on_an_excluded_file_names_the_glob(self):
        from test_docs_entries import NAME
        (self.notes / "draft-a.md").write_text("# Draft\n\nThe quillfern draft.\n")
        self.join()
        self.add_docs("--include", "**/*.md", "--exclude", "sub", "--exclude", "draft*")
        code, out, err = self.run_cli("file", str(self.notes / "draft-a.md"), "--index", NAME)
        self.assertIsInstance(code, str)       # sys.exit with the message
        self.assertIn("is left out by the exclude glob 'draft*' of docs entry notes", code)
        self.assertNotIn("docs add", code)

    def test_a_negated_class_may_start_with_a_closing_bracket(self):
        import re
        from fleetwatch.memory import doc_corpus
        rx = re.compile(doc_corpus.glob_part_regex("[!]a]x") + r"\Z")
        self.assertTrue(rx.match("bx"))
        for name in ("]x", "ax", "/x"):
            self.assertFalse(rx.match(name), name)
        rx = re.compile(doc_corpus.glob_part_regex("[]a]x") + r"\Z")
        self.assertTrue(rx.match("]x") and rx.match("ax"))
        self.assertFalse(rx.match("bx"))
        self.assertTrue(doc_corpus.glob_regex("notes/[!]]*.md").match("notes/plan.md"))
        self.assertFalse(doc_corpus.glob_regex("notes/[!]]*.md").match("notes/]plan.md"))


if __name__ == "__main__":
    unittest.main()
