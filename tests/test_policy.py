"""Root-owned boundary policy tests, using temporary files only."""
import io
import hashlib
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fleetwatch import __main__ as cli, dependencies, install_cli, policy, presence


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.file = self.root / "policy.toml"
        self.env = mock.patch.dict(os.environ, {"FLEETWATCH_POLICY_FILE": str(self.file)})
        self.env.start()
        self.addCleanup(self.env.stop)

    def write(self, content='enforced = ["private"]\n[grants.private]\nreaders = ["peer"]\n'):
        self.file.write_text(content)
        return self.file

    def test_missing_is_quiet_and_empty(self):
        found = policy.load()
        self.assertFalse(found.trusted)
        self.assertEqual(found.problems, [])
        self.assertEqual(found.enforced, frozenset())

    def test_root_owned_policy_is_trusted(self):
        self.write('enforced = ["private"]\npublic_key = "cmF3IGtleQ=="\n'
                   '[grants.private]\nreaders = ["peer"]\n')
        with mock.patch.object(policy, "_owned_by_root", return_value=True), \
                mock.patch.object(policy, "_parent_problems", return_value=[]):
            found = policy.load()
        self.assertTrue(found.trusted)
        self.assertEqual(found.grants["private"]["readers"], ["peer"])
        self.assertEqual(found.public_key, b"raw key")

    def test_user_owned_keeps_only_enforcement(self):
        self.write()
        with mock.patch.object(policy, "_owned_by_root", return_value=False):
            found = policy.load()
        self.assertFalse(found.trusted)
        self.assertEqual(found.enforced, frozenset({"private"}))
        self.assertEqual(found.grants, {})
        self.assertIn("not root-owned", " ".join(found.problems))

    def test_group_writable_file_is_untrusted(self):
        self.write().chmod(0o664)
        with mock.patch.object(policy, "_owned_by_root", return_value=True):
            found = policy.load()
        self.assertIn("group- or world-writable", " ".join(found.problems))
        self.assertEqual(found.enforced, frozenset({"private"}))

    def test_writable_parent_is_untrusted(self):
        folder = self.root / "writable"
        folder.mkdir(mode=0o777)
        folder.chmod(0o777)
        (folder / "policy.toml").write_text('enforced = ["private"]\n')
        with mock.patch.object(policy, "_owned_by_root", return_value=True):
            found = policy.load(folder / "policy.toml")
        self.assertIn(str(folder), " ".join(found.problems))
        self.assertFalse(found.trusted)

    def test_symlink_is_rejected(self):
        target = self.root / "target.toml"
        target.write_text('enforced = ["private"]\n')
        self.file.symlink_to(target)
        found = policy.load()
        self.assertFalse(found.trusted)
        self.assertEqual(found.enforced, frozenset({"private"}))
        self.assertEqual(found.grants, {})
        self.assertIn("symlink", " ".join(found.problems))

    def test_bad_toml_is_untrusted(self):
        self.write("enforced = [")
        with mock.patch.object(policy, "_owned_by_root", return_value=True), \
                mock.patch.object(policy, "_parent_problems", return_value=[]):
            found = policy.load()
        self.assertIn("invalid TOML", " ".join(found.problems))

    def test_cli_diff_install_and_reread(self):
        out, err = io.StringIO(), io.StringIO()
        calls = []

        def install(src, dest):
            calls.append((src, dest, stat.S_IMODE(src.stat().st_mode)))
            dest.write_bytes(src.read_bytes())

        with mock.patch.object(policy.os, "geteuid", return_value=501):
            result = policy.main(["enforce", "private"], out, err, install)
        self.assertEqual(result, 0, err.getvalue())
        self.assertIn("+enforced", out.getvalue())
        self.assertEqual(calls[0][1:], (self.file, 0o600))
        self.assertEqual(self.file.read_text(), 'enforced = ["private"]\n')

    def test_sudo_commands_have_exact_arguments(self):
        source = self.root / "proposal"
        calls = []
        with mock.patch.object(policy.subprocess, "run", side_effect=lambda cmd, check: calls.append((cmd, check))):
            policy._sudo_install(source, self.file)
        self.assertEqual(calls, [
            (["sudo", "/bin/mkdir", "-p", str(self.root)], True),
            (["sudo", "/usr/bin/install", "-o", "root", "-g", "wheel", "-m", "0644",
              str(source), str(self.file)], True)])

    def test_install_mismatch_is_loud(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(policy.os, "geteuid", return_value=501):
            code = policy.main(["enforce", "private"], out, err,
                               lambda source, dest: dest.write_text("wrong"))
        self.assertEqual(code, 1)
        self.assertIn("mismatch", err.getvalue())

    def test_grant_and_revoke_round_trip(self):
        self.write('enforced = ["private"]\n')

        def install(source, target):
            target.write_bytes(source.read_bytes())

        with mock.patch.object(policy.os, "geteuid", return_value=501), \
                mock.patch.object(policy, "_owned_by_root", return_value=True), \
                mock.patch.object(policy, "_parent_problems", return_value=[]):
            self.assertEqual(policy.main(["grant", "private", "--reader", "peer"],
                                         io.StringIO(), io.StringIO(), install), 0)
            self.assertEqual(policy.main(["grant", "private", "--extra-reader", "notes=peer-id"],
                                         io.StringIO(), io.StringIO(), install), 0)
            self.assertEqual(policy.load().grants["private"],
                             {"readers": ["peer"], "extra_readers": {"notes": ["peer-id"]}})
            self.assertEqual(policy.main(["revoke", "private", "--reader", "peer"],
                                         io.StringIO(), io.StringIO(), install), 0)
            self.assertEqual(policy.load().grants["private"]["readers"], [])

    def test_dry_run_does_not_install(self):
        out = io.StringIO()
        with mock.patch.object(policy.os, "geteuid", return_value=501):
            code = policy.main(["enforce", "private", "--dry-run"], out, io.StringIO(),
                               lambda *_: self.fail("installed during dry run"))
        self.assertEqual(code, 0)
        self.assertFalse(self.file.exists())

    def test_root_is_refused(self):
        err = io.StringIO()
        with mock.patch.object(policy.os, "geteuid", return_value=0):
            code = policy.main(["enforce", "private"], io.StringIO(), err)
        self.assertEqual(code, 1)
        self.assertIn("run as yourself", err.getvalue())

    def test_doctor_reports_key_helper_and_availability(self):
        self.write("helper")
        rules = policy.Policy(True, frozenset({"private"}), {}, b"raw key", str(self.file), None)
        with mock.patch.object(policy, "load", return_value=rules), \
                mock.patch.object(policy, "_owned_by_root", return_value=True), \
                mock.patch.object(presence, "available", return_value=(False, "helper missing")):
            rows = install_cli.policy_checks()
        details = " ".join(row.detail for row in rows)
        self.assertIn("trusted", details)
        self.assertIn("private", details)
        self.assertIn("helper missing", details)
        self.assertIn("yes", details)
        self.assertIn(hashlib.sha256(b"raw key").hexdigest()[:16], details)

    def test_presence_cli_routes_setup_and_policy_actions(self):
        with mock.patch.object(presence, "main", return_value=0) as setup, \
                mock.patch.object(policy, "main", return_value=0) as policy_main:
            self.assertEqual(cli.main(["presence", "setup"]), 0)
            self.assertEqual(cli.main(["presence", "enforce", "private", "--dry-run"]), 0)
        setup.assert_called_once_with(["setup"])
        policy_main.assert_called_once_with(["enforce", "private", "--dry-run"])

    def test_helper_tool_checks_pinned_path(self):
        self.write("enforced = []\n")
        tool = next(item for item in dependencies.TOOLS if item.name == "fleetwatch-presence")
        context = SimpleNamespace(manager=SimpleNamespace(platform="darwin"))
        rules = policy.Policy(True, helper=str(self.file))
        with mock.patch.object(policy, "load", return_value=rules):
            self.assertEqual(tool.check(context)[0].detail, str(self.file))


if __name__ == "__main__":
    unittest.main()
