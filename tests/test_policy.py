"""Root-owned boundary policy tests, using temporary files only."""
import io
import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fleetwatch import __main__ as cli, data, dependencies, install_cli, policy, presence
from tests import shared_executables  # noqa: E402


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.root)}))
        self.file = self.root / "policy.toml"
        self.enterContext(mock.patch.object(policy, "_system_path", return_value=self.file))
        self.enterContext(mock.patch.object(policy, "_presence_dir", return_value=self.root / "presence"))
        # Enforcement runs only on macOS; these tests exercise its mechanics on any CI runner.
        # A test that checks the off-macOS refusal patches the platform back inside itself.
        self.enterContext(mock.patch.object(policy.sys, "platform", "darwin"))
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

    def test_override_only_adds_restrictions(self):
        self.write('enforced = ["sealed"]\npublic_key = "c3lzdGVt"\n'
                   '[grants.sealed]\nreaders = ["system"]\n')
        extra = self.root / "extra.toml"
        extra.write_text('enforced = ["extra"]\npublic_key = "YXR0YWNrZXI="\n'
                         '[grants.sealed]\nreaders = ["attacker"]\n')
        with mock.patch.object(policy, "_owned_by_root", return_value=True), \
                mock.patch.object(policy, "_parent_problems", return_value=[]):
            with mock.patch.dict(os.environ, {"FLEETWATCH_POLICY_FILE": str(self.root / "absent")}):
                self.assertEqual(policy.load().enforced, frozenset({"sealed"}))
            with mock.patch.dict(os.environ, {"FLEETWATCH_POLICY_FILE": str(extra)}):
                found = policy.load()
        self.assertEqual(found.enforced, frozenset({"sealed", "extra"}))
        self.assertEqual(found.grants["sealed"]["readers"], ["system"])
        self.assertEqual(found.public_key, b"system")

    def test_identity_sessions_dir_ignores_environment_and_honors_seam(self):
        original = data.identity_sessions_dir()
        with mock.patch.dict(os.environ, {"HOME": str(self.root / "other"),
                                              "FLEETWATCH_SESSIONS_DIR": str(self.root / "fake")}):
            self.assertEqual(data.identity_sessions_dir(), original)
            with mock.patch.object(data, "_identity_sessions_dir_override", str(self.root / "real")):
                self.assertEqual(data.identity_sessions_dir(), str(self.root / "real"))

    def test_installer_refuses_unlisted_path_and_restores_old_bytes(self):
        with self.assertRaisesRegex(ValueError, "not allowed"):
            policy._sudo_install(b"x", self.root / "elsewhere", "0644")
        self.file.write_bytes(b"previous")
        writes = []

        def tamper(content, destination, mode):
            writes.append((content, mode))
            destination.write_bytes(b"tampered" if len(writes) == 1 else content)

        with self.assertRaisesRegex(OSError, "restored"):
            policy.install_bytes(b"proposed", self.file, "0644", writer=tamper)
        self.assertEqual(self.file.read_bytes(), b"previous")
        self.assertEqual(writes, [(b"proposed", "0644"), (b"previous", "0644")])

    def test_pinned_index_survives_group_change(self):
        self.write('enforced = ["sealed"]\n[enforced_indexes]\nsealed = ["private"]\n')
        self.assertTrue(policy.is_enforced("other", "sealed"))
        self.assertTrue(policy.is_enforced("private", "renamed"))
        self.assertFalse(policy.is_enforced("other", "renamed"))

    def test_doctor_warns_when_registry_group_moves_into_enforced_group(self):
        from fleetwatch import indexes
        self.write('enforced = ["sealed"]\n[enforced_indexes]\nsealed = ["first"]\n')
        registry = {"indexes": {"first": {"group": "sealed"}, "second": {"group": "open"}}}
        with mock.patch.object(policy, "_owned_by_root", return_value=True), \
                mock.patch.object(policy, "_parent_problems", return_value=[]), \
                mock.patch.object(indexes, "load_registry", return_value=registry):
            self.assertFalse(any(r.check == "unpinned index" for r in install_cli.policy_checks()))
            registry["indexes"]["second"]["group"] = "sealed"
            rows = install_cli.policy_checks()
        warning = [r for r in rows if r.check == "unpinned index"]
        self.assertEqual(len(warning), 1)
        self.assertEqual(warning[0].status, dependencies.WARN)
        self.assertIn("index second is not yet protected", warning[0].detail)
        self.assertIn("fleetwatch presence enforce sealed", warning[0].detail)

    def test_enforce_pins_and_release_unpins(self):
        from fleetwatch import indexes
        registry = {"indexes": {"private": {"group": "sealed"}, "other": {"group": "open"}}}

        def install(content, destination, mode):
            destination.write_bytes(content)

        output, error = io.StringIO(), io.StringIO()
        with mock.patch.object(indexes, "load_registry", return_value=registry), \
                mock.patch.object(policy.os, "geteuid", return_value=501), \
                mock.patch.object(policy, "_owned_by_root", return_value=True), \
                mock.patch.object(policy, "_parent_problems", return_value=[]):
            self.assertEqual(policy.main(["enforce", "sealed"], output, error, install), 0)
            self.assertIn("Indexes added to this group later need fleetwatch presence enforce sealed again.",
                          error.getvalue())
            self.assertNotIn("Indexes added", output.getvalue())
            self.assertEqual(policy.load().enforced_indexes["sealed"], ["private"])
            self.assertEqual(policy.main(["release", "sealed"], io.StringIO(), io.StringIO(), install), 0)
            self.assertNotIn("sealed", policy.load().enforced_indexes)
            self.assertEqual(policy.main(["enforce", "--index", "other"], io.StringIO(),
                                         io.StringIO(), install), 0)
            self.assertTrue(policy.is_enforced("other", "open"))
            self.assertEqual(policy.load().enforced_indexes["open"], ["other"])
            with mock.patch.object(indexes, "load_registry", side_effect=ValueError("broken registry")):
                self.assertEqual(policy.main(["release", "--index", "other"], io.StringIO(),
                                             io.StringIO(), install), 0)
            self.assertFalse(policy.is_enforced("other", "open"))

    def test_enforce_off_macos_changes_nothing(self):
        self.write('enforced = []\n')
        before = self.file.read_bytes()
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(policy.os, "geteuid", return_value=501), \
                mock.patch.object(policy.sys, "platform", "linux"):
            self.assertEqual(policy.main(["enforce", "private"], out, err), 1)
        self.assertIn("requires macOS", err.getvalue())
        self.assertEqual(self.file.read_bytes(), before)

    def test_sudo_is_checked_where_policy_changes_run(self):
        tool = next(tool for tool in dependencies.TOOLS if tool.name == "sudo")
        self.assertTrue(tool.applies("darwin"))
        self.assertTrue(tool.applies("linux"))

    def test_untrusted_old_content_is_shown(self):
        self.write('enforced = ["old"]\n')
        with mock.patch.object(policy.os, "geteuid", return_value=501):
            out = io.StringIO()
            policy.main(["release", "old", "--dry-run"], out, io.StringIO())
        self.assertIn("(untrusted)", out.getvalue())
        self.assertIn('-enforced = ["old"]', out.getvalue())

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
            found = policy._load_file(folder / "policy.toml")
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

        def install(content, dest, mode):
            calls.append((content, dest, mode))
            dest.write_bytes(content)

        with mock.patch.object(policy.os, "geteuid", return_value=501):
            result = policy.main(["enforce", "private"], out, err, install)
        self.assertEqual(result, 0, err.getvalue())
        self.assertIn("+enforced", out.getvalue())
        self.assertEqual(calls[0][1:], (self.file, "0644"))
        self.assertEqual(self.file.read_text(), 'enforced = ["private"]\n')

    def test_sudo_commands_have_exact_arguments(self):
        calls = []
        before = set(self.root.iterdir())
        with mock.patch.object(policy.subprocess, "run", side_effect=lambda cmd, **kw: calls.append((cmd, kw))):
            policy._sudo_install(b"proposal", self.file, "0644")
            policy._sudo_install(b"different", self.file, "0644")
        self.assertEqual(set(self.root.iterdir()), before)
        self.assertEqual(calls[0][0][3], calls[1][0][3])
        self.assertEqual(calls, [(["sudo", "/bin/sh", "-c", policy._INSTALL_SCRIPT,
                                  "fleetwatch-install", str(self.file), "0644"],
                                  {"input": b"proposal", "check": True}),
                                 (["sudo", "/bin/sh", "-c", policy._INSTALL_SCRIPT,
                                   "fleetwatch-install", str(self.file), "0644"],
                                  {"input": b"different", "check": True})])
        self.assertNotIn("proposal", " ".join(calls[0][0]))

    def test_install_mismatch_is_loud(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(policy.os, "geteuid", return_value=501):
            code = policy.main(["enforce", "private"], out, err,
                               lambda content, dest, mode: dest.write_text("wrong") if mode != "remove"
                               else dest.unlink())
        self.assertEqual(code, 1)
        self.assertIn("mismatch", err.getvalue())

    def test_grant_and_revoke_round_trip(self):
        self.write('enforced = ["private"]\n')

        def install(content, target, mode):
            target.write_bytes(content)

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
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(policy.os, "geteuid", return_value=501):
            code = policy.main(["enforce", "private", "--dry-run"], out, err,
                               lambda *_: self.fail("installed during dry run"))
        self.assertEqual(code, 0)
        self.assertFalse(self.file.exists())
        self.assertNotIn("Indexes added", out.getvalue() + err.getvalue())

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
                mock.patch.object(presence, "_root_helper", return_value=True), \
                mock.patch.object(presence, "available", return_value=(False, "helper missing")):
            rows = install_cli.policy_checks()
        details = " ".join(row.detail for row in rows)
        self.assertIn("trusted", details)
        self.assertIn("private", details)
        self.assertIn("helper missing", details)
        self.assertIn("yes", details)
        self.assertIn(hashlib.sha256(b"raw key").hexdigest()[:16], details)

    def test_doctor_refuses_symlinked_helper(self):
        target = shared_executables.script("presence-helper", "#!/bin/sh\nexit 0\n")
        helper = self.root / "helper"
        helper.symlink_to(target)
        rules = policy.Policy(trusted=True, helper=str(helper))

        def root_owned(info):
            return SimpleNamespace(st_mode=info.st_mode, st_uid=0)

        with mock.patch.object(policy, "load", return_value=rules), \
                mock.patch.object(presence, "os", wraps=os) as filesystem:
            filesystem.lstat.side_effect = lambda path: root_owned(os.lstat(path))
            filesystem.stat.side_effect = lambda path: root_owned(os.stat(path))
            self.assertTrue(presence._root_helper(str(target)))
            rows = install_cli.policy_checks()
        row = next(row for row in rows if row.item == "boundary policy" and row.check == "helper root-owned")
        self.assertEqual(row.detail, "%s: no" % helper)

    def test_doctor_default_has_info_and_no_helper_warning(self):
        rows = install_cli.policy_checks()
        self.assertIn("no policy file (no groups enforced)", [row.detail for row in rows])
        self.assertEqual(sum(row.status == dependencies.WARN for row in rows), 0)
        helper = next(item for item in dependencies.TOOLS if item.name == "fleetwatch-presence")
        context = SimpleNamespace(manager=SimpleNamespace(platform="darwin"))
        self.assertEqual(helper.check(context), [])

    def test_doctor_enforced_without_helper_warns(self):
        self.write('enforced = ["sealed"]\n')
        with mock.patch.object(policy, "_owned_by_root", return_value=True), \
                mock.patch.object(policy, "_parent_problems", return_value=[]), \
                mock.patch.object(presence, "available", return_value=(False, "helper missing")):
            rows = install_cli.policy_checks()
        self.assertTrue(any(row.status == dependencies.WARN and "helper missing" in row.detail
                            for row in rows))

    def test_presence_cli_routes_setup_and_policy_actions(self):
        with mock.patch.object(presence, "main", return_value=0) as setup, \
                mock.patch.object(policy, "main", return_value=0) as policy_main:
            self.assertEqual(cli.main(["presence", "setup"]), 0)
            self.assertEqual(cli.main(["presence", "enforce", "private", "--dry-run"]), 0)
        setup.assert_called_once_with(["setup"])
        policy_main.assert_called_once_with(["enforce", "private", "--dry-run"])

    def test_presence_help_lists_setup(self):
        with mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            with self.assertRaises(SystemExit) as exit_status:
                cli.main(["presence", "--help"])
        self.assertEqual(exit_status.exception.code, 0)
        self.assertIn("setup", output.getvalue())

    def test_helper_tool_checks_pinned_path(self):
        self.write("enforced = []\n")
        tool = next(item for item in dependencies.TOOLS if item.name == "fleetwatch-presence")
        context = SimpleNamespace(manager=SimpleNamespace(platform="darwin"))
        rules = policy.Policy(True, frozenset({"sealed"}), helper=str(self.file))
        with mock.patch.object(policy, "load", return_value=rules):
            self.assertEqual(tool.check(context)[0].detail, "~/policy.toml")


if __name__ == "__main__":
    unittest.main()
