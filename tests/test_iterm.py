"""iTerm2 tab lookups during dashboard refreshes and user actions."""
import os
import sys
import unittest
from unittest import mock

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
from fleetwatch import iterm

TTY = "/dev/ttys007"
OTHER = "/dev/ttys009"


class TabLookups(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(iterm, "_list_cache", None))
        self.clock = self.enterContext(mock.patch.object(iterm, "monotonic", return_value=0))
        self.ps = self.enterContext(mock.patch.object(iterm, "read_ttys", return_value={10: TTY}))
        self.osa = self.enterContext(mock.patch.object(iterm, "osascript", return_value=(True, TTY)))

    def snapshot(self):
        return iterm.jump_context(use_cache=True)

    def test_pid_churn_only_refreshes_the_process_table_until_the_backstop(self):
        for second in range(60):
            self.clock.return_value = second
            table = {10: TTY, 20 + second: TTY}
            self.ps.return_value = table
            self.assertEqual(self.snapshot(), {"ttys": table, "iterm": {TTY}, "err": None})
        self.osa.assert_called_once_with(iterm.ITERM_LIST_SCRIPT)
        self.clock.return_value = 60
        self.osa.return_value = True, ""
        self.assertEqual(self.snapshot()["iterm"], set())
        self.assertEqual(self.snapshot()["iterm"], set())
        self.assertEqual(self.osa.call_count, 2)

    def test_each_device_change_reads_once_even_when_the_original_set_returns(self):
        self.snapshot()
        self.ps.return_value = {10: TTY, 11: OTHER}
        self.osa.return_value = True, TTY + "\n" + OTHER
        for _ in range(3):
            self.assertEqual(self.snapshot()["iterm"], {TTY, OTHER})
        self.assertEqual(self.osa.call_count, 2)
        self.ps.return_value = {12: TTY}
        self.osa.return_value = True, ""
        self.assertEqual(self.snapshot()["iterm"], set())
        self.assertEqual(self.osa.call_count, 3)

    def test_failures_replace_old_tabs_and_retry_on_change_or_expiry(self):
        self.snapshot()
        self.osa.return_value = False, "unavailable"
        for second in (60, 100, 119):
            self.clock.return_value = second
            self.assertEqual(self.snapshot(), {"ttys": {10: TTY}, "iterm": None, "err": "unavailable"})
        self.assertEqual(self.osa.call_count, 2)
        self.clock.return_value = 120
        self.osa.return_value = False, "still unavailable"
        self.assertEqual(self.snapshot()["err"], "still unavailable")
        self.ps.return_value = {11: OTHER}
        self.osa.return_value = True, OTHER
        self.assertEqual(self.snapshot(), {"ttys": {11: OTHER}, "iterm": {OTHER}, "err": None})
        self.assertEqual(self.osa.call_count, 4)

    def test_explicit_retry_and_each_jump_run_immediately(self):
        self.osa.return_value = False, "unavailable"
        self.snapshot()
        self.osa.return_value = True, TTY
        self.assertEqual(iterm.jump_context()["iterm"], {TTY})
        for _ in range(2):
            self.assertEqual(iterm.jump_to_tty(TTY), (True, ""))
            self.assertEqual(self.snapshot()["iterm"], {TTY})
        self.assertEqual(self.osa.call_args_list, [mock.call(iterm.ITERM_LIST_SCRIPT)] * 2 +
                         [mock.call(iterm.ITERM_JUMP_SCRIPT, [TTY])] * 2)
