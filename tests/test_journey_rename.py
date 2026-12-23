"""Journey J3: a session whose name differs by one character from a stopped session's.

`Build API` writes and stops. A different session named `Build-API` (the same file name) writes:
it must not take over the stopped session's file. Then the stopped session's own ID, renamed to
`Build-API`, writes: that is the same session, so it passes, and nothing is lost. Plan row L1-09
and the plan's "A session renamed by one character" recovery path.
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from tests.fixtures.messy import harness as H  # noqa: E402
from tests.fixtures.messy import status_corpus as C  # noqa: E402

S1, S2, S3 = H.AAAA, H.BBBB, H.CCCC
FILE = "build-api.json"
QUESTION = "Which base image should the build use?"
TODO = {"what": "Pin the build image digest", "due": "2027-01-08", "kind": "todo"}


class RenameOntoStopped(unittest.TestCase):
    def setUp(self):
        self.h = H.Home(self)
        first = self.h.as_session(C.NAME_SPACE, S1, "write-status", payload={
            "working_on": "the build pipeline", "questions": [QUESTION], "upcoming": [TODO]})
        self.assertEqual(first.returncode, 0, first.stderr)
        self.h.record(C.NAME_SPACE, S1, H.DEAD_PID)          # Build API has stopped
        self.stopped = (self.h.status / FILE).read_bytes()

    def text(self, result):
        return result.stdout + result.stderr

    def items(self, doc):
        return C.question_texts(doc), [x.get("what") for x in doc.get("upcoming") or () if isinstance(x, dict)]

    def test_one_character_rename_is_refused_then_the_real_owner_passes(self):
        # The likely mistake's pre-commit check: a dry run shows the refusal and writes nothing.
        dry = self.h.as_session(C.NAME_DASH, S2, "write-status", "--dry-run",
                                payload={"working_on": "a different build"})
        self.assertEqual((self.h.status / FILE).read_bytes(), self.stopped)
        claimed = False
        if dry.returncode == 0:
            try:
                doc = json.loads(dry.stdout)
            except ValueError:
                doc = {}
            claimed = doc.get("sessionId") == S2 and QUESTION in C.question_texts(doc)
        self.assertFalse(claimed, "the dry run shows Build-API claiming Build API's file:\n" + dry.stdout)

        other = self.h.as_session(C.NAME_DASH, S2, "status", "working-on", "a different build")
        self.assertNotIn("took over", self.text(other))
        stored = self.h.read_status(FILE)
        self.assertEqual(stored["sessionId"], S1, "Build-API must not take over the stopped Build API file")
        self.assertIn(QUESTION, C.question_texts(stored))
        for path in self.h.status.glob("*.json"):
            doc = json.loads(path.read_text())
            if doc.get("sessionId") == S2:
                self.assertNotIn(QUESTION, C.question_texts(doc), "the stopped session's items moved")

        # The same session ID, renamed by one character, is the same session: it passes.
        same = self.h.as_session(C.NAME_DASH, S1, "status", "working-on", "the build pipeline, renamed")
        self.assertEqual(same.returncode, 0, self.text(same))
        mine = [json.loads(p.read_text()) for p in self.h.status.glob("*.json")]
        mine = [d for d in mine if d.get("sessionId") == S1]
        self.assertEqual(len(mine), 1)
        questions, todos = self.items(mine[0])
        self.assertEqual(mine[0]["session"], C.NAME_DASH)
        self.assertIn(QUESTION, questions, "nothing is lost")
        self.assertIn(TODO["what"], todos, "nothing is lost")

    def test_backout_after_a_takeover_restores_or_says_it_cannot(self):
        # A same-name session with a new ID takes the stopped file over (the ordinary takeover),
        # then the person tries the named backout.
        taken = self.h.as_session(C.NAME_SPACE, S3, "status", "working-on", "a new build session")
        self.assertEqual(taken.returncode, 0, self.text(taken))
        restore = self.h.cli("prune", "--restore", C.NAME_SPACE)
        files = [json.loads(p.read_text()) for p in self.h.status.glob("*.json")]
        restored = any(d.get("sessionId") == S1 and QUESTION in C.question_texts(d) for d in files)
        kept = any(QUESTION in C.question_texts(d) for d in files)
        self.assertTrue(kept, "the takeover lost the stopped session's question")
        if restored:
            self.assertEqual(restore.returncode, 0, self.text(restore))
        else:
            self.assertEqual(restore.returncode, 1, self.text(restore))
            self.assertIn("no pruned status file for " + C.NAME_SPACE, self.text(restore))


if __name__ == "__main__":
    unittest.main()
