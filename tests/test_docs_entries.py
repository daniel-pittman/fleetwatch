"""Docs entries over their whole life: a whole-registry run that reads each entry when it reaches
the index, a reason for every document a refresh removes, an interrupted build that keeps the
previous search database, exclude globs, `index docs list` and `index docs remove`. Synthetic
registries, TF-IDF builds, temp folders only."""
import argparse
import contextlib
import io
import json
import os
import unittest
from pathlib import Path
from unittest import mock

import yaml

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")

import test_index_cli as base  # noqa: E402
from fleetwatch import indexes  # noqa: E402
from fleetwatch.memory import doc_corpus, refresh  # noqa: E402
from fleetwatch.search import engine  # noqa: E402

NAME = "fleet-dev-session"


class DocsEntries(unittest.TestCase):
    setUp = base.AddDocs.setUp
    run_cli = base.AddDocs.run_cli
    entry_file = base.AddDocs.entry_file
    entry = base.AddDocs.entry
    join = base.AddDocs.join
    as_owner_session = base.AddDocs.as_owner_session
    digest = base.AddDocs.digest

    def opts(self):
        return argparse.Namespace(index=NAME, full=False, no_tag=True, tag_budget=None, build=False,
                                  retag_all=False)

    @staticmethod
    def build_in_process(ix):
        loc = indexes.locate(indexes.load_registry(), ix.name)
        engine.build(engine.Index(loc.cfg_dir, indexes.search_config(loc)))
        return 0.1, "Indexed"

    def tfidf(self):
        cdir = Path(refresh.CONFIG_ROOT) / NAME
        (cdir / indexes.OVERRIDES).write_text(yaml.safe_dump({"similarity": dict(base.SIM)}))

    def run_all(self, reg=None, build=None):
        """refresh._run_all over this index with the registry `reg` read when the run started
        (default: now); returns last_run.json."""
        self.tfidf()
        reg = reg or indexes.load_registry()
        with mock.patch.object(refresh.Index, "build", build or DocsEntries.build_in_process), \
                mock.patch.object(refresh, "record_streak"), \
                contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            refresh._run_all(reg, [NAME], self.opts())
        self.out = out.getvalue()
        info = json.loads((refresh.ROOT / NAME / "state" / "last_run.json").read_text())
        self.assertTrue(info["ok"], info.get("error"))
        return info

    def search(self, word):
        loc = indexes.locate(indexes.load_registry(), NAME)
        eng = engine.Index(loc.cfg_dir, indexes.search_config(loc))
        try:
            return [r for r, _s in eng.search(word).results if word in r["text"]]
        except engine.IndexMissing:
            return []

    def add_docs(self, *extra, folder=None, label="notes"):
        self.as_owner_session()
        code, out, err = self.run_cli("docs", "add", NAME, "--docs", str(folder or self.notes),
                                      "--label", label, *extra)
        self.assertEqual(code, 0, err)
        return out

    # -- #94: a whole-registry run reads each entry when it reaches the index
    def test_a_docs_entry_added_while_a_whole_registry_run_is_under_way_is_indexed(self):
        self.join()
        snapshot = indexes.load_registry()      # the run starts, then the session adds its notes
        self.add_docs("--include", "**/*.md")
        info = self.run_all(snapshot)
        self.assertEqual(info["docs_changed"], 2, self.out)
        self.assertEqual(info["docs_removed"], 0)

    def test_notes_indexed_by_a_manual_refresh_survive_the_older_run_reaching_the_index(self):
        """The sequence #94 reported: the scheduled run reads the registry, the session adds a
        docs entry and refreshes it by hand, then the scheduled run reaches the index."""
        self.join()
        snapshot = indexes.load_registry()
        self.add_docs("--include", "**/*.md")
        self.assertEqual(self.run_all()["docs_changed"], 2)
        info = self.run_all(snapshot)
        self.assertEqual((info["docs_removed"], info["docs_unchanged"]), (0, 2), self.out)
        self.assertTrue(self.search("lanterns"))

    def test_an_index_removed_from_the_registry_during_the_run_is_skipped(self):
        self.join()
        snapshot = indexes.load_registry()
        self.entry_file().unlink()
        self.tfidf()
        with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):
            refresh._run_all(snapshot, [NAME], self.opts())
        self.assertIn("removed from the registry since this run started; skipped", out.getvalue())
        self.assertFalse((refresh.ROOT / NAME / "state" / "last_run.json").exists())

    def test_every_removed_document_has_a_reason(self):
        self.join()
        self.add_docs("--include", "**/*.md")
        self.assertEqual(self.run_all()["docs_changed"], 2)
        e = self.entry()
        e["docs"] = []
        self.entry_file().write_text(yaml.safe_dump({"indexes": {NAME: e}}))
        info = self.run_all()
        self.assertEqual(info["docs_removed"], 2)
        self.assertEqual(info["doc_removed_reasons"], {doc_corpus.REMOVED_ENTRY: 2})
        self.assertIn("removed 2 docs: %s" % doc_corpus.REMOVED_ENTRY, self.out)

    def test_a_missing_docs_folder_and_a_deleted_file_are_named_as_reasons(self):
        self.join()
        self.add_docs("--include", "**/*.md")
        self.add_docs(folder=self.emails, label="mail")
        self.assertEqual(self.run_all()["docs_changed"], 3)
        (self.notes / "sub" / "deep.md").unlink()
        (self.emails / "one.md").unlink()
        self.emails.rmdir()
        info = self.run_all()
        self.assertEqual(info["doc_removed_reasons"], {doc_corpus.REMOVED_MISSING: 1,
                                                       doc_corpus.REMOVED_GONE: 1})
        self.assertEqual(sum(info["doc_removed_reasons"].values()), info["docs_removed"])

    # -- #93: an interrupted build keeps the previous search database
    @staticmethod
    def interrupted(_ix):
        raise SystemExit(143)       # what SIGTERM becomes in a refresh (_sigterm_as_exit)

    def test_an_interrupted_build_after_new_documents_keeps_the_old_database(self):
        self.join()
        self.add_docs("--include", "**/*.md")
        self.run_all()
        db = refresh.ROOT / NAME / "index" / ("%s.sqlite" % NAME)
        (self.notes / "new.md").write_text("# New\n\nA note about the quillfeather survey.\n")
        self.run_all(build=DocsEntries.interrupted)     # the SystemExit ends the run
        self.assertTrue(db.exists())
        self.assertTrue(self.search("lanterns"))
        self.assertTrue((refresh.ROOT / NAME / "state" / "build-pending").exists())
        self.run_all()
        self.assertTrue(self.search("quillfeather"))

    def test_an_interrupted_build_after_a_removal_still_drops_the_old_database(self):
        self.join()
        self.add_docs("--include", "**/*.md")
        self.run_all()
        db = refresh.ROOT / NAME / "index" / ("%s.sqlite" % NAME)
        (self.notes / "sub" / "deep.md").unlink()
        self.run_all(build=DocsEntries.interrupted)     # the SystemExit ends the run
        self.assertFalse(db.exists())


if __name__ == "__main__":
    unittest.main()
