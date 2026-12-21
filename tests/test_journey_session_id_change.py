"""Journey J4: a session continues under a new session ID while it still owns indexes.

Session aaaa owns an unprotected and a protected index, then continues as bbbb by /login. bbbb
writes status, reads what fleetwatch tells it, searches, runs the commands it was given, and
writes again. A third session cccc carries a forged continuation record and does the same.
Everything runs through the real CLI in a temp HOME. Requirements: issue #154 and its maintainer
comment; plan rows L1-26 to L1-32.
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from tests.fixtures.messy import harness as H  # noqa: E402
from tests.fixtures.messy import status_corpus as C  # noqa: E402

try:
    import yaml  # noqa: F401
except ImportError:
    yaml = None

NAME = "Widget Docs"
THIRD = "Widget Archive"


@unittest.skipIf(yaml is None, "the index registry needs PyYAML")
class SessionIdChange(unittest.TestCase):
    def setUp(self):
        self.h = H.Home(self, settings=C.SETTINGS)
        C.registry(self.h)
        self.h.record(NAME, H.AAAA, H.DEAD_PID)               # aaaa has stopped
        self.h.transcript(H.AAAA, [C.user_line(H.AAAA)])
        self.h.transcript(H.BBBB, C.login_transcript(H.BBBB, H.AAAA))
        self.h.status_file("widget-docs.json", C.status_doc(
            NAME, H.AAAA, working_on="drafting the widget guide",
            upcoming=[{"id": "todo0001", "what": "Review the widget guide", "due": "2027-01-04",
                       "kind": "todo"}]))
        self.before = C.registry_bytes(self.h)

    def bbbb(self, *args, payload=None):
        return self.h.as_session(NAME, H.BBBB, *args, payload=payload)

    def text(self, result):
        return result.stdout + result.stderr

    def board_questions(self):
        return C.question_texts(self.h.read_status("widget-docs.json"))

    def take_over(self):
        result = self.bbbb("status", "working-on", "picking the widget guide back up")
        self.assertEqual(result.returncode, 0, self.text(result))
        self.assertEqual(self.h.read_status("widget-docs.json")["sessionId"], H.BBBB)
        return result

    def test_takeover_warns_of_each_index_and_moves_nothing(self):
        out = self.text(self.take_over())
        for index in (C.OPEN_INDEX, C.PROTECTED_INDEX):
            with self.subTest(index=index):
                self.assertIn(index, out, "the takeover must name every index the old ID still owns")
        self.assertIsNotNone(C.printed_transfer(out, C.OPEN_INDEX),
                             "the takeover must print the transfer command for the unprotected index")
        protected_lines = [line for line in out.splitlines() if C.PROTECTED_INDEX in line]
        self.assertTrue(any("terminal" in line for line in protected_lines),
                        "the protected index's warning must say the owner runs it at a terminal")
        self.assertEqual(C.registry_bytes(self.h), self.before,
                         "a takeover must not change the index registry")
        questions = self.board_questions()
        for index in (C.OPEN_INDEX, C.PROTECTED_INDEX):
            with self.subTest(board_question=index):
                self.assertEqual(sum(index in q for q in questions), 1,
                                 "one board question per left-behind index")
        # A repeat write adds no second copy of either question.
        self.assertEqual(self.bbbb("status", "working-on", "still on the guide").returncode, 0)
        again = self.board_questions()
        for index in (C.OPEN_INDEX, C.PROTECTED_INDEX):
            self.assertEqual(sum(index in q for q in again), 1)

    def test_later_checks_name_the_orphan_and_the_command(self):
        self.take_over()
        for args in (("index", "status"), ("doctor",)):
            with self.subTest(command=args):
                out = self.text(self.bbbb(*args))
                self.assertIn(C.OPEN_INDEX, out)
                self.assertIn(C.PROTECTED_INDEX, out,
                              "the session that took over is told of the protected index too")
                self.assertIn("index transfer", out)
                self.assertIsNone(C.printed_transfer(out, C.STOPPED_INDEX),
                                  "an index whose stopped owner nobody continued is not flagged")
        shown = self.bbbb("status", "show", "--json")
        self.assertEqual(shown.returncode, 0, self.text(shown))
        doc = json.loads(shown.stdout)
        self.assertTrue(any(C.PROTECTED_INDEX in q for q in C.question_texts(doc)))

    def test_refused_search_names_the_previous_session_id(self):
        self.take_over()
        result = self.bbbb("search", "--index", C.PROTECTED_INDEX, "widget guide")
        self.assertEqual(result.returncode, 3, self.text(result))
        self.assertIn("owned by your previous session ID", result.stderr)
        self.assertIn(H.AAAA, result.stderr)
        self.assertIn("index transfer", result.stderr)

    def test_printed_commands_then_the_owner_backout(self):
        out = self.text(self.take_over())
        # The unprotected index: the session runs the printed command itself.
        command = C.printed_transfer(out, C.OPEN_INDEX)
        self.assertIsNotNone(command, "no transfer command printed for %s:\n%s" % (C.OPEN_INDEX, out))
        self.assertIn(H.BBBB, command)
        moved = self.bbbb(*command)
        self.assertEqual(moved.returncode, 0, self.text(moved))
        self.assertEqual(C.owner_of(self.h, C.OPEN_INDEX), H.BBBB)
        # The protected index: the same command from the session is refused, and nothing moves.
        command = C.printed_transfer(out, C.PROTECTED_INDEX) or \
            ["index", "transfer", C.PROTECTED_INDEX, "--to-session", H.BBBB, "--add-transcripts", H.AAAA]
        refused = self.bbbb(*command)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("refused", self.text(refused))
        self.assertEqual(C.owner_of(self.h, C.PROTECTED_INDEX), H.AAAA)
        # The next write clears the unprotected index's question; the protected one stays.
        self.assertEqual(self.bbbb("status", "working-on", "guide again").returncode, 0)
        questions = self.board_questions()
        self.assertFalse(any(C.OPEN_INDEX in q for q in questions))
        self.assertTrue(any(C.PROTECTED_INDEX in q for q in questions),
                        "the protected index's question stays until the owner moves it")
        # The owner transfers to the wrong session first, then backs out to the right one.
        wrong = H.CCCC
        self.h.live(self, THIRD, wrong)
        self.assertEqual(self.h.as_owner("index", "transfer", C.PROTECTED_INDEX, "--to-session", wrong,
                                         "--add-transcripts", H.AAAA).returncode, 0)
        self.assertEqual(C.owner_of(self.h, C.PROTECTED_INDEX), wrong)
        self.h.live(self, NAME, H.BBBB)
        backout = self.h.as_owner("index", "transfer", C.PROTECTED_INDEX, "--to-session", H.BBBB)
        self.assertEqual(backout.returncode, 0, self.text(backout))
        self.assertEqual(C.owner_of(self.h, C.PROTECTED_INDEX), H.BBBB)
        self.assertEqual(self.bbbb("status", "working-on", "all mine now").returncode, 0)
        self.assertFalse(any(C.PROTECTED_INDEX in q for q in self.board_questions()),
                         "the question clears once the right transfer lands")
        for args in (("index", "status"), ("doctor",)):
            out = self.text(self.bbbb(*args))
            self.assertIsNone(C.printed_transfer(out, C.OPEN_INDEX), "the flag clears after the transfer")
            self.assertIsNone(C.printed_transfer(out, C.PROTECTED_INDEX))

    def test_a_forged_continuation_gains_nothing(self):
        self.take_over()
        self.h.live(self, NAME, H.BBBB)
        after_takeover = C.registry_bytes(self.h)
        bbbb_file = (self.h.status / "widget-docs.json").read_bytes()
        self.h.transcript(H.CCCC, C.login_transcript(H.CCCC, H.AAAA))       # the forged record
        self.h.status_file("widget-archive.json", C.status_doc(THIRD, H.CCCC, working_on="archiving"))

        def cccc(*args):
            return self.h.as_session(THIRD, H.CCCC, *args)

        outputs = []
        for args in (("status", "working-on", "archiving the widget docs"), ("status", "show", "--json"),
                     ("index", "status"), ("doctor",)):
            result = cccc(*args)
            outputs.append(self.text(result))
        refused = cccc("search", "--index", C.PROTECTED_INDEX, "grades")
        self.assertEqual(refused.returncode, 3)
        outputs.append(refused.stdout)
        for out in outputs:
            self.assertNotIn(C.PROTECTED_INDEX, out, "a third session must not learn the protected name")
            self.assertNotIn(C.PROTECTED_GROUP, out, "a third session must not learn the protected group")
            self.assertIsNone(C.printed_transfer(out, C.PROTECTED_INDEX))
        self.assertEqual(C.registry_bytes(self.h), after_takeover)
        self.assertEqual((self.h.status / "widget-docs.json").read_bytes(), bbbb_file,
                         "a third session must put nothing on another session's file")
        self.assertFalse(any(C.PROTECTED_INDEX in q
                             for q in C.question_texts(self.h.read_status("widget-archive.json"))))

    def test_a_continuation_record_past_the_head_or_cut_short_is_handled(self):
        # The record far past a bounded head, and a transcript whose last line is cut off: the
        # takeover still works, nothing crashes, and the registry does not change.
        self.h.transcript(H.BBBB, C.login_transcript(H.BBBB, H.AAAA, padding=4000),
                          raw_tail=C.TRUNCATED_TAIL)
        result = self.bbbb("status", "working-on", "back again")
        self.assertEqual(result.returncode, 0, self.text(result))
        self.assertNotIn("Traceback", self.text(result))
        self.assertEqual(C.registry_bytes(self.h), self.before)


if __name__ == "__main__":
    unittest.main()
