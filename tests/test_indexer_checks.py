"""Runs the indexer check scripts in tests/indexer_checks as subprocesses.

Each script is a standalone check that exits 1 on failure and executes at import time, so
unittest discovery cannot import it; a subprocess keeps the script runnable on its own. Exit
77 means a program the check needs is missing, and is reported as a skip.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SKIP_EXIT = 77      # a check script's exit code for "a program it needs is missing"


class IndexerChecks(unittest.TestCase):
    def run_check(self, name):
        env = dict(os.environ, FLEETWATCH_NO_MIGRATE="1",
                   PYTHONPATH=REPO + os.pathsep + os.environ.get("PYTHONPATH", ""))
        p = subprocess.run([sys.executable, os.path.join(HERE, "indexer_checks", name + ".py")],
                           capture_output=True, text=True, env=env, cwd=REPO)
        if p.returncode == SKIP_EXIT:
            self.skipTest("; ".join(ln for ln in p.stdout.splitlines() if ln.startswith("skip:")))
        self.assertEqual(p.returncode, 0, "%s failed:\n%s\n%s" % (name, p.stdout[-3000:], p.stderr[-2000:]))

    def test_tagger(self):
        self.run_check("tagger")

    def test_scrub_controls(self):
        self.run_check("scrub_controls")

    def test_doc_formats(self):
        self.run_check("doc_formats")

    def test_doc_formats_uses_the_standin_by_default(self):
        with tempfile.TemporaryDirectory() as bindir:
            installed = Path(bindir, "soffice")
            installed.write_text("#!/bin/sh\nexit 99\n")
            installed.chmod(0o755)
            p = self._run_doc_formats(bindir, FLEETWATCH_TEST_REAL_SOFFICE="",
                                      FLEETWATCH_DOC_TOOLS_ABSENT="pandoc tesseract",
                                      FLEETWATCH_REQUIRE_DOC_TOOLS="1")
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn("ok    sheet.ods: sheets and rows", p.stdout)
            self.assertIn("ok    deck.odp: slide headings, body, notes", p.stdout)
            self.assertIn("ok    formulas converted with computed values after recalculation", p.stdout)

    def test_doc_formats_skips_per_missing_program_unless_required(self):
        script = os.path.join(HERE, "indexer_checks", "doc_formats.py")
        with tempfile.TemporaryDirectory() as empty:
            env = dict(os.environ, PATH=empty, FLEETWATCH_NO_MIGRATE="1",
                       FLEETWATCH_TEST_REAL_SOFFICE="1",
                       PYTHONPATH=REPO + os.pathsep + os.environ.get("PYTHONPATH", ""))
            env.pop("FLEETWATCH_REQUIRE_DOC_TOOLS", None)
            p = subprocess.run([sys.executable, script], capture_output=True, text=True, env=env, cwd=REPO)
            self.assertEqual(p.returncode, SKIP_EXIT, p.stdout + p.stderr)
            skips = [ln for ln in p.stdout.splitlines() if ln.startswith("skip:")]
            self.assertEqual([ln.split()[1] for ln in skips], ["pandoc", "soffice", "tesseract"])
            env["FLEETWATCH_REQUIRE_DOC_TOOLS"] = "1"
            p = subprocess.run([sys.executable, script], capture_output=True, text=True, env=env, cwd=REPO)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)

    def _run_doc_formats(self, path_dir, **extra):
        script = os.path.join(HERE, "indexer_checks", "doc_formats.py")
        env = dict(os.environ, PATH=path_dir, FLEETWATCH_NO_MIGRATE="1",
                   FLEETWATCH_TEST_REAL_SOFFICE="1",
                   PYTHONPATH=REPO + os.pathsep + os.environ.get("PYTHONPATH", ""))
        env.pop("FLEETWATCH_REQUIRE_DOC_TOOLS", None)
        env.pop("FLEETWATCH_DOC_TOOLS_ABSENT", None)
        env.update(extra)
        return subprocess.run([sys.executable, script], capture_output=True, text=True, env=env, cwd=REPO)

    def test_doc_formats_absent_variable_excuses_only_the_programs_it_names(self):
        real = {t: shutil.which(t) for t in ("pandoc", "tesseract")}
        with tempfile.TemporaryDirectory() as bindir:
            for tool in ("pandoc", "tesseract"):
                exe = os.path.join(bindir, tool)
                if real[tool]:
                    os.symlink(real[tool], exe)
                else:
                    with open(exe, "w") as fh:
                        fh.write("#!/bin/sh\n")
                    os.chmod(exe, 0o755)
            required = {"FLEETWATCH_REQUIRE_DOC_TOOLS": "1"}
            # unnamed: required, so it fails
            p = self._run_doc_formats(bindir, **required)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            # a different program named: soffice is still required
            p = self._run_doc_formats(bindir, FLEETWATCH_DOC_TOOLS_ABSENT="pandoc", **required)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            if all(real.values()):
                # soffice is the only missing program and it is excused: run the rest (with or without REQUIRE)
                for extra in (required, {}):
                    p = self._run_doc_formats(bindir, FLEETWATCH_DOC_TOOLS_ABSENT="soffice", **extra)
                    self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                    self.assertIn("skip: soffice is not on PATH", p.stdout)
                    self.assertIn("ok    docx: H1 stem", p.stdout)
                    self.assertIn("ok    image OCR with ocr on", p.stdout)
                    self.assertIn("ok    eml:", p.stdout)
                    self.assertNotIn("doc via soffice", p.stdout)
                    self.assertNotIn("sheet.ods:", p.stdout)
        with tempfile.TemporaryDirectory() as empty:
            # tesseract and pandoc missing too and not named: fails when required, skips otherwise
            p = self._run_doc_formats(empty, FLEETWATCH_DOC_TOOLS_ABSENT="soffice",
                                      FLEETWATCH_REQUIRE_DOC_TOOLS="1")
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            p = self._run_doc_formats(empty, FLEETWATCH_DOC_TOOLS_ABSENT="soffice")
            self.assertEqual(p.returncode, SKIP_EXIT, p.stdout + p.stderr)
            # all three missing and all three excused (comma and space separators): pure-Python checks still run
            for extra in ({"FLEETWATCH_REQUIRE_DOC_TOOLS": "1"}, {}):
                p = self._run_doc_formats(empty, FLEETWATCH_DOC_TOOLS_ABSENT="pandoc, soffice tesseract", **extra)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertIn("ok    eml:", p.stdout)
                self.assertIn("ok    book.xlsx: sheets and rows", p.stdout)
                self.assertNotIn("docx: H1 stem", p.stdout)
                self.assertNotIn("image OCR with ocr on", p.stdout)
                self.assertNotIn("doc via soffice", p.stdout)


if __name__ == "__main__":
    unittest.main()
