"""Merged search keeps the index read guard ahead of every index open."""
import contextlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import yaml

from fleetwatch import indexes, policy, search_cmd, settings
from fleetwatch.memory import refresh, session_search
from fleetwatch.search import engine


SID = "aa11bb22-0000-4000-8000-000000000001"
ENTRIES = {
    "mine": {"kind": "session", "group": "home", "owner_session": "Alex", "owner_session_id": SID,
             "transcripts": {"sessions": [SID]}},
    "shared": {"kind": "plain", "group": "shared"},
    "private": {"kind": "plain", "group": "private"},
    "protected": {"kind": "plain", "group": "sealed"},
    "enforced": {"kind": "plain", "group": "boundary"},
}
GROUPS = {"home": {"readers": ["home"]}, "shared": {"readers": ["*"]},
          "private": {"readers": ["private"]}, "sealed": {"readers": ["*"]},
          "boundary": {"readers": ["*"]}}


class AllSearch(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.root),
                                                    "FLEETWATCH_NO_MIGRATE": "1"}))
        cfg, data = self.root / "config", self.root / "data"
        raw = {"paths": {"data_dir": str(data)}, "groups": {"protected": ["sealed"]},
               "scanner": {"rule_packs": []}}
        old = refresh.SETTINGS
        self.addCleanup(refresh.configure, old)
        refresh.configure(settings.indexer(raw=raw, cfg_dir=cfg))
        reg_dir = cfg / "indexes"
        reg_dir.mkdir(parents=True)
        (reg_dir / "registry.yaml").write_text(yaml.safe_dump({"groups": GROUPS,
                                                                 "indexes": ENTRIES}))
        self.reg = indexes.load_registry()
        self.enterContext(mock.patch.object(indexes, "load_registry", return_value=self.reg))
        self.enterContext(mock.patch.object(indexes, "is_enforced",
                                           side_effect=lambda name, group: name == "enforced"))
        rules = policy.Policy(True, frozenset({"boundary"}),
                              {"boundary": {"readers": ["*"], "extra_readers": {}}})
        self.enterContext(mock.patch.object(policy, "load", return_value=rules))
        self.enterContext(mock.patch.object(indexes.presence, "available", return_value=(True, "")))
        self.enterContext(mock.patch.object(indexes.presence, "require",
                                           side_effect=AssertionError("presence prompt")))
        self.cap = self.enterContext(mock.patch.object(session_search, "arm_memory_cap"))
        self.opened = []
        self.options = []
        self.enterContext(mock.patch.object(indexes, "locate", side_effect=self.locate))
        self.enterContext(mock.patch.object(indexes, "search_config", side_effect=self.config))
        self.enterContext(mock.patch.object(engine, "search", side_effect=self.search_index))

    def locate(self, reg, name):
        self.opened.append(name)
        return indexes.Located(name, reg["indexes"][name], self.root / name, self.root / name)

    def config(self, loc):
        return {"corpus_root": str(self.root / loc.name), "index_path": "index/x.sqlite",
                "similarity": {"backend": "tfidf", "model": "none"}}

    def search_index(self, ix, query, opts):
        self.options.append((ix.name, opts))
        self.assertTrue(opts.similar)
        self.assertIn(opts.limit, (5, 10))
        self.assertEqual(ix.cfg["similarity"]["reranker"], "BAAI/bge-reranker-base")
        score = {"mine": 0.4, "shared": 0.9}.get(ix.name, 0.1)
        row = {"level": None, "area": None, "region": None, "kind": "doc", "path": "note.md",
               "heading": query, "heading_path": query, "file_title": "note", "text": query,
               "tags": "topic:sample", "also_in": None}
        return engine.SearchResult([(row, score)], "ce  ", None, query, [])

    def run_search(self, caller, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(indexes, "classify_caller", return_value=caller), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = search_cmd.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_guard_merge_labels_and_counts(self):
        caller = indexes.Caller("session", ("Alex", SID))
        real_refusal = indexes.read_refusal
        with mock.patch.object(indexes, "read_refusal", wraps=real_refusal) as decisions:
            code, out, err = self.run_search(caller, "lantern", "--all", "--limit", "2")
        self.assertEqual(code, 0, err)
        self.cap.assert_called_once_with()
        self.assertEqual([c.args[2] for c in decisions.call_args_list], list(self.reg["indexes"]))
        self.assertTrue(all(c.args[1] is caller and c.kwargs == {"prompt": False}
                            for c in decisions.call_args_list))
        self.assertEqual(self.opened, ["mine", "shared"])
        self.assertLess(out.index("[shared]"), out.index("[mine]"))
        self.assertIn("2 indexes searched, 2 skipped as not readable, 1 need a presence check", err)
        self.assertIn("--index NAME", err)
        self.opened.clear()
        code, out, err = self.run_search(caller, "lantern", "--all", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual([r["index"] for r in json.loads(out)], ["shared", "mine"])
        self.assertEqual(self.opened, ["mine", "shared"])

    def test_delegated_and_untrusted_keep_current_read_rules(self):
        delegated = indexes.Caller("delegated", ("Alex", SID))
        code, _, err = self.run_search(delegated, "lantern", "--all")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.opened, ["mine", "shared"])
        self.opened.clear()
        untrusted = indexes.Caller("untrusted", sign="test process")
        code, _, err = self.run_search(untrusted, "lantern", "--all")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.opened, ["shared"])

    def test_skipped_usage_and_failure_codes(self):
        caller = indexes.Caller("session", ("Alex", SID))
        self.assertEqual(self.run_search(caller, "lantern", "--all", "--index", "mine")[0], 2)
        for verb in ("show", "eval", "stats"):
            self.assertEqual(self.run_search(caller, verb, "--all")[0], 2)
        self.assertEqual(self.opened, [])
        with mock.patch.object(indexes, "read_refusal", return_value="refused"):
            code, out, err = self.run_search(caller, "lantern", "--all")
        self.assertEqual(code, 3)
        self.assertEqual(out, "")
        self.assertIn("0 indexes searched, 5 skipped", err)
        self.assertNotIn("--index NAME", err)
        with mock.patch.object(indexes, "search_config", side_effect=lambda loc: (
                (_ for _ in ()).throw(OSError("missing data")) if loc.name == "mine"
                else self.config(loc))):
            code, out, err = self.run_search(caller, "lantern", "--all")
        self.assertEqual(code, 1, err)
        self.assertEqual([r["index"] for r in json.loads(self.run_search(
            caller, "lantern", "--all", "--json")[1])], ["shared", "mine"])
        self.assertIn("index 'mine' failed: missing data", err)
        self.assertIn("1 indexes searched", err)
        self.assertIn("1 failed", err)
        self.assertIn("[shared]", out)

    def test_bad_search_config_yaml_and_non_mapping_reported_without_crashing(self):
        caller = indexes.Caller("session", ("Alex", SID))
        bad_cases = [
            ("yaml-error", lambda loc: (_ for _ in ()).throw(yaml.YAMLError("bad yaml"))),
            ("non-mapping", lambda loc: ["not", "a", "mapping"]),
            ("empty-yaml", lambda loc: None),
            ("bad-similarity", lambda loc: {"corpus_root": str(self.root / loc.name),
                                            "index_path": "index/x.sqlite",
                                            "similarity": "not-a-dict"}),
        ]
        for label, bad_cfg in bad_cases:
            with self.subTest(case=label):
                with mock.patch.object(indexes, "search_config", side_effect=lambda loc, b=bad_cfg: (
                        b(loc) if loc.name == "mine" else self.config(loc))):
                    code, out, err = self.run_search(caller, "lantern", "--all")
                self.assertEqual(code, 1, err)
                self.assertIn("index 'mine' failed:", err)
                self.assertIn("1 indexes searched", err)
                self.assertIn("1 failed", err)
                self.assertIn("[shared]", out)
        with mock.patch.object(indexes, "search_config", side_effect=yaml.YAMLError("broken")):
            code, out, err = self.run_search(caller, "lantern", "--all")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("0 indexes searched", err)
        self.assertIn("2 failed", err)

    def test_single_index_bad_config_has_one_line_error(self):
        caller = indexes.Caller("session", ("Alex", SID))
        (self.root / "mine").mkdir()
        (self.root / "mine" / "search_config.yaml").write_text("broken")
        with mock.patch.object(search_cmd, "run_index",
                               side_effect=yaml.YAMLError("broken mapping\nmore detail")):
            code, out, err = self.run_search(caller, "--index", "mine", "lantern")
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertEqual(err.count("\n"), 1)
        self.assertIn("search_config.yaml: broken mapping", err)

    def test_all_option_parsing_respects_double_dash_and_option_values(self):
        self.assertEqual(search_cmd.take_target(["--", "--all"]), (None, False, ["--", "--all"]))
        self.assertEqual(search_cmd.take_target(["--path", "--all", "lantern"]),
                         (None, False, ["--path", "--all", "lantern"]))
        self.assertEqual(search_cmd.take_target(["--tag", "--all", "lantern"]),
                         (None, False, ["--tag", "--all", "lantern"]))
        self.assertEqual(search_cmd.take_target(["--index", "--all", "lantern"]),
                         ("--all", False, ["lantern"]))
        self.assertEqual(search_cmd.take_target(["--all", "--", "--all"]),
                         (None, True, ["--", "--all"]))
        self.assertEqual(search_cmd.take_target(["--all", "--all", "lantern"]),
                         (None, True, ["lantern"]))
        caller = indexes.Caller("session", ("Alex", SID))
        with mock.patch.object(search_cmd, "run_index") as single:
            code, _, err = self.run_search(caller, "--path", "--all", "lantern")
        self.assertEqual(code, 0, err)
        single.assert_called_once()
        self.assertEqual(single.call_args.args[1], ["--path", "--all", "lantern"])

    def test_all_subcommands_with_args_and_blank_query_rejected(self):
        caller = indexes.Caller("session", ("Alex", SID))
        for argv in (("--all", "show", "1"), ("--all", "show", "EX-0001", "--around", "2"),
                     ("--all", "--around", "1", "show", "1"), ("--all", "build", "extra")):
            with self.subTest(argv=argv):
                code, out, err = self.run_search(caller, *argv)
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertIn("do not take --all", err)
                self.assertEqual(self.opened, [])
        for blank in ("", "   "):
            with self.subTest(query=blank):
                code, out, err = self.run_search(caller, blank, "--all")
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertIn("non-empty query", err)
                self.assertEqual(self.opened, [])

    def test_presence_hint_omitted_when_none_need_presence(self):
        caller = indexes.Caller("session", ("Alex", SID))
        with mock.patch.object(indexes, "is_enforced", return_value=False):
            code, _, err = self.run_search(caller, "lantern", "--all")
        self.assertEqual(code, 0, err)
        self.assertIn("0 need a presence check", err)
        self.assertNotIn("--index NAME", err)

    def test_no_hits_still_exits_zero(self):
        with mock.patch.object(engine, "search", return_value=engine.SearchResult(
                [], "rrf ", None, "absent", [])):
            code, out, err = self.run_search(indexes.Caller("session", ("Alex", SID)),
                                             "absent", "--all")
        self.assertEqual(code, 0, err)
        self.assertIn("No matches.", out)

    def test_filters_and_around_apply_to_each_index(self):
        caller = indexes.Caller("session", ("Alex", SID))
        with mock.patch.object(session_search, "group_around", side_effect=lambda result, store, n: [
                {"result": engine.result_dicts(result.results)[0], "exchange": None, "around": []}]):
            code, out, err = self.run_search(caller, "lantern", "--all", "--kind", "doc",
                                             "--tag", "topic:sample", "--provider", "codex",
                                             "--level", "20260401", "--around", "1", "--json")
        self.assertEqual(code, 0, err)
        items = json.loads(out)
        self.assertEqual([r["index"] for r in items], ["shared", "mine"])
        self.assertEqual(set(items[0].keys()), set(items[1].keys()))
        self.assertIsNone(items[0]["exchange"])
        self.assertEqual(items[0]["around"], [])
        self.assertEqual(items[1]["around"], [])
        for _, opts in self.options:
            self.assertEqual((opts.kind, opts.tag, opts.provider, opts.level),
                             ("doc", ["topic:sample"], ["codex"], 20260401))


class ModelCache(unittest.TestCase):
    def test_two_indexes_construct_one_cross_encoder(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        prior = dict(engine._MODEL_CACHE)
        self.addCleanup(lambda: (engine._MODEL_CACHE.clear(), engine._MODEL_CACHE.update(prior)))
        engine._MODEL_CACHE.clear()
        constructors = []

        class CrossEncoder:
            def __init__(self, name):
                constructors.append(name)

            def predict(self, pairs, show_progress_bar=False):
                return np.array([float("lantern" in text) for _, text in pairs])

        fake_module = types.SimpleNamespace(CrossEncoder=CrossEncoder)
        with mock.patch.dict(sys.modules, {"sentence_transformers": fake_module}), \
                mock.patch.object(engine, "find_embedder", return_value=("inproc", None)):
            for name in ("one", "two"):
                root = Path(temp.name) / name
                corpus = root / "corpus"
                corpus.mkdir(parents=True)
                (corpus / "note.md").write_text("# Lantern\n\nThe lantern battery needs a cell.\n")
                cfg = {"corpus_root": str(root), "index_path": "index/search.sqlite",
                       "roots": [{"name": "docs", "path": "corpus", "extensions": [".md"],
                                  "default_kind": "doc"}],
                       "similarity": {"backend": "tfidf", "model": "none",
                                      "reranker": "test-cross-encoder"}}
                ix = engine.Index(root, cfg)
                engine.build(ix)
                result = engine.search(ix, "lantern", engine.SearchOptions(similar=True))
                self.assertEqual(result.tag.strip(), "ce")
        self.assertEqual(constructors, ["test-cross-encoder"])
        self.assertIn(("cross", "test-cross-encoder"), engine._MODEL_CACHE)


if __name__ == "__main__":
    unittest.main()
