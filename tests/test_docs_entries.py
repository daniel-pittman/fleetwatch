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
from tests import no_system_policy  # noqa: F401  (never this machine's real lock)

NAME = "fleet-dev-session"
REAL_CLASSIFY = indexes.classify_caller


class DocsEntries(unittest.TestCase):
    setUp = base.AddDocs.setUp
    join_peer_group = base.AddDocs.join_peer_group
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

    def test_a_docs_entry_added_while_the_run_works_on_another_index_is_kept_and_indexed(self):
        """Two indexes in one whole-registry run: the session adds a docs entry to the second
        while the run is inside the first."""
        self.join()
        code, out, err = self.run_cli("add", "--session", "Other", "--session-id", base.SID2,
                                      "--name", "aaa-first", "--group", "oss")
        self.assertEqual(code, 0, err)
        for name in ("aaa-first", NAME):
            cdir = Path(refresh.CONFIG_ROOT) / name
            (cdir / indexes.OVERRIDES).write_text(yaml.safe_dump({"similarity": dict(base.SIM)}))
        reg = indexes.load_registry()
        real_run_one = refresh.run_one
        seen = []

        def run_one(reg_now, name, opts):
            seen.append((name, len(reg_now["indexes"][NAME].get("docs") or [])))
            if name == "aaa-first":
                self.add_docs("--include", "**/*.md")
            return real_run_one(reg_now, name, opts)
        with mock.patch.object(refresh, "run_one", run_one), \
                mock.patch.object(refresh.Index, "build", DocsEntries.build_in_process), \
                mock.patch.object(refresh, "record_streak"), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit):
            refresh._run_all(reg, ["aaa-first", NAME], self.opts())
        self.assertEqual(seen, [("aaa-first", 0), (NAME, 1)])
        info = json.loads((refresh.ROOT / NAME / "state" / "last_run.json").read_text())
        self.assertEqual((info["docs_changed"], info["docs_removed"]), (2, 0))
        self.assertTrue(self.search("lanterns"))

    def test_a_registry_read_waits_for_a_docs_change_in_progress(self):
        import fcntl
        import threading
        self.join()
        lock = open(refresh.REGISTRY_DIR / refresh.REGISTRY_LOCK_NAME, "a")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX)        # what `docs add` holds while it rewrites
        got = []
        reader = threading.Thread(target=lambda: got.append(refresh.current_entry({}, NAME)))
        reader.start()
        reader.join(0.5)
        self.assertEqual(got, [])
        fcntl.flock(lock, fcntl.LOCK_UN)
        reader.join(10)
        self.assertEqual(got[0]["group"], "oss")

    def test_the_docs_pass_reads_the_registry_again(self):
        """An entry added after this index's refresh read its entry, but before its docs pass
        (the refresh holds the index's lock, so no other refresh can run in between), is
        converted by that pass."""
        self.join()
        self.add_docs("--include", "**/*.md")
        self.run_all()
        real = refresh.Index.transcripts

        def transcripts(ix, *a, **kw):
            self.add_docs(folder=self.emails, label="mail")
            return real(ix, *a, **kw)
        with mock.patch.object(refresh.Index, "transcripts", transcripts):
            info = self.run_all()
        self.assertEqual((info["docs_changed"], info["docs_removed"], info["docs_unchanged"]),
                         (1, 0, 2), self.out)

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
        import dataclasses      # a missing folder's documents are removed once the hold is over
        with mock.patch.object(refresh, "SETTINGS",
                               dataclasses.replace(refresh.SETTINGS, docs_missing_hold_hours=0)):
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
        (self.notes / "new.md").write_text("# New\n\nA note about the lapwing survey.\n")
        self.run_all(build=DocsEntries.interrupted)     # the SystemExit ends the run
        self.assertTrue(db.exists())
        self.assertTrue(self.search("lanterns"))
        self.assertTrue((refresh.ROOT / NAME / "state" / "build-pending").exists())
        self.run_all()
        self.assertTrue(self.search("lapwing"))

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

    def test_a_dot_slash_exclude_is_saved_without_the_dot_and_excludes(self):
        (self.notes / "drafts").mkdir()
        (self.notes / "drafts" / "wip.md").write_text("# Wip\n\nThe pelican draft.\n")
        (self.notes / "private").mkdir()
        (self.notes / "private" / "x.md").write_text("# X\n\nThe osprey page.\n")
        self.join()
        self.add_docs("--include", "**/*.md", "--exclude", "./drafts", "--exclude", "./private/**",
                      "--exclude", ".//sub/./")
        self.assertEqual(self.entry()["docs"][0]["exclude"], ["drafts", "private/**", "sub"])
        info = self.run_all()
        self.assertEqual(info["docs_changed"], 1)
        self.assertTrue(self.search("lanterns"))
        self.assertFalse(self.search("pelican") or self.search("osprey") or self.search("seed"))

    def test_an_entry_saved_with_a_dot_slash_exclude_still_excludes(self):
        rx = [doc_corpus.glob_regex(g) for g in ("./drafts", "./private/**", "a/./b.md", "./*.tmp")]
        for rel, want in (("drafts/a.md", True), ("private/x/y.md", True), ("a/b.md", True),
                          ("z.tmp", True), ("other/a.md", False)):
            self.assertEqual(doc_corpus.excluded_by(rel, rx), want, rel)

    def test_a_glob_of_only_dots_is_refused(self):
        self.join()
        self.as_owner_session()
        for g in (".", "./", "././"):
            code, out, err = self.run_cli("docs", "add", NAME, "--docs", str(self.notes), "--exclude", g)
            self.assertEqual(code, 2, g)
            self.assertIn("--exclude glob", err)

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

    def test_the_owner_at_a_terminal_adds_an_allowed_name_and_its_folder_is_indexed(self):
        folder = self.course_folder()
        self.join()
        self.who = indexes.Caller("owner")
        code, out, err = self.run_cli("docs", "add", NAME, "--docs", str(folder), "--label", "course")
        self.assertEqual(code, 3)
        self.assertIn("never indexed", err)
        code, out, err = self.run_cli("docs", "add", NAME, "--docs", str(folder), "--label", "course",
                                      "--allow-name", "instructor-notes")
        self.assertEqual(code, 0, err)
        item = self.entry()["docs"][0]["allow_names"][0]
        self.assertEqual((item["name"], item["approved_by"]),
                         ("instructor-notes", doc_corpus.OWNER_APPROVER))
        self.assertRegex(item["approved"], r"^\d{4}-\d{2}-\d{2}$")
        info = self.run_all()
        self.assertEqual((info["docs_changed"], info["doc_never_index"]), (1, 1))
        hits = self.search("kestrel")
        self.assertTrue(hits)
        self.assertTrue(all("marks" not in r["path"] for r in hits))

    def test_a_claude_ancestor_without_a_record_cannot_add_an_allowed_name_from_a_tty(self):
        folder = self.course_folder()
        self.join()
        before = self.digest()
        sessions = Path(os.environ["FLEETWATCH_SESSIONS_DIR"])

        class Tree(dict):
            def process_name(self, pid):
                return "/opt/bin/claude" if pid == 500 else None

        stand_in = Tree({600: 500, 500: 1})
        tty = mock.Mock(isatty=lambda: True)
        self.assertFalse((sessions / "500.json").exists())
        with mock.patch.object(indexes, "classify_caller", side_effect=lambda *a, **k: REAL_CLASSIFY(
                {"sessions": str(sessions)}, stand_in, 600, {}, tty)):
            code, out, err = self.run_cli("docs", "add", NAME, "--docs", str(folder),
                                          "--label", "course", "--allow-name", "instructor-notes")
        self.assertEqual(code, 3)
        self.assertIn("Claude process with no readable session record", err)
        self.assertEqual(self.digest(), before)

    def test_a_session_cannot_add_an_allowed_name_for_itself(self):
        folder = self.course_folder()
        self.join()
        before = self.digest()
        self.as_owner_session()
        code, out, err = self.run_cli("docs", "add", NAME, "--docs", str(folder), "--label", "course",
                                      "--allow-name", "instructor-notes")
        self.assertEqual(code, 3)
        self.assertIn("only the owner can add one: run this command yourself in a terminal "
                      "outside any Claude session", err)
        self.assertEqual(self.digest(), before)

    def test_a_session_still_lists_and_removes_docs_entries(self):
        self.join()
        self.add_docs("--include", "**/*.md")
        self.assertEqual(self.run_cli("docs", "list")[0], 0)
        self.assertEqual(self.run_cli("docs", "remove", NAME, "--label", "notes")[0], 0)

    def test_only_owner_approved_allow_names_waive_the_rule(self):
        folder = self.course_folder()
        spec = {"path": str(folder), "include": ["**/*.md"], "label": "course"}

        def found(allow):
            return [rel.name for _p, _l, rel in doc_corpus.discover(dict(spec, allow_names=allow))]
        self.assertEqual(found([{"name": "instructor-notes",
                                 "approved_by": "session Fleet Dev (%s)" % base.SID}]), [])
        self.assertEqual(found([{"name": "instructor-notes", "approved_by": "anyone else"}]), [])
        self.assertEqual(found([{"name": "instructor-notes", "approved_by": doc_corpus.OWNER_APPROVER}]),
                         ["slides.md"])
        self.assertEqual(found([{"name": "instructor-notes"}]), ["slides.md"])     # a hand edit
        self.assertEqual(found(["instructor-notes"]), ["slides.md"])

    def test_a_session_approved_allow_name_in_the_registry_is_ignored_at_refresh(self):
        folder = self.course_folder()
        self.join()
        e = self.entry()
        e["docs"] = [{"path": str(folder), "label": "course", "include": ["**/*.md"],
                      "allow_names": [{"name": "instructor-notes",
                                       "approved_by": "session Fleet Dev (%s)" % base.SID}]}]
        self.entry_file().write_text(yaml.safe_dump({"indexes": {NAME: e}}))
        info = self.run_all()
        self.assertEqual((info["docs_changed"], info["doc_never_index"]), (0, 2))
        self.assertIn("allowed name instructor-notes ignored: it was not approved by the owner", self.out)
        self.assertFalse(self.search("kestrel"))
        self.as_owner_session()
        code, out, err = self.run_cli("docs", "list")
        self.assertIn("allowed name ignored: instructor-notes", out)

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
        self.who = indexes.Caller("owner")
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

    # -- #91: an entry written as `docs: []` can be extended
    def test_docs_add_extends_an_empty_inline_docs_list_and_keeps_comments(self):
        self.join()
        text = self.entry_file().read_text()
        e = self.entry()
        lines = ["# migrated entry", "indexes:", "  %s:" % NAME, "    group: %s" % e["group"],
                 "    owner_session: Fleet Dev", "    owner_session_id: %s" % base.SID,
                 "    transcripts:"]
        lines += ["      " + ln for ln in yaml.safe_dump(e["transcripts"], sort_keys=False).splitlines()]
        lines += ["    docs: []   # none yet", "    privacy:",
                  "      allowlist: %s/scan_allowlist.yaml" % NAME, "    tags: %s/tags.yaml" % NAME, ""]
        old = "\n".join(lines)
        self.entry_file().write_text(old)
        self.assertNotEqual(text, old)
        self.add_docs("--include", "**/*.md")
        new = self.entry_file().read_text()
        self.assertIn("    docs:  # none yet\n", new)
        for line in old.splitlines():
            if "docs: []" not in line:
                self.assertIn(line, new.splitlines())
        self.assertEqual(self.entry()["docs"], [{"label": "notes", "path": str(self.notes),
                                                 "include": ["**/*.md"]}])

    def test_docs_add_extends_a_docs_key_with_no_value(self):
        self.join()
        for value in ("", " ~", " null   # later"):
            with self.subTest(value=value):
                e = self.entry()
                e.pop("docs", None)
                text = yaml.safe_dump({"indexes": {NAME: e}}, sort_keys=False)
                self.entry_file().write_text(text.replace("    privacy:", "    docs:%s\n    privacy:" % value))
                self.assertIsNone(yaml.safe_load(self.entry_file().read_text())["indexes"][NAME]["docs"])
                self.add_docs("--include", "**/*.md")
                self.assertEqual([d["label"] for d in self.entry()["docs"]], ["notes"])

    # -- #91: files in subfolders no glob reaches are named at docs add and docs list; a
    # refresh and `index status` never walk below the globs to count them
    def test_docs_add_and_list_name_files_in_subfolders_no_glob_reaches_and_refresh_does_not(self):
        self.join()
        out = self.add_docs("--include", "*.md")
        warn = ("1 file in subfolders matches '*.md' but no include glob reaches it; "
                "check what this would add before widening with "
                "--include '**/*.md'")
        self.assertIn("warning: docs notes: " + warn, out)
        self.run_all()
        self.assertNotIn("warning: docs notes", self.out)
        reg = indexes.load_registry()
        with contextlib.redirect_stdout(io.StringIO()) as status:
            refresh.cmd_status(dict(reg, indexes={NAME: reg["indexes"][NAME]}), full_reg=reg)
        self.assertNotIn("no include glob reaches", status.getvalue())
        self.assertIn("    warning: " + warn, self.run_cli("docs", "list")[1])
        self.add_docs("--include", "**/*.md")
        self.assertNotIn("no include glob reaches", self.run_cli("docs", "list")[1])

    def test_files_left_out_on_purpose_are_not_called_uncovered(self):
        (self.notes / "sub" / "drafts").mkdir()
        (self.notes / "sub" / "drafts" / "d.md").write_text("# D\n")
        (self.notes / "grades").mkdir()
        (self.notes / "grades" / "g.md").write_text("# G\n")
        (self.notes / "node_modules").mkdir()
        (self.notes / "node_modules" / "README.md").write_text("# R\n")
        spec = {"path": str(self.notes), "include": ["*.md", "sub/*.md"], "exclude": ["**/drafts"]}
        _got, st = doc_corpus.discover_entry(spec)
        self.assertEqual(st["uncovered"], {})
        spec["include"] = ["*.md"]
        self.assertEqual(doc_corpus.discover_entry(spec)[1]["uncovered"], {"*.md": 1})

    # -- #91: default excludes for vendored code
    def test_vendored_folders_are_never_entered(self):
        for folder in ("site-packages", ".venv", "venv", "node_modules", ".git"):
            (self.notes / "lib" / folder).mkdir(parents=True, exist_ok=True)
            (self.notes / "lib" / folder / "README.md").write_text("# Vendored\n")
        spec = {"path": str(self.notes), "include": ["**/*.md"], "label": "notes"}
        self.assertEqual(sorted(str(rel) for _p, _l, rel in doc_corpus.discover(spec)),
                         ["sub/deep.md", "top.md"])

    # -- #91: index docs remove
    def test_docs_remove_by_label_or_path_and_its_documents_leave_with_the_reason(self):
        self.join()
        self.add_docs("--include", "**/*.md")
        self.add_docs(folder=self.emails, label="mail")
        self.assertEqual(self.run_all()["docs_changed"], 3)
        before = self.entry_file().read_text()
        code, out, err = self.run_cli("docs", "remove", NAME, "--label", "MAIL")
        self.assertEqual(code, 0, err)
        self.assertIn("removed docs entry mail (%s) from index %s" % (self.emails, NAME), out)
        bak = self.entry_file().with_name(self.entry_file().name + ".bak")
        self.assertEqual(bak.read_text(), before)
        self.assertEqual([d["label"] for d in self.entry()["docs"]], ["notes"])
        info = self.run_all()
        self.assertEqual(info["doc_removed_reasons"], {doc_corpus.REMOVED_ENTRY: 1})
        code, out, err = self.run_cli("docs", "remove", NAME, "--path", str(self.notes))
        self.assertEqual(code, 0, err)
        self.assertNotIn("docs", self.entry())
        self.assertEqual(self.run_all()["doc_removed_reasons"], {doc_corpus.REMOVED_ENTRY: 2})
        self.assertFalse(self.search("lanterns"))

    def test_docs_remove_keeps_every_other_line(self):
        self.join()
        self.add_docs("--include", "**/*.md")
        self.add_docs(folder=self.emails, label="mail")
        text = self.entry_file().read_text().replace("    privacy:", "    # kept note\n    privacy:")
        self.entry_file().write_text(text)
        code, out, err = self.run_cli("docs", "remove", NAME, "--label", "notes")
        self.assertEqual(code, 0, err)
        new = self.entry_file().read_text().splitlines()
        self.assertIn("    # kept note", new)
        self.assertEqual(self.entry()["docs"], [{"label": "mail", "path": str(self.emails),
                                                 "include": ["**/*.md"]}])

    def test_docs_remove_is_refused_for_another_session_or_an_unknown_entry(self):
        self.join()
        self.add_docs("--include", "**/*.md")
        self.join_peer_group()
        before = self.digest()
        self.who = indexes.Caller("session", ("Peer", base.SID2))
        code, out, err = self.run_cli("docs", "remove", NAME, "--label", "notes")
        self.assertEqual(code, 3)
        self.assertIn("not owned by this session", err)
        self.who = indexes.Caller("untrusted", sign="stdin has no controlling terminal")
        code, out, err = self.run_cli("docs", "remove", NAME, "--label", "notes")
        self.assertEqual(code, 3)
        self.as_owner_session()
        code, out, err = self.run_cli("docs", "remove", NAME, "--label", "absent")
        self.assertEqual(code, 2)
        self.assertIn("no docs entry labeled 'absent'", err)
        self.assertEqual(self.digest(), before)

    # -- #88: index docs list
    def test_docs_list_shows_folders_globs_and_last_counts(self):
        self.join()
        self.add_docs("--include", "*.md", "--exclude", "draft*")
        code, out, err = self.run_cli("docs", "list", NAME)
        self.assertEqual(code, 0, err)
        self.assertIn("notes  %s" % self.notes, out)
        self.assertIn("    include: '*.md'", out)
        self.assertIn("    exclude: 'draft*'", out)
        self.assertIn("site-packages", out)
        self.assertIn("no counts yet", out)
        (self.notes / "draft-a.md").write_text("# Draft\n")
        info = self.run_all()
        code, out, err = self.run_cli("docs", "list")
        self.assertEqual(code, 0, err)
        self.assertIn("    last refresh (%s): 1 matched, 1 excluded" % info["finished"], out)
        self.assertIn("    warning: 1 file in subfolders matches '*.md'", out)
        code, out, err = self.run_cli("docs", "list", NAME, "--json")
        doc = json.loads(out)
        self.assertEqual(doc["index"], NAME)
        row = doc["entries"][0]
        self.assertEqual((row["label"], row["path"], row["include"], row["exclude"]),
                         ("notes", str(self.notes), ["*.md"], ["draft*"]))
        self.assertEqual((row["last_run"]["matched"], row["last_run"]["excluded"]), (1, 1))
        self.assertEqual(row["uncovered"], {"*.md": 1})       # counted by docs list, not the refresh
        self.assertFalse(row["last_run"].get("uncovered"))

    def test_docs_list_runs_the_trust_guard(self):
        self.join(group="ferpa")
        self.add_docs("--include", "**/*.md")
        self.who = indexes.Caller("session", ("Peer", base.SID2))
        code, out, err = self.run_cli("docs", "list", NAME)
        self.assertEqual(code, 3)
        self.assertIn("refused", err)
        self.assertNotIn(str(self.notes), out)
        self.who = indexes.Caller("untrusted", sign="stdin has no controlling terminal")
        code, out, err = self.run_cli("docs", "list", NAME)
        self.assertEqual(code, 3)

    def test_state_names_no_docs_folder(self):
        self.join()
        self.add_docs("--include", "**/*.md")
        self.run_all()
        text = (refresh.ROOT / NAME / "state" / "last_run.json").read_text()
        self.assertNotIn(str(self.notes), text)
        self.assertNotIn("notes", json.loads(text)["doc_entries"])

    # -- #95: an overridden roots list never keeps documents out of the build
    def session_only_roots(self):
        cdir = Path(refresh.CONFIG_ROOT) / NAME
        (cdir / indexes.OVERRIDES).write_text(yaml.safe_dump({
            "similarity": dict(base.SIM),
            "roots": [{"name": "session", "path": "corpus/session", "extensions": [".md"],
                       "default_kind": "owner"}]}))

    def test_overridden_roots_still_reach_the_docs_corpus(self):
        self.join()
        self.add_docs("--include", "**/*.md")
        self.session_only_roots()
        loc = indexes.locate(indexes.load_registry(), NAME)
        roots = [r["path"] for r in indexes.search_config(loc)["roots"]]
        self.assertEqual(roots, ["corpus/session", "corpus/docs"])
        with mock.patch.object(DocsEntries, "tfidf", lambda _self: None):
            self.assertEqual(self.run_all()["docs_changed"], 2)
        self.assertTrue(self.search("lanterns"))

    def test_a_build_with_no_document_chunks_fails_the_run(self):
        (self.projects / "-a-fleet" / (base.SID + ".jsonl")).write_text(json.dumps(
            {"type": "user", "message": {"role": "user", "content": "Notes on the heron survey."},
             "timestamp": "2026-04-01T10:00:00Z"}) + "\n")
        self.join()
        (self.notes / "long.md").write_text("# Long\n\n" + "The lanterns line the path. " * 20)
        self.add_docs("--include", "**/*.md")

        def session_only_build(ix):
            loc = indexes.locate(indexes.load_registry(), ix.name)
            cfg = indexes.search_config(loc)
            cfg["roots"] = [r for r in cfg["roots"] if not indexes.docs_root(r)]
            engine.build(engine.Index(loc.cfg_dir, cfg))
            ix.check_docs_built()
            return 0.1, "Indexed"
        with self.assertRaises(AssertionError) as cm:
            self.run_all(build=session_only_build)
        self.assertIn("indexed no chunk from corpus/docs", str(cm.exception))
        self.assertTrue((refresh.ROOT / NAME / "state" / "build-pending").exists())
        self.assertFalse((refresh.ROOT / NAME / "index" / ("%s.sqlite" % NAME)).exists())

    def test_a_heading_only_outline_that_yields_no_chunk_does_not_fail_the_run(self):
        (self.projects / "-a-fleet" / (base.SID + ".jsonl")).write_text(json.dumps(
            {"type": "user", "message": {"role": "user", "content": "Notes on the heron survey."},
             "timestamp": "2026-04-01T10:00:00Z"}) + "\n")
        self.join()
        outline = "\n".join("%s Part %d" % ("#" * (1 + n % 3), n) for n in range(34)) + "\n"
        self.assertGreaterEqual(len(outline.encode()), refresh.Index.DOCS_CHECK_MIN_BYTES)
        folder = self.cfg.parent / "outlines"
        folder.mkdir()
        (folder / "outline.md").write_text(outline)
        self.add_docs("--include", "**/*.md", folder=folder, label="outlines")
        built = []

        def build_then_check(ix):
            result = DocsEntries.build_in_process(ix)
            ix.check_docs_built()
            built.append(ix.name)
            return result
        info = self.run_all(build=build_then_check)
        self.assertEqual((info["docs_changed"], info["built"]), (1, True))
        self.assertEqual(built, [NAME])
        self.assertTrue((refresh.ROOT / NAME / "index" / ("%s.sqlite" % NAME)).exists())
        self.assertTrue(self.search("heron"))


if __name__ == "__main__":
    unittest.main()
