"""A build embeds only text it has no vector for, takes the rest from the database it replaces, and
ends with the same index a build from nothing makes."""
import contextlib
import importlib.util
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")

from fleetwatch.search import cli, engine, vector_reuse  # noqa: E402
from fleetwatch.search.errors import EmbedderUnavailable  # noqa: E402
from test_search_library import GARDEN, make_index  # noqa: E402

FAKE = Path(__file__).resolve().parent / "fixtures" / "fake_encoder"


def fake_module():
    spec = importlib.util.spec_from_file_location("sentence_transformers", FAKE / "sentence_transformers.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@unittest.skipIf(engine.np is None, "numpy is not installed")
class EncoderCase(unittest.TestCase):
    """An index whose windows a stand-in model embeds, in process unless a test says otherwise."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.base = Path(t.name).resolve()
        self.log = self.base / "encoded.jsonl"
        for p in (mock.patch.dict(sys.modules, {"sentence_transformers": fake_module()}),
                  mock.patch.dict(engine._MODEL_CACHE, clear=True),
                  mock.patch.dict(os.environ, {"HF_HUB_OFFLINE": "1", "FAKE_ENCODER_LOG": str(self.log)})):
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop(engine.EMBED_AFRESH_ENV, None)
        self.d = self.make("garden", GARDEN)
        self.notes = self.d / "corpus" / "notes"

    def make(self, name, files, **similarity):
        d = make_index(self.base, name, files)
        cfg = engine.yaml.safe_load((d / "search_config.yaml").read_text())
        cfg["similarity"].update(dict(backend="sentence-transformers", model="stand-in"), **similarity)
        (d / "search_config.yaml").write_text(engine.yaml.safe_dump(cfg))
        return d

    def configure(self, **similarity):
        path = self.d / "search_config.yaml"
        cfg = engine.yaml.safe_load(path.read_text())
        cfg["similarity"].update(similarity)
        path.write_text(engine.yaml.safe_dump(cfg))

    def build(self, afresh=False):
        """Build the garden index; returns (report, the texts given to the model)."""
        self.log.unlink(missing_ok=True)
        with mock.patch.dict(os.environ, {engine.EMBED_AFRESH_ENV: "1"} if afresh else {}):
            rep = engine.Index(self.d).build()
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        return rep, [t for ln in lines for t in json.loads(ln)["texts"]]

    @property
    def db(self):
        return self.d / "index" / "garden.sqlite"

    def rows(self, sql):
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            return con.execute(sql).fetchall()

    def change(self, *statements):
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            for sql, args in statements:
                con.execute(sql, args)
            con.commit()

    def content(self):
        """What a search reads: every chunk and every window's vector, in order."""
        chunks = self.rows("SELECT * FROM chunks ORDER BY id")
        vectors = self.rows("SELECT chunk_id, window, val FROM vectors ORDER BY chunk_id, window")
        return chunks, [v[:2] for v in vectors], [engine.np.frombuffer(v[2], dtype="float32") for v in vectors]

    def assert_same_as_afresh(self):
        chunks, windows, vectors = self.content()
        hits = [self.hits(q) for q in ("lantern battery", "winter bees")]
        rep, _ = self.build(afresh=True)
        self.assertEqual(rep["reused"], 0)
        fresh_chunks, fresh_windows, fresh_vectors = self.content()
        self.assertEqual((chunks, windows), (fresh_chunks, fresh_windows))
        self.assertLess(float(engine.np.abs(engine.np.array(vectors) - engine.np.array(fresh_vectors)).max()), 1e-6)
        for before, after in zip(hits, [self.hits(q) for q in ("lantern battery", "winter bees")]):
            self.assertEqual([p for p, _ in before], [p for p, _ in after])
            for (_, a), (_, b) in zip(before, after):
                self.assertAlmostEqual(a, b, places=5)

    def hits(self, query):
        res = engine.Index(self.d).search(query, engine.SearchOptions(similar=True, no_rerank=True))
        self.assertTrue(res.results)
        return [(r["path"], s) for r, s in res.results]


class Reuse(EncoderCase):
    def test_only_the_changed_files_windows_are_embedded(self):
        rep, texts = self.build()
        self.assertEqual((rep["reused"], rep["embedded"], len(texts)), (0, len(GARDEN), len(GARDEN)))
        (self.notes / "bees.md").write_text("# Bee hotel\n\nThe bee hotel now faces the orchard wall.")
        rep, texts = self.build()
        self.assertEqual(texts, ["Bee hotel\nThe bee hotel now faces the orchard wall."])
        self.assertEqual((rep["reused"], rep["embedded"]), (len(GARDEN) - 1, 1))
        self.assert_same_as_afresh()

    def test_an_unchanged_corpus_loads_no_model(self):
        self.build()
        with mock.patch.object(engine, "encode_texts") as encode:
            self.assertEqual(engine.Index(self.d).build()["reused"], len(GARDEN))
        encode.assert_not_called()
        self.assert_same_as_afresh()

    def test_the_build_says_how_many_windows_it_reused(self):
        self.build()
        (self.notes / "new.md").write_text("# Trellis\n\nThe trellis leans on the south fence.")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.cmd_build(engine.Index(self.d), None)
        line = next(ln for ln in out.getvalue().splitlines() if ln.startswith("Indexed"))
        self.assertIn("5 windows reused, 1 embedded", line)

    def test_nothing_of_a_removed_or_redacted_text_reaches_the_new_file(self):
        secret = "The spare key hangs behind the zanzibar plate, under the third hook."
        (self.notes / "gone.md").write_text("# Spare\n\n" + secret)
        (self.notes / "kept.md").write_text("# Shed\n\n%s The shed door sticks." % secret)
        self.build()
        gone = []
        for text, val in self.rows("SELECT c.text, v.val FROM chunks c JOIN vectors v ON v.chunk_id = c.id"
                                   " WHERE c.text LIKE '%zanzibar%'"):
            gone += [vector_reuse.text_key(text), val]
        data = self.db.read_bytes()
        self.assertEqual(len(gone), 4)
        self.assertTrue(all(g in data for g in gone) and b"zanzibar" in data)
        (self.notes / "gone.md").unlink()
        (self.notes / "kept.md").write_text("# Shed\n\n[redacted] The shed door sticks.")
        rep, _ = self.build()
        self.assertEqual(rep["reused"], len(GARDEN))
        data = self.db.read_bytes()
        self.assertFalse(any(g in data for g in gone))
        self.assertNotIn(b"zanzibar", data)
        self.assertEqual(self.rows("PRAGMA freelist_count"), [(0,)])

    def test_the_same_text_in_several_places_is_embedded_once_and_kept_for_each(self):
        for name in ("one.md", "two.md"):
            (self.notes / name).write_text("# Gutter\n\nClear the gutter before the first frost.")
        rep, texts = self.build()
        self.assertEqual(sum("gutter" in t for t in texts), 1)
        self.assertEqual(rep["windows"], len(GARDEN) + 2)
        self.assertEqual(self.rows("SELECT count(*) FROM vectors"), [(len(GARDEN) + 2,)])
        (self.notes / "one.md").unlink()        # the copy the key's row names
        rep, texts = self.build()
        self.assertEqual((texts, rep["reused"]), ([], len(GARDEN) + 1))
        self.assert_same_as_afresh()

    def test_a_long_text_with_repeated_windows_keeps_every_window(self):
        long = "The path lamp flickers twice at dusk and then burns steadily until dawn. " * 60
        (self.notes / "long.md").write_text("# Lamp\n\n" + long)
        self.build()
        (self.notes / "long.md").write_text("# Lamp\n\n" + long + "\n\nA last remark about the switch.")
        rep, texts = self.build()
        self.assertGreater(rep["multi"], 0)
        self.assertGreater(rep["windows"], len(texts) + len(GARDEN))
        self.assert_same_as_afresh()

    def test_full_embeds_every_window_again(self):
        self.build()
        rep, texts = self.build(afresh=True)
        self.assertEqual((rep["reused"], len(texts)), (0, len(GARDEN)))


class UnsafeSource(EncoderCase):
    """A previous database that is not safe to read costs embedding time, never the build."""

    def assert_embeds(self, expected=len(GARDEN)):
        rep, texts = self.build()
        self.assertEqual((rep["embedded"], len(texts)), (expected, expected))
        self.assertEqual(rep["reused"], len(GARDEN) - expected)
        self.assert_same_as_afresh()

    def test_another_model_name(self):
        self.build()
        self.configure(model="another-stand-in")
        self.assert_embeds()

    def test_another_window_size_or_overlap(self):
        long = " ".join("Stake %d stands by the row of beans and carries a tag." % i for i in range(60))
        (self.notes / "bees.md").write_text("# Stakes\n\n" + long)
        for change in ({"window_chars": 700}, {"window_overlap": 100}):
            with self.subTest(change=change):
                self.build()
                self.configure(**change)
                rep, texts = self.build()
                self.assertTrue(texts and all("Stake" in t for t in texts))
                self.assert_same_as_afresh()

    def test_another_index_version_or_backend(self):
        for key, value in (("version", "2"), ("backend", "tfidf"), ("model", "x"), ("dim", "no number")):
            with self.subTest(key=key):
                self.build()
                self.change(("UPDATE meta SET value = ? WHERE key = ?", (value, key)))
                self.assert_embeds()

    def test_a_missing_meta_value(self):
        for key in ("version", "backend", "model", "dim"):
            with self.subTest(key=key):
                self.build()
                self.change(("DELETE FROM meta WHERE key = ?", (key,)))
                self.assert_embeds()

    def test_a_database_an_earlier_release_wrote(self):
        self.build()
        self.change(("DROP TABLE vector_keys", ()))
        # What an earlier release reads of a database is all still there without the keys.
        self.assertTrue(self.hits("lantern battery"))
        self.assert_embeds()

    def test_a_truncated_or_overwritten_file(self):
        self.build()
        whole = self.db.read_bytes()
        cases = {"empty": b"", "half": whole[:len(whole) // 2], "header only": whole[:4096],
                 "not a database": b"not a database " * 900,
                 "holes": whole[:4096] + b"\0" * (len(whole) - 4096)}
        for name, data in cases.items():
            with self.subTest(case=name):
                self.db.write_bytes(data)
                self.assert_embeds()

    def test_a_locked_file(self):
        self.build()
        with contextlib.closing(sqlite3.connect(self.db, isolation_level=None)) as con:
            con.execute("BEGIN EXCLUSIVE")
            rep, texts = self.build()
        self.assertEqual((rep["reused"], len(texts)), (0, len(GARDEN)))

    def test_one_bad_vector_is_embedded_and_the_others_are_kept(self):
        np = engine.np
        nan, inf = np.ones(16, dtype="float32"), np.ones(16, dtype="float32")
        nan[3], inf[3] = np.nan, np.inf
        for name, val in (("short", b"\0" * 60), ("long", b"\0" * 68), ("nan", nan.tobytes()),
                          ("infinite", inf.tobytes()), ("null", None), ("text", "x" * 64)):
            with self.subTest(vector=name):
                self.build()
                self.change(("UPDATE vectors SET val = ? WHERE chunk_id = 2", (val,)))
                self.assert_embeds(1)

    def test_a_key_whose_vector_is_gone(self):
        self.build()
        self.change(("DELETE FROM vectors WHERE chunk_id = 2", ()))
        self.assert_embeds(1)

    def test_a_model_that_now_gives_another_length_replaces_every_vector(self):
        self.build()
        (self.notes / "new.md").write_text("# Trellis\n\nThe trellis leans on the south fence.")
        with mock.patch.dict(os.environ, {"FAKE_ENCODER_DIM": "24"}):
            rep, texts = self.build()
            self.assertEqual((rep["reused"], rep["embedded"], len(texts)), (0, len(GARDEN) + 1, len(GARDEN) + 1))
            self.assertEqual(self.rows("SELECT DISTINCT length(val) FROM vectors"), [(96,)])
            self.assert_same_as_afresh()


class Embedders(EncoderCase):
    def borrow(self):
        """Hide the model from this process, leaving another interpreter that can import it."""
        for p in (mock.patch.dict(sys.modules, {"sentence_transformers": None}),
                  mock.patch.dict(os.environ, {"PYTHONPATH": str(FAKE)})):
            p.start()
            self.addCleanup(p.stop)
        self.configure(embedding_pythons=[sys.executable])

    def test_another_interpreter_embeds_only_what_is_new(self):
        self.build()
        mine = self.content()
        self.borrow()
        rep, texts = self.build()
        self.assertEqual((rep["reused"], texts), (len(GARDEN), []))
        (self.notes / "new.md").write_text("# Trellis\n\nThe trellis leans on the south fence.")
        with mock.patch.object(engine, "ENCODE_SLICE", 2):
            rep, texts = self.build()
            self.assertEqual((rep["reused"], len(texts)), (len(GARDEN), 1))
            self.assertNotIn(json.loads(self.log.read_text().splitlines()[0])["pid"], (os.getpid(),))
            (self.notes / "new.md").unlink()
            rep, texts = self.build(afresh=True)
        self.assertEqual(len(texts), len(GARDEN))
        theirs = self.content()
        self.assertEqual(mine[:2], theirs[:2])
        self.assertTrue(engine.np.allclose(mine[2], theirs[2], atol=1e-6))

    def test_without_numpy_or_an_embedder_the_build_refuses_and_the_old_index_stays(self):
        self.build()
        before = self.db.read_bytes()
        with mock.patch.object(engine, "np", None), self.assertRaises(EmbedderUnavailable):
            self.build()
        with mock.patch.dict(sys.modules, {"sentence_transformers": None}), \
                self.assertRaises(EmbedderUnavailable):
            self.build()
        self.assertEqual(self.db.read_bytes(), before)

    def test_keyword_vectors_are_never_stored_under_a_key(self):
        self.build()
        self.configure(backend="tfidf")
        rep, texts = self.build()
        self.assertEqual((rep["reused"], rep["embedded"], texts), (0, 0, []))
        self.assertEqual(self.rows("SELECT count(*) FROM vector_keys"), [(0,)])
        self.configure(backend="sentence-transformers")
        rep, texts = self.build()
        self.assertEqual((rep["reused"], len(texts)), (0, len(GARDEN)))


if __name__ == "__main__":
    unittest.main()
