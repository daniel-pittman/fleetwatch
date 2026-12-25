"""The suite never consults this machine's installed presence policy."""
import re
import unittest
from pathlib import Path

from fleetwatch import policy
from tests import no_system_policy

PROTECTED = re.compile(r"ferpa")   # the group protected by default, which test registries use


class NoSystemPolicy(unittest.TestCase):
    def test_the_loader_sees_no_policy(self):
        self.assertNotEqual(policy._system_path(), no_system_policy.REAL())
        self.assertEqual(policy.load(), policy.Policy())

    def test_modules_that_use_a_protected_group_say_so(self):
        missing = [path.name for path in sorted(Path(__file__).parent.glob("test_*.py"))
                   if path.name != Path(__file__).name and PROTECTED.search(path.read_text(encoding="utf-8"))
                   and "no_system_policy" not in path.read_text(encoding="utf-8")]
        self.assertEqual(missing, [], "import tests.no_system_policy in these modules")


if __name__ == "__main__":
    unittest.main()
