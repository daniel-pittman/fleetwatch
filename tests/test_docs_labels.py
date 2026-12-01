"""Docs labels: a label accepted before the one-path-part rule still refreshes, and a default label
the rule refuses says how to fix it."""
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")

from fleetwatch import index_cli, indexes  # noqa: E402
from fleetwatch.memory import doc_corpus  # noqa: E402


class Labels(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = Path(t.name).resolve()
        (self.dir / "docs").mkdir()
        (self.dir / "docs" / "a.md").write_text("hello\n")

    def spec(self, label):
        return {"path": str(self.dir / "docs"), "label": label, "include": ["**/*.md"]}

    def test_a_label_with_a_separator_is_migrated_not_refused(self):
        for old, new in (("notes/2026", "notes-2026"), ("a\\b", "a-b")):
            found = list(doc_corpus.discover(self.spec(old)))
            self.assertEqual([(lab, str(rel)) for _p, lab, rel in found], [(new, "a.md")], old)

    def test_a_label_that_cannot_be_migrated_is_still_refused(self):
        for bad in ("..", "/", "a/..", "/abs"):
            with self.assertRaises(ValueError, msg=bad):
                list(doc_corpus.discover(self.spec(bad)))

    def test_a_default_label_with_dots_tells_the_user_to_pass_label(self):
        odd = self.dir / "v1..2"
        odd.mkdir()
        with self.assertRaises(indexes.IndexesError) as cm:
            index_cli._docs_entries([str(odd)], None, None, single_label=None)
        self.assertIn("--label", str(cm.exception))

    def test_a_label_the_user_gave_is_not_told_to_pass_label_again(self):
        odd = self.dir / "docs"
        with self.assertRaises(indexes.IndexesError) as cm:
            index_cli._docs_entries([str(odd)], None, ["a..b"])
        self.assertNotIn("pass --label", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
