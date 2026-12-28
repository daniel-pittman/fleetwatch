"""After a refresh that did not finish, the documents step converts only a document whose source
changed or whose converted file is not what the manifest says."""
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
        shutil.copy(self.corpus_file(5), outside)       # the right text, in the wrong place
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
    def test_no_converted_file_is_read(self):
        self.write(5, "Edited.")
        with mock.patch.object(doc_corpus, "converted_file_intact") as check:
            self.refresh()
        check.assert_not_called()
        self.assertEqual(self.converted, ["note05.md"])


if __name__ == "__main__":
    unittest.main()
