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

    # -- #89: exclude globs
    def test_exclude_globs_leave_files_out_and_are_counted(self):
        self.join()
        out = self.add_docs("--include", "**/*.md", "--exclude", "sub")
        self.assertEqual(self.entry()["docs"][0]["exclude"], ["sub"])
        self.assertIn("docs notes: 1 of 2 files match (1 excluded)", out)
        info = self.run_all()
        self.assertEqual(info["docs_changed"], 1)
        self.assertFalse(self.search("seed"))
        self.assertTrue(self.search("lanterns"))

    def test_an_exclude_added_to_a_listed_folder_removes_its_files_with_the_reason(self):
        self.join()
        self.add_docs("--include", "**/*.md")
        self.assertEqual(self.run_all()["docs_changed"], 2)
        out = self.add_docs("--exclude", "**/deep*")
        self.assertIn("widened docs entry notes", out)
        self.assertEqual(self.entry()["docs"][0]["include"], ["**/*.md"])
        self.assertEqual(self.entry()["docs"][0]["exclude"], ["**/deep*"])
        info = self.run_all()
        self.assertEqual(info["doc_removed_reasons"], {doc_corpus.REMOVED_EXCLUDED: 1})

    def test_exclude_globs_match_a_folder_anywhere_and_never_widen_a_selection(self):
        rx = [doc_corpus.glob_regex(g) for g in ("**/attendance", "drafts", "*.tmp.md")]
        for rel, want in (("attendance/a.md", True), ("x/attendance/a.md", True),
                          ("drafts/a.md", True), ("x/drafts/a.md", False), ("a.tmp.md", True),
                          ("x/a.tmp.md", False), ("notes/a.md", False)):
            self.assertEqual(doc_corpus.excluded_by(rel, rx), want, rel)

    def test_a_bad_exclude_glob_is_refused(self):
        self.join()
        self.as_owner_session()
        for g in ("", "/abs/*.md", "**x/*.md"):
            code, out, err = self.run_cli("docs", "add", NAME, "--docs", str(self.notes), "--exclude", g)
            self.assertEqual(code, 2, g)
            self.assertIn("--exclude glob", err)

    # -- #89: attendance and sign-in records are never indexed
    def test_attendance_and_sign_in_names_are_never_index_words(self):
        for name in ("attendance", "Attendance-2026", "meeting-attendance", "sign-in-sheets",
                     "SignInSheets", "signin", "signins-oct"):
            self.assertIsNotNone(doc_corpus.folder_word(name), name)
        for name in ("signing-notes", "sign-instructions", "design", "attend-notes"):
            self.assertIsNone(doc_corpus.folder_word(name), name)
        for name in ("attendance-oct.md", "Sign-In.md", "signin-sheet.csv"):
            self.assertIsNotNone(doc_corpus.file_word(name), name)
        for name in ("signing-off.md", "notes-on-attendance.md"):
            self.assertIsNone(doc_corpus.file_word(name), name)

    def test_an_attendance_file_in_a_notes_folder_is_skipped_by_a_recursive_glob(self):
        (self.notes / "attendance-2026-10-01.md").write_text("# Who came\n\nThe zebrafinch crew.\n")
        (self.notes / "sign-in").mkdir()
        (self.notes / "sign-in" / "oct.md").write_text("# Oct\n\nThe zebrafinch list.\n")
        self.join()
        self.add_docs("--include", "**/*.md")
        info = self.run_all()
        self.assertEqual((info["docs_changed"], info["doc_never_index"]), (2, 2))
        self.assertFalse(self.search("zebrafinch"))

    # -- #89: owner-approved allow_names
    def course_folder(self):
        folder = self.cfg.parent / "instructor-notes"
        (folder / "grades").mkdir(parents=True)
        (folder / "slides.md").write_text("# Slides\n\nEvery slide carries alt text for the kestrel chart.\n")
        (folder / "grades" / "marks.md").write_text("# Marks\n\nThe kestrel marks.\n")
        return folder

    def test_an_allowed_folder_name_is_indexed_and_records_who_approved_it(self):
        folder = self.course_folder()
        self.join()
        self.as_owner_session()
        code, out, err = self.run_cli("docs", "add", NAME, "--docs", str(folder), "--label", "course")
        self.assertEqual(code, 3)
        self.assertIn("never indexed", err)
        self.add_docs("--allow-name", "instructor-notes", folder=folder, label="course")
        item = self.entry()["docs"][0]["allow_names"][0]
        self.assertEqual(item["name"], "instructor-notes")
        self.assertEqual(item["approved_by"], "session Fleet Dev (%s)" % base.SID)
        self.assertRegex(item["approved"], r"^\d{4}-\d{2}-\d{2}$")
        info = self.run_all()
        self.assertEqual((info["docs_changed"], info["doc_never_index"]), (1, 1))
        hits = self.search("kestrel")
        self.assertTrue(hits)
        self.assertTrue(all("marks" not in r["path"] for r in hits))

    def test_an_allow_name_without_an_approval_waives_nothing(self):
        folder = self.course_folder()
        spec = {"path": str(folder), "include": ["**/*.md"], "label": "course",
                "allow_names": [{"name": "instructor-notes"}, "instructor-notes"]}
        self.assertEqual(list(doc_corpus.discover(spec)), [])
        spec["allow_names"] = [{"name": "instructor-notes", "approved_by": "the owner at a terminal"}]
        self.assertEqual([rel.name for _p, _l, rel in doc_corpus.discover(spec)], ["slides.md"])

    def test_an_allow_name_is_refused_for_a_protected_index(self):
        folder = self.course_folder()
        self.join(group="ferpa")
        self.as_owner_session()
        code, out, err = self.run_cli("docs", "add", NAME, "--docs", str(folder), "--label", "course",
                                      "--allow-name", "instructor-notes")
        self.assertEqual(code, 2)
        self.assertIn("never waives", err)
        e = self.entry()
        e["docs"] = [{"path": str(folder), "label": "course", "allow_names": [
            {"name": "instructor-notes", "approved_by": "the owner at a terminal"}]}]
        self.entry_file().write_text(yaml.safe_dump({"indexes": {NAME: e}}))
        reg = indexes.load_registry()
        with self.assertRaises(ValueError) as cm:
            refresh.Index(NAME, reg["indexes"][NAME], reg["defaults"])
        self.assertIn("allow_names is not allowed", str(cm.exception))

    def test_an_allow_name_with_no_never_index_word_is_refused(self):
        self.join()
        self.as_owner_session()
        code, out, err = self.run_cli("docs", "add", NAME, "--docs", str(self.notes),
                                      "--allow-name", "notes")
        self.assertEqual(code, 2)
        self.assertIn("holds no never-index word", err)

    def test_a_docs_change_keeps_the_previous_entry_as_a_backup_the_registry_never_reads(self):
        self.join()
        before = self.entry_file().read_text()
        out = self.add_docs("--include", "**/*.md")
        bak = self.entry_file().with_name(self.entry_file().name + ".bak")
        self.assertEqual(bak.read_text(), before)
        self.assertIn("backup of the previous entry: %s" % bak, out)
        self.assertEqual(len(indexes.load_registry()["indexes"][NAME]["docs"]), 1)


if __name__ == "__main__":
    unittest.main()
