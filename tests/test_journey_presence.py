"""Journey J13: presence enforcement off macOS, and a wrong index pin taken back (L5-01, L5-02).

`presence enforce` on Linux would lock every session out of the group (the presence check refuses
everything off macOS), so it must be refused before anything changes. On macOS, a pin made with
`enforce --index NAME` must be removable by a command, with no hand edit of the root-owned
policy file, and the pin must record the index's group.

The root-owned policy file and the sudo copy are replaced by a temp file and a writer that copies
bytes, the seam fleetwatch's own policy tests use; sudo and the presence helper never run. The
plan does not name the removal command; this test uses `presence release --index NAME`, the
counterpart of the `enforce --index NAME` that made the pin.
"""
import io
import os
import platform
import sys
import unittest
from unittest import mock

import yaml

from tests.fixtures.messy import harness

from fleetwatch import policy, settings  # noqa: E402
from fleetwatch.memory import refresh  # noqa: E402


class PresenceJourney(unittest.TestCase):
    def setUp(self):
        self.h = harness.Home(self)
        self.enterContext(mock.patch.dict(os.environ, self.h.env, clear=True))
        previous = refresh.SETTINGS
        self.addCleanup(refresh.configure, previous)
        refresh.configure(settings.indexer(raw={
            "paths": {"data_dir": str(self.h.data / "fleetwatch")},
            "groups": {"protected": ["sealed"]}}, cfg_dir=self.h.config))
        reg = self.h.config / "indexes"
        reg.mkdir()
        (reg / "registry.yaml").write_text(yaml.safe_dump({
            "groups": {"team": {"readers": ["*"]}, "sealed": {"readers": []}},
            "indexes": {"widget-notes": {"kind": "plain", "group": "team"},
                        "widget-grades": {"kind": "plain", "group": "sealed"}}}))
        self.file = self.h.root / "policy.toml"
        self.file.write_text('enforced = ["sealed"]\n')
        self.enterContext(mock.patch.object(policy, "_system_path", return_value=self.file))
        self.enterContext(mock.patch.object(policy, "_owned_by_root", return_value=True))
        self.enterContext(mock.patch.object(policy, "_parent_problems", return_value=[]))
        os.environ.pop("FLEETWATCH_POLICY_FILE", None)
        self.installs = []

    def install(self, content, destination, mode):
        self.installs.append(mode)
        if mode == "remove":
            destination.unlink()
        else:
            destination.write_bytes(content)

    def presence(self, *args):
        out, err = io.StringIO(), io.StringIO()
        code = policy.main(list(args), out, err, self.install)
        return code, out.getvalue(), err.getvalue()

    def test_enforce_on_linux_is_refused_and_changes_nothing(self):
        before = self.file.read_bytes()
        with mock.patch.object(sys, "platform", "linux"), \
                mock.patch.object(platform, "system", return_value="Linux"):
            code, out, err = self.presence("enforce", "team")
        self.assertNotEqual(code, 0, out + err)
        self.assertTrue(err.strip(), "the refusal must say why")
        self.assertEqual(self.installs, [], "nothing may be installed off macOS")
        self.assertEqual(self.file.read_bytes(), before)
        self.assertFalse(policy.is_enforced("widget-notes", "team"))

    def test_a_wrong_index_pin_is_removed_by_command(self):
        with mock.patch.object(sys, "platform", "darwin"):
            code, out, err = self.presence("enforce", "--index", "widget-notes")
            self.assertEqual(code, 0, out + err)
            self.assertTrue(policy.is_enforced("widget-notes", "team"))
            pins = policy.load().enforced_indexes
            holders = [group for group, names in pins.items() if "widget-notes" in names]
            self.assertEqual(holders, ["team"], "the pin should record the index's group: %r" % pins)

            code, out, err = self.presence("release", "--index", "widget-notes")
            self.assertEqual(code, 0, out + err)
            self.assertFalse(policy.is_enforced("widget-notes", "team"))
            # The group enforced before the mistake stays enforced.
            self.assertTrue(policy.is_enforced("widget-grades", "sealed"))


if __name__ == "__main__":
    unittest.main()
