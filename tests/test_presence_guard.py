"""Boundary guards use a software signer under a temporary HOME."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock
from dataclasses import replace

from fleetwatch import data, handover, index_cli, indexes, policy, presence
from fleetwatch.memory import refresh
from tests.test_p256 import PUBLIC
from tests.test_presence import STANDIN


OWNER = indexes.Caller("session", ("Alex", "owner-id"), bound=True)
PEER = indexes.Caller("session", ("Blair", "peer-id"))
TERMINAL = indexes.Caller("owner")
REG = {"indexes": {"private": {"group": "sealed", "owner_session_id": "owner-id"},
                   "peer-index": {"group": "peer", "owner_session_id": "peer-id"},
                   "public": {"group": "open", "owner_session_id": "owner-id"}},
       "groups": {"sealed": {"readers": ["peer"]}, "open": {"readers": ["peer"]}}}


class Tree(dict):
    def process_name(self, pid):
        return "/opt/bin/claude" if pid == 500 else "/bin/python"


def standin(test, root, rules):
    """Install a noninteractive signer and record its prompts."""
    test.enterContext(mock.patch.dict(os.environ, {"HOME": str(root)}))
    helper = root / "fleetwatch-presence"
    helper.write_text(STANDIN.format(python=sys.executable,
                                     repo=str(Path(__file__).resolve().parents[1])))
    helper.chmod(0o755)
    blob = root / "presence.key"
    blob.write_bytes(b"test-only")
    trusted = policy.Policy(True, rules.enforced, rules.grants, PUBLIC, str(helper), str(blob))
    test.enterContext(mock.patch.object(policy, "load", return_value=rules))
    test.enterContext(mock.patch.object(presence, "_trusted_policy", return_value=trusted))
    test.enterContext(mock.patch.object(presence, "_root_helper", return_value=True))
    test.enterContext(mock.patch.object(presence, "_gui_session", return_value=True))
    test.enterContext(mock.patch.object(presence.sys, "platform", "darwin"))
    test.enterContext(mock.patch.object(presence.procbind, "start_time", return_value=1_700_000_000.25))
    calls = []
    original = presence.subprocess.run

    def capture(argv, **kwargs):
        if len(argv) > 1 and argv[1] == "sign":
            calls.append(argv)
        return original(argv, **kwargs)

    test.enterContext(mock.patch.object(presence.subprocess, "run", side_effect=capture))
    return calls


class PresenceGuardTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.real_sessions = self.root / "real-sessions"
        self.real_sessions.mkdir()
        self.enterContext(mock.patch.object(data, "_identity_sessions_dir_override",
                                          str(self.real_sessions)))
        self.rules = policy.Policy(True, frozenset({"sealed"}),
                                   {"sealed": {"readers": ["peer"], "extra_readers": {}}})
        self.calls = standin(self, self.root, self.rules)

    def record(self, session_id="owner-id", pid=500, proc_start="Tue Nov 14 22:13:20 2023"):
        return {"name": "Alex", "sessionId": session_id, "pid": pid, "procStart": proc_start}

    def classified_owner(self, folder):
        return indexes.classify_caller({"sessions": str(folder)}, Tree({600: 500, 500: 1}),
                                       600, {"CLAUDE_PID": "500",
                                             "CLAUDE_CODE_SESSION_ID": "owner-id"},
                                       mock.Mock(isatty=lambda: True))

    def test_bound_owner_silent_and_unbound_owner_needs_presence(self):
        (self.real_sessions / "500.json").write_text(json.dumps(self.record()))
        tree = Tree({600: 500, 500: 1})
        with mock.patch.dict(os.environ, {"CLAUDE_PID": "500",
                                              "CLAUDE_CODE_SESSION_ID": "owner-id"}), \
                mock.patch.object(indexes.procbind.sys, "platform", "darwin"), \
                mock.patch.object(indexes.procbind, "start_time", return_value=1_700_000_000.25), \
                mock.patch.object(data, "Ancestry", return_value=tree):
            owner = self.classified_owner(self.real_sessions)
            self.assertTrue(owner.bound)
            self.assertIsNone(indexes.read_refusal(REG, owner, "private"))
            unbound = replace(owner, bound=False)
            self.assertEqual(indexes.read_refusal(REG, unbound, "private"), indexes.NEEDS_PRESENCE)
            self.assertIsNone(indexes.read_refusal(REG, unbound, "private", prompt=True))
        self.assertEqual(len(self.calls), 1)

    def test_forged_configured_record_cannot_read_enforced_owner_index_silently(self):
        forged = self.root / "forged-sessions"
        forged.mkdir()
        (forged / "500.json").write_text(json.dumps(self.record()))
        tree = Tree({600: 500, 500: 1})
        with mock.patch.dict(os.environ, {"FLEETWATCH_SESSIONS_DIR": str(forged),
                                              "CLAUDE_PID": "500",
                                              "CLAUDE_CODE_SESSION_ID": "owner-id"}), \
                mock.patch.object(indexes.procbind.sys, "platform", "darwin"), \
                mock.patch.object(indexes.procbind, "start_time", return_value=1_700_000_000.25), \
                mock.patch.object(data, "Ancestry", return_value=tree), \
                mock.patch.object(presence, "available", return_value=(True, "")):
            caller = indexes.classify_caller(ppids=tree, start_pid=600,
                                             environ={"CLAUDE_PID": "500",
                                                      "CLAUDE_CODE_SESSION_ID": "owner-id"},
                                             stdin=mock.Mock(isatty=lambda: True))
            self.assertEqual(caller.session, OWNER.session)
            self.assertTrue(caller.bound)
            self.assertEqual(indexes.read_refusal(REG, caller, "private"), indexes.NEEDS_PRESENCE)
            with mock.patch.dict(os.environ, {"FW_FAKE_EXIT": "22"}):
                refusal = indexes.read_refusal(REG, caller, "private", prompt=True)
            self.assertIn("user canceled", refusal)
        self.assertEqual(len(self.calls), 1)

    def test_real_record_must_match_pid_session_and_binding(self):
        tree = Tree({600: 500, 500: 1})
        (self.real_sessions / "500.json").write_text(json.dumps(self.record()))
        with mock.patch.dict(os.environ, {"CLAUDE_PID": "500",
                                              "CLAUDE_CODE_SESSION_ID": "owner-id"}), \
                mock.patch.object(indexes.procbind.sys, "platform", "darwin"), \
                mock.patch.object(indexes.procbind, "start_time", return_value=1_700_000_000.25), \
                mock.patch.object(data, "Ancestry", return_value=tree):
            caller = self.classified_owner(self.real_sessions)
            for record in (self.record(pid=501), self.record(session_id="other-id"),
                           self.record(proc_start="Tue Nov 14 22:13:30 2023")):
                with self.subTest(record=record):
                    (self.real_sessions / "500.json").write_text(json.dumps(record))
                    self.assertEqual(indexes.read_refusal(REG, caller, "private"),
                                     indexes.NEEDS_PRESENCE)

    def test_peer_and_terminal_prompt_once_for_actual_read(self):
        self.assertEqual(indexes.read_refusal(REG, PEER, "private"), indexes.NEEDS_PRESENCE)
        self.assertEqual(len(self.calls), 0)
        self.assertIsNone(indexes.read_refusal(REG, PEER, "private", prompt=True))
        self.assertIsNone(indexes.read_refusal(REG, TERMINAL, "private", prompt=True))
        self.assertEqual(len(self.calls), 2)
        self.assertIn("read private from your terminal", self.calls[-1])

    def test_refused_presence_and_delegation(self):
        with mock.patch.dict(os.environ, {"FW_FAKE_EXIT": "22"}), \
                mock.patch.object(presence, "available", return_value=(True, "")):
            self.assertIn("user canceled", indexes.read_refusal(REG, TERMINAL, "private", prompt=True))
        self.assertEqual(len(self.calls), 1)
        delegated = indexes.Caller("delegated", OWNER.session, "codex process", True)
        self.assertIn("delegated", indexes.read_refusal(REG, delegated, "private", prompt=True))
        self.assertIn("delegated", indexes.enforced_refusal(REG, delegated, "private", "transfer", prompt=True))
        self.assertEqual(len(self.calls), 1)

    def test_no_owner_id_is_never_silent(self):
        reg = {**REG, "indexes": {**REG["indexes"], "private": {
            "group": "sealed", "owner_session": "Alex"}}}
        self.assertIn("no trusted policy grant", indexes.read_refusal(reg, OWNER, "private"))
        self.assertEqual(len(self.calls), 0)

    def test_listing_and_simulation_do_not_prompt(self):
        with mock.patch.object(indexes, "classify_caller", return_value=PEER), \
                mock.patch.object(indexes, "refresh") as indexer:
            indexer.return_value.SETTINGS.protected_groups = frozenset()
            index_cli.cmd_status(REG, [])
        self.assertEqual(len(self.calls), 0)
        self.assertIsNone(index_cli._transfer_access_refusal(REG, REG, ["peer-id"],
                                                             {"peer-id": ("Blair", False, 0)}))
        self.assertEqual(len(self.calls), 0)

    def test_owner_change_uses_action_name(self):
        with mock.patch.object(indexes, "classify_caller", return_value=TERMINAL):
            self.assertIsNone(refresh.owner_refusal(REG, "private", "forget"))
            refresh.guard(REG, "private", "triage")
        self.assertEqual(len(self.calls), 2)
        self.assertIn("forget private from your terminal", self.calls[0])
        self.assertIn("triage private from your terminal", self.calls[1])

    def test_docs_change_guard_prompts_once_per_action(self):
        reg = {**REG, "indexes": {**REG["indexes"], "private": {
            **REG["indexes"]["private"], "privacy": {"allowlist": "private/allow.yaml"}}}}
        with mock.patch.object(indexes, "classify_caller", return_value=TERMINAL), \
                mock.patch.object(refresh, "index_name_problem", return_value=None):
            self.assertEqual(index_cli._changeable(reg, "private", "docs add"), reg["indexes"]["private"])
            self.assertEqual(index_cli._changeable(reg, "private", "docs remove"), reg["indexes"]["private"])
        self.assertEqual(len(self.calls), 2)
        self.assertIn("docs add private from your terminal", self.calls[0][3])
        self.assertIn("docs remove private from your terminal", self.calls[1][3])

    def test_handover_dry_run_does_not_prompt(self):
        args = SimpleNamespace(index=[], dry_run=True)
        with mock.patch.object(index_cli, "owned_indexes", return_value=["private"]), \
                mock.patch.object(index_cli, "transfer_index", return_value="would transfer private"), \
                mock.patch.object(indexes, "load_registry", return_value=REG), \
                mock.patch.object(indexes, "classify_caller", return_value=PEER):
            moved, refused, reason = handover._move_indexes(
                args, {"name": "Blair", "sid": "peer-id"}, {"name": "Alex", "sid": "owner-id"}, False,
                None, io.StringIO(), io.StringIO())
        self.assertEqual((moved, refused, reason), (1, 0, None))
        self.assertEqual(len(self.calls), 0)


if __name__ == "__main__":
    unittest.main()
