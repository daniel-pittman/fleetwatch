"""Boundary guard behavior with a stubbed presence implementation."""
import io
import unittest
from types import SimpleNamespace
from unittest import mock

from fleetwatch import handover, index_cli, indexes, policy, presence
from fleetwatch.memory import refresh


OWNER = indexes.Caller("session", ("Alex", "owner-id"))
PEER = indexes.Caller("session", ("Blair", "peer-id"))
TERMINAL = indexes.Caller("owner")
REG = {"indexes": {"private": {"group": "sealed", "owner_session_id": "owner-id"},
                   "peer-index": {"group": "peer", "owner_session_id": "peer-id"},
                   "public": {"group": "open", "owner_session_id": "owner-id"}},
       "groups": {"sealed": {"readers": ["peer"]}, "open": {"readers": ["peer"]}}}


class PresenceGuardTests(unittest.TestCase):
    def setUp(self):
        self.rules = policy.Policy(True, frozenset({"sealed"}),
                                   {"sealed": {"readers": ["peer"], "extra_readers": {}}})
        patch = mock.patch.object(policy, "load", return_value=self.rules)
        patch.start()
        self.addCleanup(patch.stop)
        available = mock.patch.object(presence, "available", return_value=(True, ""))
        available.start()
        self.addCleanup(available.stop)

    def test_owner_session_reads_silently(self):
        with mock.patch.object(presence, "require") as required:
            self.assertIsNone(indexes.read_refusal(REG, OWNER, "private"))
        required.assert_not_called()

    def test_non_owner_and_terminal_owner_require_presence(self):
        with mock.patch.object(presence, "require") as required:
            self.assertIsNone(indexes.read_refusal(REG, PEER, "private"))
            self.assertIsNone(indexes.read_refusal(REG, TERMINAL, "private"))
        self.assertEqual(required.call_count, 2)
        self.assertEqual(required.call_args_list[0].args, ("read", "private", PEER))

    def test_presence_refusal_is_returned(self):
        with mock.patch.object(presence, "require", side_effect=presence.PresenceRefused("gesture failed")):
            self.assertEqual(indexes.read_refusal(REG, PEER, "private"), "gesture failed")

    def test_registry_grant_ignored_and_policy_grant_used(self):
        empty = policy.Policy(True, frozenset({"sealed"}), {})
        with mock.patch.object(policy, "load", return_value=empty):
            self.assertIn("no trusted policy grant", indexes.read_refusal(REG, PEER, "private"))
        with mock.patch.object(presence, "require"):
            self.assertIsNone(indexes.read_refusal(REG, PEER, "private"))

    def test_extra_reader_from_policy(self):
        grant = {"sealed": {"readers": [], "extra_readers": {"private": ["peer-id"]}}}
        with mock.patch.object(policy, "load", return_value=policy.Policy(True, frozenset({"sealed"}), grant)), \
                mock.patch.object(presence, "require"):
            self.assertIsNone(indexes.read_refusal(REG, PEER, "private"))

    def test_non_enforced_group_uses_existing_rules(self):
        with mock.patch.object(presence, "require") as required:
            self.assertIsNone(indexes.read_refusal(REG, PEER, "public", protected=frozenset()))
        required.assert_not_called()

    def test_unavailable_refuses_all_but_owner_session(self):
        with mock.patch.object(presence, "available", return_value=(False, "helper missing")):
            self.assertIsNone(indexes.read_refusal(REG, OWNER, "private"))
            self.assertIn("helper missing", indexes.read_refusal(REG, PEER, "private"))
            self.assertIn("helper missing", indexes.read_refusal(REG, TERMINAL, "private"))

    def test_untrusted_policy_retains_enforcement_without_prompt(self):
        untrusted = policy.Policy(False, frozenset({"sealed"}), problems=["policy is not root-owned"])
        with mock.patch.object(policy, "load", return_value=untrusted), \
                mock.patch.object(presence, "require") as required:
            self.assertIsNone(indexes.read_refusal(REG, OWNER, "private"))
            self.assertIn("policy file is untrusted", indexes.read_refusal(REG, PEER, "private"))
            self.assertIn("policy file is untrusted", indexes.read_refusal(REG, TERMINAL, "private"))
        required.assert_not_called()

    def test_owner_change_and_transfer_use_presence(self):
        with mock.patch.object(indexes, "classify_caller", return_value=TERMINAL), \
                mock.patch.object(presence, "require") as required:
            self.assertIsNone(refresh.owner_refusal(REG, "private"))
            self.assertIsNone(index_cli._transfer_refusal(REG, "private", "peer-id", TERMINAL, {}))
        self.assertEqual([call.args[0] for call in required.call_args_list],
                         ["remove sessions from", "transfer"])

    def test_handover_index_step_uses_presence(self):
        args = SimpleNamespace(index=[], dry_run=True)
        with mock.patch.object(index_cli, "owned_indexes", return_value=["private"]), \
                mock.patch.object(index_cli, "transfer_index", return_value="would transfer private"), \
                mock.patch.object(indexes, "load_registry", return_value=REG), \
                mock.patch.object(presence, "require") as required:
            moved, refused, reason = handover._move_indexes(
                args, {"name": "Blair", "sid": "peer-id"}, {"name": "Alex", "sid": "owner-id"}, False,
                None, io.StringIO(), io.StringIO())
        self.assertEqual((moved, refused, reason), (1, 0, None))
        self.assertEqual(required.call_args.args, ("handover", "private", PEER))


if __name__ == "__main__":
    unittest.main()
