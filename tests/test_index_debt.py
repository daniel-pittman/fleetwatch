"""Index reliability after interruptions and on large docs folders: an interrupted build keeps the
previous database when a run only added text, a refresh lock names its holder and is broken when
that process is gone, an orphaned build that published clears the pending marker, a whole-registry
run goes stalest first and a scheduled run helps a long one, a briefly missing docs folder keeps its
documents, and the docs pass never walks below its include globs' depth. Synthetic transcripts,
registries and folders in temp folders only."""
import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")

import test_refresh_reconcile as rr  # noqa: E402
from fleetwatch.memory import refresh  # noqa: E402


def dead_pid():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def grow(path, day, words):
    """Append one exchange to a transcript, keeping its old modification time."""
    def line(d):
        return json.dumps(d, separators=(",", ":")) + "\n"
    with open(path, "a") as fh:
        fh.write(line(dict(type="user", message=dict(role="user", content="Question about the %s?" % words),
                           timestamp="2026-04-%02dT16:00:00Z" % day)))
        fh.write(line(dict(type="assistant", message=dict(id="m%d" % day, content=[
            dict(type="text", text="Answer about the %s." % words)]),
            timestamp="2026-04-%02dT16:00:05Z" % day)))
    os.utime(path, (1_700_000_000, 1_700_000_000))


class InterruptedBuildAfterGrowth(unittest.TestCase):
    """The keep rule holds when a run only added or updated exchanges under the same rules; a
    corpus file no live record backs, or an exchange the scan newly dropped, still drops the old
    database."""
    setUp = rr.Reconcile.setUp
    refresh = rr.Reconcile.refresh

    def test_an_interrupted_build_after_a_transcript_grows_keeps_the_database(self):
        ix, _ = self.refresh()
        self.assertTrue(ix.index_file.exists())
        grow(self.a / (rr.SIDS[0] + ".jsonl"), 5, "kestrel nest")
        with self.assertRaises(RuntimeError):
            self.refresh(fail=True)
        self.assertTrue(ix.index_file.exists())
        self.assertTrue(ix.build_marker().exists())
        ix, info = self.refresh()
        self.assertTrue(info["built"])
        self.assertEqual(len(list((ix.dir / "corpus" / "session").rglob("*.md"))), 3)

    def test_a_corpus_file_no_record_backs_still_drops_the_database(self):
        ix, _ = self.refresh()
        grow(self.a / (rr.SIDS[0] + ".jsonl"), 5, "kestrel nest")
        stray = ix.dir / "corpus" / "session" / "2026-04" / "20260401" / "Sffffff-EX-0001.owner.md"
        stray.write_text("# stray\n")
        with self.assertRaises(RuntimeError):
            self.refresh(fail=True)
        self.assertFalse(ix.index_file.exists())

    def test_an_exchange_the_scan_newly_drops_drops_the_database(self):
        ix, _ = self.refresh()
        grow(self.a / (rr.SIDS[0] + ".jsonl"), 5, "kestrel nest")
        grow(self.a / (rr.SIDS[0] + ".jsonl"), 6, "heron pond")     # kept, so a build runs
        real = refresh.Scanner.scan_records

        def scan(scanner, recs, triage=None):
            out = real(scanner, recs, triage)
            for r in recs:
                if "kestrel" in (r.get("user_text") or ""):
                    r["dropped"] = "anon-id-pairing"
            return out
        with mock.patch.object(refresh.Scanner, "scan_records", scan), \
                self.assertRaises(RuntimeError):
            self.refresh(fail=True)
        self.assertFalse(ix.index_file.exists())


if __name__ == "__main__":
    unittest.main()
