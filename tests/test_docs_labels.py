"""Docs labels: a label accepted before the one-path-part rule still refreshes."""
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")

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


if __name__ == "__main__":
    unittest.main()
