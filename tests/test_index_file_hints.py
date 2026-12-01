"""The messages `fleetwatch index file` prints when it will not index a path."""
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")

from fleetwatch.memory import refresh  # noqa: E402


class Hint(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = Path(t.name).resolve()

    def hint(self, name):
        f = self.dir / name
        f.write_text("x")
        return refresh.not_selected_hint(["index-now", "idx", str(f)])

    def test_the_hint_glob_keeps_the_files_own_suffix(self):
        self.assertIn("--include '**/*.PDF'", self.hint("Report.PDF"))
        self.assertIn("--include '**/*.md'", self.hint("note.md"))

    def test_a_file_without_a_suffix_falls_back_to_md(self):
        self.assertIn("--include '**/*.md'", self.hint("README"))


if __name__ == "__main__":
    unittest.main()
