"""Which documents a refresh converts again: after one that did not finish, only those whose source
changed or whose converted file is not what the manifest says; in every refresh, those converted
under other rules than the current ones."""
import json
import os
import shutil
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")

from fleetwatch.memory import doc_corpus, privacy_scan, refresh  # noqa: E402
import test_refresh_reconcile as reconcile  # noqa: E402

N_DOCS = 40


class Killed(BaseException):
    """Stands for a signal: nothing in the refresh handles it."""


class Case(unittest.TestCase):
    """An index of N_DOCS documents, built once. It has no sessions: their retry rewrites every
    session file, which by itself marks the run as changing existing content."""

    def setUp(self):
        reconcile.Reconcile.setUp(self)
        self.notes = self.a.parent / "notes"
        self.notes.mkdir()
        for i in range(N_DOCS):
            self.write(i, "The lapwing count on day %d." % i)
        del self.entry["transcripts"]
        self.entry["docs"] = [{"label": "notes", "path": str(self.notes), "include": ["**/*.md"]}]
        self.converted = []
        convert = doc_corpus.to_markdown

        def counted(path, ctx=None):
            self.converted.append(path.name)
            return convert(path, ctx)
        p = mock.patch.object(doc_corpus, "to_markdown", counted)
        p.start()
        self.addCleanup(p.stop)
        self.ix, _ = self.refresh()
        self.assertEqual(len(self.converted), N_DOCS)
        self.converted.clear()

    def source(self, i):
        return self.notes / ("note%02d.md" % i)

    def write(self, i, text):
        self.source(i).write_text("# Note %d\n\n%s\n" % (i, text))

    def corpus_file(self, i):
        return self.ix.dir / "corpus" / "docs" / "notes" / self.source(i).name

    @property
    def manifest(self):
        return self.ix.state / "docs-manifest.json"

    def entries(self):
        return json.loads(self.manifest.read_text())["files"]

    def refresh(self, **kw):
        return reconcile.Reconcile.refresh(self, **kw)

    def failed_build(self):
        with self.assertRaises(RuntimeError):
            self.refresh(fail=True)

    def killed_before_the_manifest(self):
        """A refresh that wrote its converted files and died before it saved the manifest."""
        before, write = self.manifest.read_bytes(), Path.write_text

        def write_text(path, *a, **kw):
            if path.name == self.manifest.name:
                raise Killed
            return write(path, *a, **kw)
        with mock.patch.object(Path, "write_text", write_text), self.assertRaises(Killed):
            self.refresh()
        self.assertEqual(self.manifest.read_bytes(), before)
        self.assertTrue(self.ix.build_marker().exists())
        self.converted.clear()

    def index_file_now(self, path):
        """`index file` for one document, with the build replaced."""
        ix = refresh.Index("demo", self.entry, {"tag": False})
        with mock.patch.object(refresh.Index, "build", lambda ix: (0.1, "Indexed")):
            return ix.index_now(str(path), None)

    def replace_unseen(self, i, old, new):
        """Replace a source's text and leave its size and time as they were."""
        self.assertEqual(len(old), len(new))
        path = self.source(i)
        st = path.stat()
        path.write_text(path.read_text().replace(old, new))
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual((path.stat().st_size, path.stat().st_mtime), (st.st_size, st.st_mtime))

    def additive_only(self):
        return refresh.Index.marker_says(self.ix.build_marker(), "additive_only")

    def assert_corpus_matches_the_sources(self):
        """Every converted file holds its source's text (these sources convert to themselves), and
        nothing else is there."""
        folder = self.ix.dir / "corpus" / "docs" / "notes"
        self.assertEqual({p.name: p.read_text() for p in folder.iterdir()},
                         {p.name: p.read_text() for p in self.notes.iterdir()})


class AfterAFailedBuild(Case):
    def fail_an_addition(self):
        """Leave a failed build that only added a document."""
        (self.notes / "added.md").write_text("# Added\n\nA new hide by the marsh.\n")
        self.failed_build()
        self.assertEqual(self.converted, ["added.md"])
        self.converted.clear()

    def test_only_the_changed_document_is_converted(self):
        self.write(3, "Changed before the build that fails.")
        self.failed_build()
        self.converted.clear()
        self.write(7, "Changed after it.")
        ix, info = self.refresh()
        self.assertEqual(self.converted, ["note07.md"])
        self.assertEqual((info["docs_changed"], info["docs_unchanged"]), (1, N_DOCS - 1))
        self.assertTrue(info["build_retried"])
        self.assertFalse(ix.build_marker().exists())
        self.assert_corpus_matches_the_sources()

    def test_a_converted_file_that_is_not_the_manifests_is_converted_again(self):
        def unreadable(path):
            path.write_text("other text")
            path.chmod(0)
        damage = {
            "edited": lambda p: p.write_text(p.read_text().replace("lapwing", "curlew")),
            "truncated": lambda p: p.write_text(p.read_text()[:9]),
            "emptied": lambda p: p.write_text(""),
            "deleted": Path.unlink,
            "not text": lambda p: p.write_bytes(b"\xff\xfe\x00"),
            "unreadable": unreadable,
        }
        for name, harm in damage.items():
            with self.subTest(name):
                self.fail_an_addition()
                self.assertTrue(self.additive_only())
                harm(self.corpus_file(5))
                self.failed_build()
                self.assertEqual(self.converted, ["note05.md"])
                self.assertFalse(self.additive_only())      # search refuses until a build succeeds
                self.refresh()
                self.assertEqual(self.converted, ["note05.md"])
                self.assert_corpus_matches_the_sources()
                (self.notes / "added.md").unlink()
                self.refresh()
                self.converted.clear()

    def test_a_link_in_place_of_a_converted_file_is_never_written_through(self):
        self.fail_an_addition()
        outside = self.notes.parent / "outside.md"
        shutil.copyfile(self.corpus_file(5), outside)       # the right text, in the wrong place
        self.corpus_file(5).unlink()
        self.corpus_file(5).symlink_to(outside)
        before = outside.read_text()
        with self.assertRaisesRegex(ValueError, "passes through the symbolic link .*note05.md"):
            self.refresh()
        self.assertEqual(outside.read_text(), before)
        self.corpus_file(5).unlink()                    # what the message asks for
        self.refresh()
        self.assert_corpus_matches_the_sources()

    def test_an_entry_without_the_hash_of_its_text_is_converted_again(self):
        self.fail_an_addition()
        doc = json.loads(self.manifest.read_text())
        for i in (1, 2):
            del doc["files"][doc_corpus.manifest_key(self.source(i))]["text_sha"]
        self.manifest.write_text(json.dumps(doc))
        self.refresh()
        self.assertEqual(sorted(self.converted), ["note01.md", "note02.md"])
        self.assertTrue(all(e["text_sha"] for e in self.entries().values()))

    def test_two_failed_builds_in_a_row_convert_nothing_and_keep_what_the_first_run_recorded(self):
        for additive in (True, False):
            with self.subTest(additive=additive):
                if additive:
                    self.fail_an_addition()
                else:
                    self.write(3, "Edited, so the old index holds text that is gone.")
                    self.failed_build()
                    self.converted.clear()
                for _ in range(2):
                    self.failed_build()
                    self.assertEqual((self.converted, self.additive_only()), ([], additive))
                    self.assertTrue(self.ix.index_file.exists())
                self.refresh()
                self.assertEqual(self.converted, [])

    def test_full_converts_every_document_also_after_a_failed_build(self):
        self.fail_an_addition()
        self.refresh(full=True)
        self.assertEqual(len(self.converted), N_DOCS + 1)

    def test_a_document_that_left_the_index_is_removed(self):
        self.fail_an_addition()
        self.source(4).rename(self.notes / "roster.md")
        self.source(6).unlink()
        ix, info = self.refresh()
        self.assertEqual((self.converted, info["docs_removed"]), ([], 2))
        self.assertFalse(self.corpus_file(4).exists() or self.corpus_file(6).exists())
        self.assertFalse((self.corpus_file(4).parent / "roster.md").exists())

    def test_a_document_that_cannot_be_read_does_not_keep_a_wrong_converted_file(self):
        self.fail_an_addition()
        self.corpus_file(5).write_text("other text")
        os.utime(self.source(5), (1, 1))
        with mock.patch.object(doc_corpus, "hydrate", lambda p: p != self.source(5)):
            self.refresh()
        self.assertFalse(self.corpus_file(5).exists())
        self.refresh()
        self.assert_corpus_matches_the_sources()


    def test_a_source_replaced_by_text_of_the_same_length_and_time_is_converted(self):
        self.fail_an_addition()
        self.replace_unseen(5, "lapwing", "redacts")
        self.failed_build()
        self.assertEqual(self.converted, ["note05.md"])
        self.assertFalse(self.additive_only())
        self.assert_corpus_matches_the_sources()
        self.refresh()
        self.assertEqual(self.converted, ["note05.md"])

    def test_a_cloud_only_source_is_not_read_to_compare_it(self):
        self.fail_an_addition()
        with mock.patch.object(doc_corpus, "cloud_only", return_value=True) as asked, \
                mock.patch.object(doc_corpus, "hydrate") as download:
            self.refresh()
        self.assertEqual(asked.call_count, N_DOCS + 1)
        download.assert_not_called()
        self.assertEqual(self.converted, [])

    def test_an_unreadable_source_that_looks_unchanged_keeps_its_converted_file(self):
        self.fail_an_addition()
        self.source(5).chmod(0)
        ix, info = self.refresh()
        self.assertEqual((self.converted, info["docs_unchanged"]), ([], N_DOCS + 1))
        self.source(5).chmod(0o600)
        self.assert_corpus_matches_the_sources()


class AfterAKilledRun(Case):
    def test_a_source_changed_back_replaces_what_the_killed_run_wrote(self):
        for same_time in (True, False):
            with self.subTest(same_time=same_time):
                text, st = self.source(5).read_text(), self.source(5).stat()
                self.write(5, "A passage taken back later.")
                self.killed_before_the_manifest()
                self.assertIn("taken back", self.corpus_file(5).read_text())
                self.source(5).write_text(text)
                if same_time:
                    os.utime(self.source(5), ns=(st.st_atime_ns, st.st_mtime_ns))
                self.refresh()
                self.assertEqual(self.converted, ["note05.md"])
                self.assert_corpus_matches_the_sources()
                self.converted.clear()

    def test_rules_that_changed_convert_every_document(self):
        allow = refresh.CONFIG_ROOT / "demo" / "allow.yaml"
        old = allow.read_text()
        self.write(5, "Write to alex@example.org.")
        self.killed_before_the_manifest()
        self.assertNotIn("alex@example.org", self.corpus_file(5).read_text())
        allow.write_text(old + "emails: [alex@example.org]\n")
        self.killed_before_the_manifest()               # wrote every file under the new rules
        self.assertIn("alex@example.org", self.corpus_file(5).read_text())
        with self.subTest("the new rules stay"):
            state = shutil.copytree(self.ix.dir, self.ix.dir.parent / "copy")
            self.refresh()
            self.assertEqual(len(self.converted), N_DOCS)
            shutil.rmtree(self.ix.dir)
            state.rename(self.ix.dir)
            self.converted.clear()
        with self.subTest("the old rules come back"):
            allow.write_text(old)
            self.refresh()
            self.assertEqual(self.converted, ["note05.md"])
            self.assertNotIn("alex@example.org", self.corpus_file(5).read_text())


class ConvertedUnderOtherRules(Case):
    """`index file` converts one document under the rules of that moment; the rules then change back."""

    def setUp(self):
        super().setUp()
        self.allow = refresh.CONFIG_ROOT / "demo" / "allow.yaml"
        self.strict = self.allow.read_text()
        self.loose = self.strict + "emails: [alex@example.org]\n"
        self.write(5, "Write to alex@example.org.")
        self.refresh()
        self.assertNotIn("alex@example.org", self.corpus_file(5).read_text())
        self.allow.write_text(self.loose)
        self.assertEqual(self.index_file_now(self.source(5))["reconverted"], ["notes/note05.md"])
        self.assertIn("alex@example.org", self.corpus_file(5).read_text())
        self.converted.clear()

    def assert_scrubbed_again(self):
        self.assertEqual(self.converted, ["note05.md"])
        self.assertNotIn("alex@example.org", self.corpus_file(5).read_text())
        self.assertNotIn("alex@example.org", self.manifest.read_text())

    def test_the_next_refresh_converts_it_again_and_only_it(self):
        self.allow.write_text(self.strict)
        self.refresh()
        self.assert_scrubbed_again()
        self.refresh()
        self.assertEqual(self.converted, ["note05.md"])

    def test_so_does_the_refresh_after_an_unfinished_one(self):
        self.allow.write_text(self.strict)
        with mock.patch.object(doc_corpus, "convert_docs", side_effect=Killed), self.assertRaises(Killed):
            self.refresh(full=True)
        self.ix.write_build_marker({"build_id": "b", "fingerprint": "f"})
        self.refresh()
        self.assert_scrubbed_again()

    def test_so_does_index_file_itself(self):
        self.allow.write_text(self.strict)
        self.assertEqual(self.index_file_now(self.source(5))["reconverted"], ["notes/note05.md"])
        self.assert_scrubbed_again()
        self.refresh()
        self.assertEqual(self.converted, ["note05.md"])

    def test_filing_another_document_under_the_current_rules_does_not_hide_it(self):
        self.allow.write_text(self.strict)
        self.write(6, "Another passage.")
        self.index_file_now(self.source(6))
        self.converted.clear()
        self.refresh()
        self.assert_scrubbed_again()

    def test_the_old_database_goes_when_the_build_without_it_fails(self):
        """The database was built after the rules changed back, and still holds the document."""
        self.allow.write_text(self.strict)
        self.write(6, "Another passage.")
        self.index_file_now(self.source(6))
        with mock.patch.object(refresh.Index, "built_under_other_rules", return_value=False):
            self.failed_build()
        self.assertFalse(self.ix.index_file.exists())

    def test_it_is_not_held_while_its_folder_is_missing(self):
        self.allow.write_text(self.strict)
        away = self.notes.with_name("away")
        self.notes.rename(away)
        ix, info = self.refresh()
        self.assertFalse(self.corpus_file(5).exists())
        self.assertEqual((info["docs_held"], info["docs_removed"]), (N_DOCS - 1, 1))
        away.rename(self.notes)
        self.refresh()
        self.assert_scrubbed_again()

    def test_when_the_new_rules_stay_every_document_is_converted_once(self):
        self.refresh()
        self.assertEqual(len(self.converted), N_DOCS)
        self.assertIn("alex@example.org", self.corpus_file(5).read_text())
        self.refresh()
        self.assertEqual(len(self.converted), N_DOCS)

    def test_changed_conversion_options_count_as_other_rules(self):
        self.allow.write_text(self.strict)
        self.refresh()
        self.entry["doc_options"] = {"row_cap": 7}
        self.index_file_now(self.source(5))
        self.converted.clear()
        del self.entry["doc_options"]
        self.refresh()
        self.assertEqual(self.converted, ["note05.md"])


class FiledOverAnotherDocument(Case):
    """Two sources whose names are scrubbed to one spelling: `index file` can give one of them the
    corpus path the other holds."""

    def setUp(self):
        super().setUp()
        found = [self.notes / (name + ".md") for name in ("plan alex@example.org", "plan bo@example.org")]
        self.first, self.second = sorted(found, key=doc_corpus.manifest_key)    # paths go in key order
        self.shared = self.corpus_file(0).with_name("plan [email].md")

    def text(self, path, words):
        path.write_text("# Plan\n\n%s\n" % words)

    def test_text_filed_under_other_rules_does_not_stay_there(self):
        allow = refresh.CONFIG_ROOT / "demo" / "allow.yaml"
        strict, address = allow.read_text(), self.first.name.split()[1][:-len(".md")]
        self.text(self.first, "The first plan.")
        self.text(self.second, "Ask %s." % address)
        self.refresh()
        allow.write_text(strict + "emails: [%s]\n" % address)
        self.index_file_now(self.second)
        self.assertIn(address, self.shared.read_text())
        allow.write_text(strict)
        self.refresh()
        self.assertEqual(self.shared.read_text(), "# Plan\n\nThe first plan.\n")
        for path in self.shared.parent.iterdir():
            self.assertNotIn(address, path.name + path.read_text())

    def test_text_of_a_document_removed_since_does_not_stay_there(self):
        self.text(self.second, "The second plan.")
        self.refresh()
        self.text(self.first, "Withdrawn later.")
        self.index_file_now(self.first)
        self.assertIn("Withdrawn", self.shared.read_text())
        self.first.unlink()
        self.refresh()
        self.assertEqual(self.shared.read_text(), "# Plan\n\nThe second plan.\n")


class ConvertedFileNames(Case):
    """A converted file keeps the case of its source's extension, as the engine accepts it."""

    def setUp(self):
        super().setUp()
        for i in range(N_DOCS):
            self.source(i).unlink()
        self.guide = self.notes / "Guide.MD"
        self.guide.write_text("# Guide\n\n%s\n" % ("The hide opens at dawn. " * 20))
        self.entry["docs"][0]["include"] = ["**/*.MD", "**/*.md"]
        self.out = self.corpus_file(0).with_name("Guide.MD")

    def names(self):
        return sorted(p.name for p in self.out.parent.iterdir())

    def test_an_index_of_only_such_files_is_built_and_keeps_its_database(self):
        for fresh in (True, False):
            ix, info = self.refresh()
            self.assertEqual((self.names(), info["built"]), (["Guide.MD"], fresh))
            self.assertTrue(ix.index_file.exists())

    def test_forgetting_a_session_keeps_the_database(self):
        ix, _ = self.refresh()
        ix.forget("aa11bb22-0000-4000-8000-000000000001")
        self.assertTrue(ix.index_file.exists())

    def test_the_sweep_removes_one_whose_source_is_gone(self):
        self.refresh()
        self.guide.unlink()
        (self.notes / "other.md").write_text("# Other\n\nA second hide.\n")
        ix, info = self.refresh()
        self.assertEqual((self.names(), info["docs_removed"]), (["other.md"], 1))

    def test_the_check_for_missing_documents_counts_them(self):
        ix, _ = self.refresh()
        self.assertTrue(ix.docs_expected_to_chunk(ix.dir / "corpus" / "docs"))

    def test_a_file_stored_under_another_case_of_its_name_is_kept(self):
        """A file system that ignores case keeps the old spelling when a file is written over."""
        ix, _ = self.refresh()
        lower = self.out.with_name("guide.md")
        if not lower.exists():
            self.skipTest("the file system tells names apart by case")
        self.guide.rename(self.notes / "guide.md")
        self.refresh()
        self.out.rename(self.out.with_name("moved"))
        self.out.with_name("moved").rename(self.out)
        self.assertEqual(self.names(), ["Guide.MD"])
        ix, info = self.refresh()
        self.assertEqual((self.names(), info["docs_removed"]), (["Guide.MD"], 0))

    def test_a_folder_named_like_a_document_is_not_a_converted_file(self):
        folder = self.notes / "parts.md"
        folder.mkdir()
        (folder / "one.md").write_text("# One\n\nA hide by the marsh.\n")
        ix, info = self.refresh()
        self.assertEqual(self.names(), ["Guide.MD", "parts.md"])


class DroppedByTheScan(Case):
    def setUp(self):
        scan = privacy_scan.Scanner.scan_groups

        def scan_groups(scanner, groups, *a, **kw):
            return [(f, c, "anon-id-pairing" if any("PAIRME" in t for t in f) else d)
                    for f, c, d in scan(scanner, groups, *a, **kw)]
        p = mock.patch.object(privacy_scan.Scanner, "scan_groups", scan_groups)
        p.start()
        self.addCleanup(p.stop)
        super().setUp()

    def test_a_dropped_document_stays_out_and_is_not_converted_again(self):
        self.write(5, "PAIRME")
        self.failed_build()
        self.assertFalse(self.corpus_file(5).exists())
        self.converted.clear()
        ix, info = self.refresh()
        self.assertEqual(self.converted, [])
        self.assertIn(["note05.md", "dropped: anon-id-pairing"], info["doc_skipped"])

    def test_a_file_the_killed_run_wrote_for_a_dropped_document_is_removed(self):
        self.write(5, "PAIRME")
        self.refresh()
        text = self.source(5).read_text()
        self.write(5, "Harmless for a while.")
        self.killed_before_the_manifest()
        self.assertTrue(self.corpus_file(5).exists())
        self.source(5).write_text(text)
        self.refresh()
        self.assertEqual(self.converted, ["note05.md"])
        self.assertFalse(self.corpus_file(5).exists())

    def test_the_old_database_goes_when_the_run_after_a_killed_drop_fails(self):
        self.write(5, "PAIRME")
        database = self.ix.index_file.read_bytes()
        with mock.patch.object(refresh.Index, "build_if", side_effect=Killed), self.assertRaises(Killed):
            self.refresh()
        self.ix.index_file.write_bytes(database)        # a real SIGKILL leaves it in place
        self.converted.clear()
        self.failed_build()
        self.assertEqual(self.converted, [])
        self.assertFalse(self.ix.index_file.exists())

    def test_a_dropped_source_replaced_unseen_is_converted_after_a_failed_build(self):
        self.write(5, "PAIRME")
        self.refresh()
        self.write(6, "Changed.")
        self.failed_build()
        self.converted.clear()
        self.replace_unseen(5, "PAIRME", "benign")
        self.refresh()
        self.assertEqual(self.converted, ["note05.md"])
        self.assertTrue(self.corpus_file(5).exists())

    def test_an_old_drop_does_not_cost_the_database_when_an_addition_fails(self):
        self.write(5, "PAIRME")
        self.refresh()
        (self.notes / "added.md").write_text("# Added\n\nA new hide by the marsh.\n")
        for _ in range(2):
            self.failed_build()
        self.assertTrue(self.ix.index_file.exists())

    def test_an_index_whose_documents_are_all_dropped_has_nothing_to_build(self):
        for i in range(N_DOCS):
            self.write(i, "PAIRME")
        for _ in range(3):
            ix, info = self.refresh(fail=True)          # a build of an empty corpus would fail
            self.assertFalse(info["built"] or ix.index_file.exists() or ix.build_marker().exists())
        self.write(5, "Harmless again.")
        self.assertTrue(self.refresh()[1]["built"])


class AfterAFinishedRun(Case):
    def test_no_converted_file_and_no_unchanged_source_is_read(self):
        self.write(5, "Edited.")
        with mock.patch.object(doc_corpus, "converted_file_intact") as check, \
                mock.patch.object(doc_corpus, "sha1_file", wraps=doc_corpus.sha1_file) as sha:
            self.refresh()
        check.assert_not_called()
        self.assertEqual([c.args[0].name for c in sha.call_args_list], ["note05.md"])
        self.assertEqual(self.converted, ["note05.md"])


if __name__ == "__main__":
    unittest.main()
