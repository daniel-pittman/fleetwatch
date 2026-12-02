"""The add-time never-index check sees through a glob's character classes."""
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")

from fleetwatch import indexes  # noqa: E402


class CharacterClasses(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = Path(t.name).resolve() / "docs"
        for rel in ("grades/a.md", "notes/b.MD", "roster-2026.md"):
            f = self.dir / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("x")

    def test_a_class_that_spells_a_never_index_folder_is_refused(self):
        for g in ("[g]rades/**", "[g]rades/*.md", "gr[a]des/**/*.md"):
            self.assertIn("never indexed", indexes.docs_path_problem(self.dir, [g]) or "", g)

    def test_a_class_that_spells_a_never_index_file_is_refused(self):
        self.assertIn("never indexed", indexes.docs_path_problem(self.dir, ["[r]oster-*.md"]) or "")

    def test_a_class_over_ordinary_files_is_accepted(self):
        for g in ("**/*.[mM][dD]", "notes/[a-c].*"):
            self.assertIsNone(indexes.docs_path_problem(self.dir, [g]), g)

    def test_a_class_that_cannot_be_expanded_is_refused(self):
        for g in ("[!x]rades/**", "[a-z][a-z][a-z]/**", "grades/[]/*.md", "grades/[z-a]/*.md"):
            self.assertIn("character class", indexes.docs_path_problem(self.dir, [g]) or "", g)

    def test_empty_or_reversed_class_returns_none(self):
        for g in ("[]", "grades/[]/*.md", "[z-a]", "grades/[z-a]/*.md", "grades/[a-bz-a]/*.md"):
            self.assertIsNone(indexes.expand_classes(g), g)

    def test_refusal_explains_which_character_class_problem_it_found(self):
        for glob, reason in (("[]/*.md", "empty character class"),
                             ("[z-a]/*.md", "reversed range in a character class"),
                             ("[!x]/*.md", "negated character class"),
                             ("[a-z][a-z]/*.md", "too many character class spellings")):
            with self.subTest(glob=glob):
                self.assertIn(reason, indexes.docs_path_problem(self.dir, [glob]) or "")

    def test_expansion_spells_ranges_and_dedupes(self):
        self.assertEqual(indexes.expand_classes("[a-c]x[mM]"), ["axm", "axM", "bxm", "bxM", "cxm", "cxM"])
        self.assertEqual(indexes.expand_classes("[gg]"), ["g"])


if __name__ == "__main__":
    unittest.main()
