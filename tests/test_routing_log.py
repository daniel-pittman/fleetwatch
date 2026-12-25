"""Tests for refresh routing logs, refresh_run.json routing timing, and routing cache fast paths."""
import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")

from fleetwatch import indexes, launch, settings
from fleetwatch.memory import antigravity_parse, codex_parse, refresh, routing
from test_routing import CODEX_1, SID_A, SID_B, write_claude_transcript, write_codex_rollout
from tests import no_system_policy  # noqa: F401  (never this machine's real lock)


def _varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pb_bytes(field_no, data):
    return _varint((field_no << 3) | 2) + _varint(len(data)) + data


def _pb_varint(field_no, val):
    return _varint((field_no << 3) | 0) + _varint(val)


def _write_agy_db(path, cwd_uri, ts_sec):
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, step_payload BLOB)")
    conn.execute("CREATE TABLE trajectory_metadata_blob (data BLOB)")
    meta = b""
    if cwd_uri:
        meta += _pb_bytes(1, _pb_bytes(1, cwd_uri.encode("utf-8")))
    meta += _pb_bytes(2, _pb_varint(1, ts_sec))
    conn.execute("INSERT INTO trajectory_metadata_blob (data) VALUES (?)", (meta,))
    step_meta = _pb_bytes(1, _pb_varint(1, ts_sec))
    step_payload = _pb_varint(1, 14) + _pb_bytes(5, step_meta)
    conn.execute("INSERT INTO steps (idx, step_type, step_payload) VALUES (0, 14, ?)", (step_payload,))
    conn.commit()
    conn.close()


class RefreshRoutingLoggingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.saved_env = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(self.saved_env)))
        for var, sub in (("FLEETWATCH_CONFIG_DIR", "config"),
                         ("XDG_STATE_HOME", "state"),
                         ("XDG_DATA_HOME", "data")):
            (self.base / sub).mkdir()
            os.environ[var] = str(self.base / sub)
        os.environ["FLEETWATCH_LAUNCH_LEDGER"] = str(self.base / "state" / "launches.jsonl")
        os.environ["FLEETWATCH_NO_MIGRATE"] = "1"
        os.environ.pop("FLEETWATCH_DEMO", None)

        self.repo_a = self.base / "repos" / "alpha"
        self.repo_b = self.base / "repos" / "beta"
        self.repo_a.mkdir(parents=True)
        self.repo_b.mkdir(parents=True)
        self.proj_a = self.base / "projects" / "-alpha"
        self.proj_b = self.base / "projects" / "-beta"
        write_claude_transcript(self.proj_a, SID_A, cwd=self.repo_a)
        write_claude_transcript(self.proj_b, SID_B, cwd=self.repo_b)
        self.codex_dir = self.base / "codex"
        self.codex_dir.mkdir()
        write_codex_rollout(self.codex_dir, CODEX_1, self.repo_a, ts="2026-04-01T10:05:00.000Z")

        self.addCleanup(refresh.configure, refresh.SETTINGS)
        refresh.configure(settings.indexer(raw={
            "paths": {"data_dir": str(self.base / "data"), "projects_dir": str(self.base / "projects")},
            "routing": {"sources": {"codex": str(self.codex_dir), "antigravity": []}},
        }, cfg_dir=self.base / "config"))
        self.enterContext(mock.patch.object(indexes, "calling_session", return_value=None))
        self.enterContext(mock.patch.object(indexes, "classify_caller",
                                            return_value=indexes.Caller("owner")))
        self.reg = {
            "defaults": {},
            "groups": {"work": {"readers": ["work"]}},
            "indexes": {
                "alpha": {
                    "group": "work",
                    "owner_session": "Alpha",
                    "owner_session_id": SID_A,
                    "transcripts": {"project_dir": [str(self.proj_a)], "sessions": [SID_A]},
                },
                "beta": {
                    "group": "work",
                    "owner_session": "Beta",
                    "owner_session_id": SID_B,
                    "transcripts": {"project_dir": [str(self.proj_b)], "sessions": [SID_B]},
                },
            },
        }

    def _run_refresh(self, resolve_hook=None, argv=()):
        out = io.StringIO()
        real_resolve = refresh.resolve_routing

        def wrapped_resolve(reg, *a, **kw):
            if resolve_hook is not None:
                resolve_hook()
            return real_resolve(reg, *a, **kw)

        def fake_run_one(_reg, name, _opts):
            state = refresh.ROOT / name / "state"
            state.mkdir(parents=True, exist_ok=True)
            (state / "last_run.json").write_text(json.dumps(dict(ok=True, finished=refresh.now_iso())))
            return True

        with mock.patch.object(refresh, "load_registry", return_value=self.reg), \
                mock.patch.object(refresh, "run_one", fake_run_one), \
                mock.patch.object(refresh, "record_streak"), \
                mock.patch.object(refresh, "resolve_routing", wrapped_resolve), \
                contextlib.redirect_stdout(out), \
                self.assertRaises(SystemExit) as cm:
            refresh._main(list(argv))
        self.assertEqual(cm.exception.code, 0)
        return out.getvalue()

    def test_refresh_logs_routing_start_per_index_end_and_records_marker_before_routing(self):
        marker_during_routing = []
        marker_path = refresh.ROOT / "logs" / "refresh_run.json"

        def check_marker():
            self.assertTrue(marker_path.exists(), "refresh_run.json must exist before routing runs")
            marker_during_routing.append(json.loads(marker_path.read_text()))

        out1 = self._run_refresh(resolve_hook=check_marker)
        self.assertEqual(len(marker_during_routing), 1)
        self.assertIsNone(marker_during_routing[0]["ended"])

        lines = out1.splitlines()
        run_started_idx = next(i for i, ln in enumerate(lines) if ln.startswith("=== run started "))
        rt_started_idx = next(i for i, ln in enumerate(lines) if ln.startswith("[routing] started "))
        alpha_idx = next(i for i, ln in enumerate(lines) if ln.startswith("[alpha] routing: "))
        beta_idx = next(i for i, ln in enumerate(lines) if ln.startswith("[beta] routing: "))
        rt_finished_idx = next(i for i, ln in enumerate(lines) if ln.startswith("[routing] finished "))
        run_finished_idx = next(i for i, ln in enumerate(lines) if ln.startswith("=== run finished "))

        self.assertLess(run_started_idx, rt_started_idx)
        self.assertLess(rt_started_idx, alpha_idx)
        self.assertLess(rt_started_idx, beta_idx)
        self.assertLess(alpha_idx, rt_finished_idx)
        self.assertLess(beta_idx, rt_finished_idx)
        self.assertLess(rt_finished_idx, run_finished_idx)

        self.assertIn("[alpha] routing: 1 sessions in ", lines[alpha_idx])
        self.assertIn("[beta] routing: 0 sessions in ", lines[beta_idx])
        self.assertRegex(lines[rt_finished_idx],
                         r"^\[routing\] finished .+: 1 sessions in \d+\.\d+s \(cache hits 0, misses 1, unplaced 0\)$")
        self.assertRegex(lines[run_finished_idx], r"\(total \d+\.\d+s, routing \d+\.\d+s\)$")

        final = json.loads(marker_path.read_text())
        self.assertIn("routing_s", final)
        self.assertIsInstance(final["routing_s"], (int, float))
        self.assertGreaterEqual(final["routing_s"], 0.0)
        self.assertGreaterEqual(final["ended"], final["started"])

        # Second run with no new sessions hits the metadata cache.
        out2 = self._run_refresh()
        rt_done2 = next(ln for ln in out2.splitlines() if ln.startswith("[routing] finished "))
        self.assertRegex(rt_done2,
                         r"^\[routing\] finished .+: 1 sessions in \d+\.\d+s \(cache hits 1, misses 0, unplaced 0\)$")

    def test_single_index_refresh_logs_routing_only_for_refreshed_index(self):
        repo_p = self.base / "repos" / "protected"
        repo_p.mkdir(parents=True)
        proj_p = self.base / "projects" / "-protected"
        sid_p = "33333333-3333-4333-8333-333333333333"
        write_claude_transcript(proj_p, sid_p, cwd=repo_p)
        self.reg["groups"]["ferpa"] = {"readers": []}
        self.reg["indexes"]["secret-course"] = {
            "group": "ferpa",
            "owner_session": "Secret",
            "owner_session_id": sid_p,
            "transcripts": {"project_dir": [str(proj_p)], "sessions": [sid_p]},
        }
        out = self._run_refresh(argv=["--index", "alpha"])
        self.assertIn("[alpha] routing: 1 sessions in ", out)
        self.assertNotIn("beta", out)
        self.assertNotIn("secret-course", out)

    def test_single_index_refresh_routing_total_counts_only_indexes_in_run(self):
        write_codex_rollout(self.codex_dir, "019a0000-0000-7000-8000-000000000002",
                            self.repo_b, ts="2026-04-01T10:10:00.000Z")
        out_alpha = self._run_refresh(argv=["--index", "alpha"])
        rt_alpha = next(ln for ln in out_alpha.splitlines() if ln.startswith("[routing] finished "))
        self.assertRegex(rt_alpha, r"^\[routing\] finished .+: 1 sessions in ")

        out_all = self._run_refresh()
        rt_all = next(ln for ln in out_all.splitlines() if ln.startswith("[routing] finished "))
        self.assertRegex(rt_all, r"^\[routing\] finished .+: 2 sessions in ")

    def test_routing_failure_closes_run_marker_with_error(self):
        refresh.configure(settings.indexer(raw={
            "paths": {"data_dir": str(self.base / "data"), "projects_dir": str(self.base / "projects")},
            "routing": {
                "catch_all": "alpha",
                "sources": {"codex": str(self.codex_dir), "antigravity": []},
            },
        }, cfg_dir=self.base / "config"))
        marker_path = refresh.ROOT / "logs" / "refresh_run.json"
        out = io.StringIO()
        with mock.patch.object(refresh, "load_registry", return_value=self.reg), \
                contextlib.redirect_stdout(out), \
                self.assertRaises(routing.RoutingError) as cm:
            refresh._main([])
        self.assertTrue(marker_path.exists())
        marker = json.loads(marker_path.read_text())
        self.assertIsNotNone(marker["ended"])
        self.assertGreaterEqual(marker["ended"], marker["started"])
        self.assertEqual(marker["finished"], [])
        self.assertIn(str(cm.exception), marker.get("error", ""))


class RoutingFastPathTests(unittest.TestCase):
    def test_warm_run_skips_opening_antigravity_dbs_and_caches_unroutable_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = base / "repo"
            repo.mkdir()
            agy_dir = base / "agy"
            agy_dir.mkdir()
            _write_agy_db(agy_dir / "11111111-0000-4000-8000-000000000001.db",
                          f"file://{repo}", 1775037900)
            _write_agy_db(agy_dir / "11111111-0000-4000-8000-000000000002.db",
                          f"file://{repo}", 1775037910)
            _write_agy_db(agy_dir / "11111111-0000-4000-8000-000000000003.db",
                          "", 1775037920)
            cfg = settings.indexer(raw={
                "routing": {"sources": {"codex": [], "antigravity": str(agy_dir)}},
            }, cfg_dir=base / "cfg")
            cache = base / ".routing-cache.json"
            placements = base / "placements.json"
            reg = {"groups": {}, "indexes": {}}
            sources = {"antigravity": antigravity_parse.AntigravitySource}

            plan1 = routing.resolve_all(reg, cfg, sources, ledger=[],
                                        cache_path=cache, placement_path=placements)
            self.assertEqual(len(plan1.placements), 2)
            self.assertEqual((plan1.cache_hits, plan1.cache_misses), (0, 3))

            with mock.patch.object(antigravity_parse, "open_conversation",
                                   side_effect=AssertionError("warm run opened db")), \
                    mock.patch.object(antigravity_parse, "created",
                                      side_effect=AssertionError("warm run called created()")):
                plan2 = routing.resolve_all(reg, cfg, sources, ledger=[],
                                            cache_path=cache, placement_path=placements)
            self.assertEqual(len(plan2.placements), 2)
            self.assertEqual((plan2.cache_hits, plan2.cache_misses), (3, 0))

    def test_discover_runs_does_not_cache_transient_read_errors_and_retries_next_refresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = base / "repo"
            repo.mkdir()
            agy_dir = base / "agy"
            agy_dir.mkdir()
            db_path = agy_dir / "22222222-0000-4000-8000-000000000001.db"
            _write_agy_db(db_path, f"file://{repo}", 1775037900)

            codex_dir = base / "codex"
            codex_dir.mkdir()
            write_codex_rollout(codex_dir, CODEX_1, repo, ts="2026-04-01T10:05:00.000Z")

            cfg = settings.indexer(raw={
                "routing": {"sources": {"codex": str(codex_dir), "antigravity": str(agy_dir)}},
            }, cfg_dir=base / "cfg")

            # Antigravity transient errors: OSError, sqlite3.Error, ShapeError.
            agy_errors = (
                ("oserror", OSError("temporary I/O error")),
                ("sqlite", sqlite3.OperationalError("database is locked")),
                ("shape", antigravity_parse.ShapeError("missing tables", "steps table absent")),
            )
            for label, err in agy_errors:
                with self.subTest(provider="antigravity", error=label):
                    cache = base / f"cache-agy-{label}.json"
                    sources = {"antigravity": antigravity_parse.AntigravitySource}
                    with mock.patch.object(antigravity_parse, "open_conversation", side_effect=err):
                        runs1, _present1, unrd1 = routing.discover_runs(sources, cfg, cache_path=cache)
                    self.assertEqual(runs1, [])
                    self.assertIn("22222222-0000-4000-8000-000000000001", unrd1["antigravity"])
                    # Next refresh with the exact same file signature retries and succeeds.
                    runs2, _present2, unrd2 = routing.discover_runs(sources, cfg, cache_path=cache)
                    self.assertEqual(len(runs2), 1)
                    self.assertEqual(runs2[0].session_id, "22222222-0000-4000-8000-000000000001")
                    self.assertEqual(unrd2["antigravity"], set())

            # Codex transient errors: OSError, ZstdError.
            codex_errors = (
                ("oserror", OSError("temporary I/O error")),
                ("zstd", codex_parse.ZstdError("zstd interrupted")),
            )
            for label, err in codex_errors:
                with self.subTest(provider="codex", error=label):
                    cache = base / f"cache-codex-{label}.json"
                    sources = {"codex": codex_parse.CodexSource}
                    with mock.patch.object(codex_parse, "Rollout", side_effect=err):
                        runs1, _present1, unrd1 = routing.discover_runs(sources, cfg, cache_path=cache)
                    self.assertEqual(runs1, [])
                    self.assertIn(CODEX_1, unrd1["codex"])
                    runs2, _present2, unrd2 = routing.discover_runs(sources, cfg, cache_path=cache)
                    self.assertEqual(len(runs2), 1)
                    self.assertEqual(runs2[0].session_id, CODEX_1)
                    self.assertEqual(unrd2["codex"], set())

    def test_ledger_scan_checks_time_window_before_path_normalization(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = base / "repo"
            repo.mkdir()
            pdir = base / "proj"
            write_claude_transcript(pdir, SID_A, cwd=repo)
            reg = {
                "groups": {"work": {"readers": ["work"]}},
                "indexes": {
                    "alpha": {
                        "group": "work",
                        "owner_session": "Alpha",
                        "owner_session_id": SID_A,
                        "transcripts": {"project_dir": [str(pdir)], "sessions": [SID_A]},
                    }
                },
            }
            ledger_path = base / "launches.jsonl"
            for i in range(60):
                launch.append_entry({
                    "session_id": SID_A,
                    "tool": "codex",
                    "cwd": str(base / f"dir-{i}"),
                    "session_cwd": str(base / f"sess-{i}"),
                    "ts": "2026-01-01T00:00:00Z",
                }, str(ledger_path))
            runs = [
                routing.AgentRun("codex", f"01a1fbfa-0000-7000-8000-{i:012x}",
                                 base / f"r{i}.jsonl", str(base / f"run-{i}"), 1775037900.0 + i)
                for i in range(25)
            ]
            cfg = settings.indexer(raw={"routing": {"sources": {"codex": [], "antigravity": []}}},
                                   cfg_dir=base / "cfg")
            with mock.patch.object(routing, "norm_folder", wraps=routing.norm_folder) as spy:
                routing.resolve_all(reg, cfg, {"codex": codex_parse.CodexSource},
                                    ledger_path=str(ledger_path), runs=runs)
            # Without the timestamp-first check + memoization, 25 runs x 60 ledger entries x 6 calls > 9000.
            self.assertLess(spy.call_count, 200)


if __name__ == "__main__":
    unittest.main()
