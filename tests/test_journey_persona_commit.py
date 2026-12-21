"""Journey J12: `persona commit` when one module's ack fails ahead of one that commits.

A caller that keeps only the last line of `persona commit` (a firing that pipes it through
`tail -1`) must still learn that something was not committed: the last line is the
`FAIL commit <n> module(s) not committed: <ids>` summary and the exit code is 2.
"""
import json
import sys
import unittest

from tests.fixtures.messy import harness
from tests import shared_executables

MODULE = """#!%s
import json, os, sys
case = json.load(open(sys.argv[1]))[os.environ["FLEETWATCH_MODULE"]]
if os.environ["FLEETWATCH_ACTION"] == "ack":
    if case.get("ack_fail"):
        print("cannot acknowledge on example.com", file=sys.stderr)
        sys.exit(7)
    sys.exit(0)
for line in case["lines"]:
    print(json.dumps(line))
"""


class PersonaCommitWithFailedAck(unittest.TestCase):
    def setUp(self):
        self.h = harness.Home(self)
        module = shared_executables.script("journey/persona-commit", MODULE % sys.executable)
        (self.h.root / "modules").mkdir()
        self.case = self.h.root / "modules" / "case.json"
        # "alpha" sorts and runs first, so its failure lands above the later COMMITTED line.
        self.case.write_text(json.dumps({
            "alpha": {"lines": [{"id": "pr-12", "summary": "example-org/widget#12 opened"},
                                {"mark": "alpha-mark"}], "ack_fail": True},
            "beta": {"lines": [{"id": "issue-7", "summary": "example-org/widget#7 closed"},
                               {"mark": "beta-mark"}]}}))
        folder = self.h.config / "persona"
        folder.mkdir(mode=0o700)
        config = folder / "daily.toml"
        config.write_text("".join(
            '[[module]]\nid = "%s"\npath = "%s"\nargs = ["%s"]\n\n' % (ident, module, self.case)
            for ident in ("alpha", "beta")))
        config.chmod(0o600)

    def test_last_line_names_the_failed_module_and_exit_is_2(self):
        check = self.h.cli("persona", "check", "daily")
        self.assertEqual(check.returncode, 10, check.stdout + check.stderr)

        commit = self.h.cli("persona", "commit", "daily")
        lines = [line for line in commit.stdout.splitlines() if line.strip()]
        self.assertEqual(commit.returncode, 2, commit.stdout + commit.stderr)
        self.assertTrue(lines, commit.stderr)
        # What a caller keeping only the last line sees.
        self.assertRegex(lines[-1], r"^FAIL commit 1 module\(s\) not committed: alpha$")
        self.assertTrue(any(line.startswith("COMMITTED beta") for line in lines), lines)

        # The un-acked module lists its change again at the next firing; the committed one does not.
        again = self.h.cli("persona", "check", "daily")
        self.assertIn("pr-12", again.stdout)
        self.assertNotIn("issue-7", again.stdout)


if __name__ == "__main__":
    unittest.main()
