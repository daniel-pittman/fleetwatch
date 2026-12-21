"""Access expectations around a session ID change, checked through the real CLI.

- A message is never a grant: for every caller and index in the corpus, the read decision (a
  `search --index` refusal, exit 3, or not) is the same before and after a takeover, with or
  without a continuation record, genuine or forged.
- A protected index's name and group never reach a third session's or an unidentified caller's
  output (`index status`, `doctor`, `search`).

Plan rows L1-26 to L1-32 and the "Session ID change with indexes" recovery path.
"""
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

NAME, THIRD = "Widget Docs", "Widget Archive"
INDEXES = (C.OPEN_INDEX, C.PROTECTED_INDEX, C.STOPPED_INDEX)


@unittest.skipIf(yaml is None, "the index registry needs PyYAML")
class AccessInvariants(unittest.TestCase):
    def setUp(self):
        self.h = H.Home(self, settings=C.SETTINGS)
        C.registry(self.h)
        self.h.record(NAME, H.AAAA, H.DEAD_PID)
        self.h.status_file("widget-docs.json", C.status_doc(NAME, H.AAAA, working_on="drafting"))
        self.h.status_file("widget-archive.json", C.status_doc(THIRD, H.CCCC, working_on="archiving"))

    def callers(self):
        return {
            "continuation": lambda *a: self.h.as_session(NAME, H.BBBB, *a),
            "third": lambda *a: self.h.as_session(THIRD, H.CCCC, *a),
            "unidentified": lambda *a: self.h.cli(*a),
        }

    def decisions(self):
        out = {}
        for who, run in self.callers().items():
            for index in INDEXES:
                out[(who, index)] = run("search", "--index", index, "widget").returncode == 3
        return out

    def test_a_message_is_never_a_grant(self):
        before = self.decisions()
        self.assertTrue(before[("third", C.PROTECTED_INDEX)])
        self.assertTrue(before[("unidentified", C.PROTECTED_INDEX)])
        stages = {}
        self.h.transcript(H.BBBB, C.login_transcript(H.BBBB, H.AAAA))
        stages["genuine continuation record"] = self.decisions()
        self.assertEqual(self.h.as_session(NAME, H.BBBB, "status", "working-on", "back").returncode, 0)
        stages["after the takeover"] = self.decisions()
        self.h.transcript(H.CCCC, C.login_transcript(H.CCCC, H.AAAA))
        self.h.as_session(THIRD, H.CCCC, "status", "working-on", "archiving")
        stages["forged continuation record"] = self.decisions()
        for stage, after in stages.items():
            with self.subTest(stage=stage):
                self.assertEqual(after, before)

    def test_protected_name_never_reaches_another_caller(self):
        self.h.transcript(H.BBBB, C.login_transcript(H.BBBB, H.AAAA))
        self.h.transcript(H.CCCC, C.login_transcript(H.CCCC, H.AAAA))
        self.assertEqual(self.h.as_session(NAME, H.BBBB, "status", "working-on", "back").returncode, 0)
        callers = self.callers()
        del callers["continuation"]
        for who, run in callers.items():
            for args in (("index", "status"), ("doctor",), ("search", "--index", C.OPEN_INDEX, "widget"),
                         ("search", "--index", C.PROTECTED_INDEX, "widget"), ("search", "--all", "widget"),
                         ("status", "show", "--json")):
                with self.subTest(caller=who, command=args):
                    result = run(*args)
                    shown = result.stdout + result.stderr
                    if args[:2] == ("search", "--index") and args[2] == C.PROTECTED_INDEX:
                        shown = result.stdout          # the refusal names the index the caller typed
                    self.assertNotIn(C.PROTECTED_INDEX, shown)
                    self.assertNotIn("'%s'" % C.PROTECTED_GROUP, shown)
                    self.assertNotIn("group %s" % C.PROTECTED_GROUP, shown)


if __name__ == "__main__":
    unittest.main()
