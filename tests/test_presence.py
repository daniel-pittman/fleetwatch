import base64
import json
import io
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock
from types import SimpleNamespace

from fleetwatch import policy, presence
from tests.test_p256 import PUBLIC


STANDIN = '''#!{python}
import hashlib
import os
import sys
sys.path.insert(0, {repo!r})
from fleetwatch import p256
if sys.argv[1] == "can-evaluate":
    sys.exit(int(os.environ.get("FW_FAKE_EXIT", "0")))
code = int(os.environ.get("FW_FAKE_EXIT", "0"))
if code:
    sys.exit(code)
message = bytes.fromhex(sys.argv[sys.argv.index("--challenge") + 1])
assert len(bytes.fromhex(__import__("json").loads(message)[1])) == 32
k = int.from_bytes(hashlib.sha256(b"test nonce" + message).digest(), "big") % p256.N or 1
r = p256._mul(k, p256.G)[0] % p256.N
z = int.from_bytes(hashlib.sha256(message).digest(), "big")
s = (pow(k, -1, p256.N) * (z + r * 7)) % p256.N
def integer(n):
    raw = n.to_bytes((n.bit_length() + 7) // 8 or 1, "big")
    if raw[0] & 128:
        raw = b"\\0" + raw
    return b"\\x02" + bytes([len(raw)]) + raw
body = integer(r) + integer(s)
signature = b"\\x30" + bytes([len(body)]) + body
print((b"bad" if os.environ.get("FW_FAKE_BAD") else signature).hex())
'''


class PresenceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.enterContext(mock.patch.dict(os.environ, {"HOME": folder.name}, clear=True))
        self.helper = Path(folder.name) / "fleetwatch-presence"
        self.helper.write_text(STANDIN.format(python=sys.executable,
                                            repo=str(Path(__file__).resolve().parents[1])))
        self.helper.chmod(0o755)
        self.blob = Path(folder.name) / "presence.key"
        self.blob.write_bytes(b"test-only")
        self.config = policy.Policy(True, public_key=PUBLIC, helper=str(self.helper),
                                    key_blob=str(self.blob))
        self.real_trusted_policy = presence._trusted_policy
        self.enterContext(mock.patch.object(presence.sys, "platform", "darwin"))
        self.enterContext(mock.patch.object(presence, "_gui_session", return_value=True))
        self.policy_reader = self.enterContext(
            mock.patch.object(presence, "_trusted_policy", return_value=self.config))
        self.root_check = self.enterContext(mock.patch.object(presence, "_root_helper", return_value=True))
        self.enterContext(mock.patch.object(presence.procbind, "start_time", return_value=1_700_000_000.25))
        self.caller = SimpleNamespace(session=("Fictional Session", "fictional-id"))

    def test_require_success_and_challenge_shape(self):
        self.assertIsNone(presence.require("open", "private index", self.caller))
        self.assertEqual(presence.available(), (True, "presence is available"))

    def test_all_mapped_exit_codes(self):
        for code, reason in presence.EXIT_REASONS.items():
            with self.subTest(code=code), mock.patch.dict(os.environ, {"FW_FAKE_EXIT": str(code)}):
                with self.assertRaisesRegex(presence.PresenceRefused, reason):
                    presence.require("open", "private index", self.caller)

    def test_bad_signature(self):
        with mock.patch.dict(os.environ, {"FW_FAKE_BAD": "1"}):
            with self.assertRaisesRegex(presence.PresenceRefused, "signature"):
                presence.require("open", "private index", self.caller)

    def test_untrusted_policy_helper_and_ssh(self):
        with mock.patch.object(presence, "_trusted_policy",
                               side_effect=presence.PresenceRefused("policy file is untrusted")):
            with self.assertRaisesRegex(presence.PresenceRefused, "untrusted"):
                presence.require("open", "private index", self.caller)
        self.root_check.return_value = False
        with self.assertRaisesRegex(presence.PresenceRefused, "root-owned"):
            presence.require("open", "private index", self.caller)
        self.root_check.return_value = True
        with mock.patch.dict(os.environ, {"SSH_TTY": "/dev/ttys001"}):
            with self.assertRaisesRegex(presence.PresenceRefused, "SSH"):
                presence.require("open", "private index", self.caller)

    def test_missing_policy_makes_presence_unavailable(self):
        with mock.patch.object(policy, "load", return_value=policy.Policy()), \
                mock.patch.object(presence, "_trusted_policy", side_effect=self.real_trusted_policy):
            self.assertEqual(presence.available(), (False, "policy file is untrusted"))
            with self.assertRaisesRegex(presence.PresenceRefused, "policy file is untrusted"):
                presence.require("open", "private index", self.caller)

    def test_timeout(self):
        with mock.patch.object(presence.subprocess, "run",
                               side_effect=presence.subprocess.TimeoutExpired("fake", 60)):
            with self.assertRaisesRegex(presence.PresenceRefused, "timed out"):
                presence.require("open", "private index", self.caller)

    def test_available_refuses_missing_gui_key_and_helper_error(self):
        with mock.patch.object(presence, "_gui_session", return_value=False):
            self.assertIn("GUI", presence.available()[1])
        with mock.patch.object(presence, "_trusted_policy",
                               return_value=policy.Policy(True, helper=str(self.helper),
                                                          key_blob=str(self.blob))):
            self.assertIn("key", presence.available()[1])
        with mock.patch.dict(os.environ, {"FW_FAKE_EXIT": "22"}):
            self.assertEqual(presence.available(), (False, "user canceled"))

    def test_unbound_record_keeps_session_identity_without_binding(self):
        try:
            from fleetwatch import indexes
        except ModuleNotFoundError as error:
            self.skipTest(str(error))
        record = Path(os.environ["HOME"]) / "500.json"
        record.write_text(json.dumps({"name": "Fictional Session", "sessionId": "fictional-id",
                                      "pid": 500, "procStart": "Tue Nov 14 22:13:20 2023"}))

        class Tree(dict):
            def process_name(self, pid):
                return "/opt/bin/claude" if pid == 500 else "/bin/python"

        with mock.patch.object(indexes.procbind, "bound", return_value=(False, "start mismatch")):
            caller = indexes.classify_caller({"sessions": os.environ["HOME"]},
                                             Tree({600: 500, 500: 1}), 600, {},
                                             mock.Mock(isatty=lambda: True))
        self.assertEqual(caller.kind, "session")
        self.assertFalse(caller.bound)
        self.assertIn("start mismatch", caller.binding_reason)

    def test_terminal_owner_uses_own_process_and_terminal_identity(self):
        from fleetwatch import indexes
        calls = []
        original = presence.subprocess.run

        def capture(argv, **kwargs):
            calls.append(argv)
            return original(argv, **kwargs)

        with mock.patch.object(presence.subprocess, "run", side_effect=capture), \
                mock.patch.object(presence.os, "ttyname", return_value="/dev/ttys007"):
            self.assertIsNone(presence.require("read", "private", indexes.Caller("owner")))
        sign = calls[0]
        self.assertIn("read private from your terminal", sign)
        challenge = json.loads(bytes.fromhex(sign[sign.index("--challenge") + 1]))
        self.assertEqual(challenge[4:6], ["owner at terminal", "/dev/ttys007"])
        self.assertEqual(challenge[6:8], [os.getpid(), 1_700_000_000.25])
        with mock.patch.dict(os.environ, {"FW_FAKE_EXIT": "22"}):
            with self.assertRaisesRegex(presence.PresenceRefused, "user canceled"):
                presence.require("read", "private", indexes.Caller("owner"))

    def test_setup_builds_installs_and_pins(self):
        writer = mock.Mock()
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            if argv[0] == "swiftc":
                Path(argv[-1]).write_bytes(b"helper")
            elif argv[1] == "keygen":
                Path(argv[-1]).write_bytes(b"blob")
            return SimpleNamespace(stdout=PUBLIC.hex() + "\n")

        with mock.patch.object(policy, "propose_and_install", writer), \
                mock.patch.object(policy, "_presence_dir", return_value=Path(os.environ["HOME"]) / "installed"), \
                mock.patch.object(policy, "install_bytes") as installer, \
                mock.patch.object(presence.os, "geteuid", return_value=501), \
                mock.patch.object(presence.subprocess, "run", side_effect=run), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            def tamper_after_first_install(content, destination, mode):
                if mode == "0755":
                    Path(calls[1][-1]).write_bytes(b"tampered")

            installer.side_effect = tamper_after_first_install
            presence.setup(Path(os.environ["HOME"]) / "installed")
        self.assertEqual(calls[0][0:2], ["swiftc", "-O"])
        self.assertEqual(calls[1][1], "keygen")
        self.assertEqual([call.args[2] for call in installer.call_args_list], ["0755", "0644"])
        self.assertEqual(installer.call_args_list[1].args[0], b"blob")
        changes = writer.call_args.args[0]["presence"]
        self.assertEqual(changes["public_key"], base64.b64encode(PUBLIC).decode())
        self.assertIn("fingerprint", output.getvalue())

    def test_setup_install_mismatch_exits_one(self):
        with mock.patch.object(presence, "setup", side_effect=OSError("install mismatch; previous bytes restored")), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as error:
            self.assertEqual(presence.main(["setup"]), 1)
        self.assertIn("restored", error.getvalue())

    def test_setup_pin_load_and_verify_signature(self):
        destination = Path(os.environ["HOME"]) / "policy.toml"
        installed = Path(os.environ["HOME"]) / "installed"

        def run(argv, **kwargs):
            if argv[0] == "swiftc":
                target = Path(argv[-1])
                shutil.copyfile(self.helper, target)
                target.chmod(0o755)
                return SimpleNamespace()
            if argv[1] == "keygen":
                Path(argv[-1]).write_bytes(b"test-only")
                return SimpleNamespace(stdout=PUBLIC.hex() + "\n")
            self.fail("unexpected setup command")

        def install_policy(content, target, mode):
            target.parent.mkdir(exist_ok=True)
            target.write_bytes(content)
            target.chmod(int(mode, 8))

        with mock.patch.dict(os.environ, {"FLEETWATCH_POLICY_FILE": str(destination)}), \
                mock.patch.object(policy, "_system_path", return_value=destination), \
                mock.patch.object(policy, "_presence_dir", return_value=installed), \
                mock.patch.object(presence.os, "geteuid", return_value=501), \
                mock.patch.object(policy, "_sudo_install", side_effect=install_policy), \
                mock.patch.object(policy, "_owned_by_root", return_value=True), \
                mock.patch.object(policy, "_parent_problems", return_value=[]):
            with mock.patch.object(presence.subprocess, "run", side_effect=run), \
                    mock.patch("sys.stdout", new_callable=io.StringIO):
                presence.setup(installed)
            loaded = policy.load()
            self.assertTrue(loaded.trusted)
            self.assertEqual(loaded.public_key, PUBLIC)
            self.assertEqual(loaded.helper, str(installed / "fleetwatch-presence"))
            self.policy_reader.side_effect = self.real_trusted_policy
            self.assertIsNone(presence.require("open", "private index", self.caller))
