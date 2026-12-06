import datetime as dt
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

from fleetwatch import procbind


class Tree(dict):
    def process_name(self, pid):
        return "/opt/bin/claude" if pid == 500 else "/bin/python"


class ProcbindTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.enterContext(mock.patch.dict(os.environ, {"HOME": self.home.name}))
        stamp = dt.datetime.fromtimestamp(1_700_000_000, dt.timezone.utc).strftime(
            "%a %b %d %H:%M:%S %Y")
        self.record = {"pid": 500, "sessionId": "fictional-id", "procStart": stamp}
        self.tree = Tree({600: 500, 500: 1})

    @unittest.skipUnless(sys.platform == "darwin", "libproc is macOS only")
    def test_real_process_start_time(self):
        before = time.time()
        actual = procbind.start_time(os.getpid())
        self.assertIsNotNone(actual, "sandbox may hide libproc; rerun on a normal Mac")
        self.assertLessEqual(actual, before)
        self.assertGreater(actual, before - 3600)

    def test_matching_record(self):
        with mock.patch.object(procbind, "start_time", return_value=1_700_000_000):
            self.assertEqual(procbind.bound(self.record, 600, ancestry=self.tree, environ={})[0], True)

    def test_mismatch_dead_pid_non_ancestor_and_claude_pid(self):
        with mock.patch.object(procbind, "start_time", return_value=1_700_000_100):
            self.assertFalse(procbind.bound(self.record, 600, ancestry=self.tree, environ={})[0])
        with mock.patch.object(procbind, "start_time", return_value=None):
            self.assertIn("not live", procbind.bound(self.record, 600, ancestry=self.tree, environ={})[1])
        with mock.patch.object(procbind, "start_time", return_value=1_700_000_000):
            self.assertFalse(procbind.bound(self.record, 700, ancestry=Tree({700: 1}), environ={})[0])
            self.assertFalse(procbind.bound(self.record, 600, ancestry=self.tree,
                                           environ={"CLAUDE_PID": "501"})[0])
            self.assertFalse(procbind.bound(self.record, 600, ancestry=self.tree,
                                           environ={"CLAUDE_CODE_SESSION_ID": "other"})[0])
