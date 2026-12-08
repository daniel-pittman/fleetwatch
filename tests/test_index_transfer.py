"""Ownership transfer uses isolated session records and a temporary registry."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")

from fleetwatch import index_cli, indexes, policy, settings  # noqa: E402
from fleetwatch.memory import refresh  # noqa: E402
from tests.test_presence_guard import standin  # noqa: E402


OLD = "aa11bb22-0000-4000-8000-000000000001"
NEW = "cc33dd44-0000-4000-8000-000000000002"
THIRD = "ee55ff66-0000-4000-8000-000000000003"


class IndexTransfer(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.cfg = self.home / ".config" / "fleetwatch"
        self.state = self.home / ".local" / "state" / "fleetwatch"
        self.data = self.home / ".local" / "share" / "fleetwatch"
        self.sessions = self.home / ".claude" / "sessions"
        for folder in (self.cfg, self.state, self.data, self.sessions):
            folder.mkdir(parents=True)
        self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / ".config"),
            "XDG_STATE_HOME": str(self.home / ".local" / "state"),
            "XDG_DATA_HOME": str(self.home / ".local" / "share"),
            "FLEETWATCH_CONFIG_DIR": str(self.cfg),
            "FLEETWATCH_SESSIONS_DIR": str(self.sessions), "FLEETWATCH_NO_MIGRATE": "1"}))
        previous = refresh.SETTINGS
        self.addCleanup(refresh.configure, previous)
        refresh.configure(settings.indexer(raw={
            "paths": {"data_dir": str(self.data), "projects_dir": str(self.home / "projects")},
            "groups": {"protected": ["ferpa"]},
            "routing": {"sources": {"codex": [], "antigravity": []}}}, cfg_dir=self.cfg))
        self.registry = self.cfg / "indexes"
        (self.registry / "registry.d").mkdir(parents=True)
        (self.registry / "registry.yaml").write_text(yaml.safe_dump({
            "groups": {"work": {"readers": ["*"]}, "closed": {"readers": []},
                       "ferpa": {"readers": []}}}))
        self.entry = {"group": "work", "owner_session": "Widget Docs",
                      "owner_session_id": OLD, "extra_readers": ["alex"],
                      "transcripts": {"sessions": [OLD], "project_dir": ["/Users/alex/widget"]},
                      "privacy": {"allowlist": "widget/scan_allowlist.yaml"}}
        self.write_entry()
        self.record(OLD, "Widget Docs", 990001)
        self.record(NEW, "Widget Review", 990002)
        self.record(THIRD, "Widget Archive", 990003)
        self.who = indexes.Caller("session", ("Widget Docs", OLD))
        self.enterContext(mock.patch.object(indexes, "classify_caller", side_effect=lambda: self.who))
        self.enterContext(mock.patch.object(index_cli.data, "pid_alive", return_value=False))

    def write_entry(self):
        self.file = self.registry / "registry.d" / "widget.yaml"
        self.file.write_text(yaml.safe_dump({"indexes": {"widget": self.entry}}, sort_keys=False))

    def record(self, sid, name, pid):
        (self.sessions / (str(pid) + ".json")).write_text(json.dumps(
            {"sessionId": sid, "name": name, "pid": pid}))

    def run_transfer(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = index_cli.main(["transfer", "widget", "--to-session", NEW, *args])
        return code, out.getvalue(), err.getvalue()

    def result(self):
        return yaml.safe_load(self.file.read_text())["indexes"]["widget"]

    def test_owner_session_transfers_and_preserves_fields(self):
        code, out, err = self.run_transfer("--add-transcripts", OLD)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("widget", out)
        self.assertIn("Widget Docs", out)
        self.assertIn("Widget Review", out)
        self.assertIn("group work", out)
        entry = self.result()
        self.assertEqual((entry["owner_session_id"], entry["owner_session"]), (NEW, "Widget Review"))
        self.assertEqual(entry["transcripts"]["sessions"], [OLD, NEW])
        self.assertEqual(entry["group"], "work")
        self.assertEqual(entry["extra_readers"], ["alex"])
        self.assertEqual(entry["privacy"], self.entry["privacy"])
        self.assertEqual(entry["transferred"][0]["from"], {"name": "Widget Docs", "id": OLD})
        self.assertEqual(entry["transferred"][0]["to"], {"name": "Widget Review", "id": NEW})
        self.assertRegex(entry["transferred"][0]["at"], r"^\d{4}-\d{2}-\d{2}$")

    def test_terminal_owner_transfers_protected_index(self):
        self.entry["group"] = "ferpa"
        self.write_entry()
        self.who = indexes.Caller("owner")
        self.assertEqual(self.run_transfer()[0], 0)

    def test_terminal_owner_transfers_protected_enforced_index_once(self):
        self.entry["group"] = "ferpa"
        self.write_entry()
        self.who = indexes.Caller("owner")
        calls = standin(self, self.home, policy.Policy(True, frozenset({"ferpa"})))
        self.assertEqual(self.run_transfer()[0], 0)
        self.assertEqual(len(calls), 1)
        self.assertIn("transfer widget to Widget Review from your terminal", calls[0][3])

    def test_enforced_owner_and_peer_transfer_once_and_dry_run_never_prompts(self):
        self.entry["group"] = "work"
        self.write_entry()
        self.who = indexes.Caller("session", ("Widget Docs", OLD), bound=True)
        rules = policy.Policy(True, frozenset({"work"}),
                              {"work": {"readers": ["work"],
                                        "extra_readers": {"widget": [NEW]}}})
        calls = standin(self, self.home, rules)
        self.assertIn("would transfer", index_cli.transfer_index("widget", NEW, dry_run=True))
        self.assertEqual(len(calls), 0)
        self.assertEqual(self.run_transfer()[0], 0)
        self.assertEqual(len(calls), 1)
        self.assertIn("transfer widget to Widget Review", calls[0][3])

    def test_enforced_peer_claim_prompts_once(self):
        rules = policy.Policy(True, frozenset({"work"}),
                              {"work": {"readers": [], "extra_readers": {"widget": [NEW]}}})
        calls = standin(self, self.home, rules)
        self.who = indexes.Caller("session", ("Widget Review", NEW))
        self.assertEqual(self.run_transfer()[0], 0)
        self.assertEqual(len(calls), 1)
        self.assertIn("transfer widget to Widget Review", calls[0][3])

    def test_delegated_enforced_transfer_is_refused_without_prompt(self):
        calls = standin(self, self.home, policy.Policy(True, frozenset({"work"})))
        self.who = indexes.Caller("delegated", ("Widget Docs", OLD), "codex process")
        code, _, err = self.run_transfer()
        self.assertEqual(code, 3)
        self.assertIn("delegated", err)
        self.assertEqual(len(calls), 0)

    def test_owner_session_cannot_transfer_protected_index(self):
        self.entry["group"] = "ferpa"
        self.write_entry()
        before = self.file.read_bytes()
        code, _, err = self.run_transfer()
        self.assertEqual(code, 3)
        self.assertIn("only the owner at a terminal", err)
        self.assertEqual(self.file.read_bytes(), before)

    def test_session_cannot_add_third_party_transcripts(self):
        before = self.file.read_bytes()
        code, _, err = self.run_transfer("--add-transcripts", THIRD)
        self.assertEqual(code, 3)
        self.assertIn("only the owner at a terminal may add other sessions' transcripts", err)
        self.assertEqual(self.file.read_bytes(), before)

    def test_protected_session_id_cannot_be_added_to_other_group(self):
        protected = {"group": "ferpa", "owner_session_id": THIRD,
                     "transcripts": {"sessions": [THIRD]}}
        (self.registry / "registry.d" / "private.yaml").write_text(
            yaml.safe_dump({"indexes": {"private": protected}}))
        self.who = indexes.Caller("owner")
        before = self.file.read_bytes()
        code, _, err = self.run_transfer("--add-transcripts", THIRD)
        self.assertEqual(code, 3)
        self.assertIn("protected index", err)
        self.assertEqual(self.file.read_bytes(), before)

    def test_terminal_owner_can_add_protected_id_within_same_group(self):
        self.entry["group"] = "ferpa"
        self.write_entry()
        protected = {"group": "FERPA", "owner_session_id": THIRD,
                     "transcripts": {"sessions": [THIRD]}}
        (self.registry / "registry.d" / "private.yaml").write_text(
            yaml.safe_dump({"indexes": {"private": protected}}))
        self.who = indexes.Caller("owner")
        self.assertEqual(self.run_transfer("--add-transcripts", THIRD)[0], 0)
        self.assertEqual(self.result()["transcripts"]["sessions"], [OLD, NEW, THIRD])

    def test_claim_cannot_open_another_index_in_group(self):
        registry = yaml.safe_load((self.registry / "registry.yaml").read_text())
        registry["groups"]["lab"] = {"readers": ["lab"]}
        (self.registry / "registry.yaml").write_text(yaml.safe_dump(registry))
        self.entry.update(group="lab", extra_readers=[NEW])
        self.write_entry()
        secret = {"group": "lab", "owner_session_id": THIRD,
                  "owner_session": "Widget Archive", "transcripts": {"sessions": [THIRD]}}
        (self.registry / "registry.d" / "lab-secrets.yaml").write_text(
            yaml.safe_dump({"indexes": {"lab-secrets": secret}}))
        self.who = indexes.Caller("session", ("Widget Review", NEW))
        before = self.file.read_bytes()
        code, _, err = self.run_transfer()
        self.assertEqual(code, 3)
        self.assertIn("session %s would gain read access to index 'lab-secrets'" % NEW, err)
        self.assertEqual(self.file.read_bytes(), before)

    def test_entry_replaced_after_authorization_is_refused(self):
        replacement = self.file.read_text() + "# changed by another writer\n"
        original_backup = index_cli._backup

        def replace_entry(path, text):
            original_backup(path, text)
            path.write_text(replacement)

        with mock.patch.object(index_cli, "_backup", side_effect=replace_entry):
            code, _, err = self.run_transfer()
        self.assertEqual(code, 3)
        self.assertIn("registry entry changed", err)
        self.assertEqual(self.file.read_text(), replacement)

    def test_dry_run_creates_no_lock_file(self):
        lock = self.registry / "registry.d" / refresh.REGISTRY_LOCK_NAME
        self.assertFalse(lock.exists())
        before = self.file.read_bytes()
        result = index_cli.transfer_index("widget", NEW, dry_run=True,
                                          sessions_dir=self.sessions)
        self.assertIn("would transfer", result)
        self.assertFalse(lock.exists())
        self.assertEqual(self.file.read_bytes(), before)

    def test_custom_sessions_folder_and_unnamed_record(self):
        alternate = self.root / "other-sessions"
        alternate.mkdir()
        (alternate / "990002.json").write_text(json.dumps({"sessionId": NEW, "pid": 990002}))
        (alternate / "not-a-pid.json").write_text("{")
        self.who = indexes.Caller("owner")
        result = index_cli.transfer_index("widget", NEW, sessions_dir=alternate)
        self.assertIn("transferred", result)
        self.assertEqual(self.result()["owner_session"], "")

    def test_orphan_claim_by_target(self):
        self.who = indexes.Caller("session", ("Widget Review", NEW))
        self.assertEqual(self.run_transfer()[0], 0)

    def test_orphan_refused_when_old_owner_live(self):
        self.who = indexes.Caller("session", ("Widget Review", NEW))
        with mock.patch.object(index_cli.data, "pid_alive", side_effect=lambda pid: pid == 990001):
            code, _, err = self.run_transfer()
        self.assertEqual(code, 3)
        self.assertIn("still live", err)

    def test_orphan_liveness_uses_id_after_rename(self):
        self.record(OLD, "Renamed Widget Session", 990001)
        self.who = indexes.Caller("session", ("Widget Review", NEW))
        with mock.patch.object(index_cli.data, "pid_alive", side_effect=lambda pid: pid == 990001):
            code, _, err = self.run_transfer()
        self.assertEqual(code, 3)
        self.assertIn("still live", err)

    def test_orphan_refused_when_caller_not_target(self):
        self.who = indexes.Caller("session", ("Widget Archive", THIRD))
        self.assertIn("target session itself", self.run_transfer()[2])

    def test_orphan_refused_for_protected_group(self):
        self.entry["group"] = "ferpa"
        self.write_entry()
        self.who = indexes.Caller("session", ("Widget Review", NEW))
        self.assertIn("protected group", self.run_transfer()[2])

    def test_orphan_refused_when_target_cannot_read(self):
        self.entry["group"] = "closed"
        self.write_entry()
        self.who = indexes.Caller("session", ("Widget Review", NEW))
        self.assertIn("cannot read", self.run_transfer()[2])

    def test_delegated_refused(self):
        self.who = indexes.Caller("delegated", ("Widget Docs", OLD), "agent")
        self.assertIn("delegated", self.run_transfer()[2])

    def test_untrusted_refused(self):
        self.who = indexes.Caller("untrusted", sign="unknown")
        self.assertIn("untrusted", self.run_transfer()[2])

    def test_unknown_index_refused(self):
        self.file.unlink()
        self.assertIn("unknown index", self.run_transfer()[2])

    def test_unknown_target_refused(self):
        (self.sessions / "990002.json").unlink()
        self.assertIn("unknown target", self.run_transfer()[2])

    def test_malformed_target_refused(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = index_cli.main(["transfer", "widget", "--to-session", "bad/id"])
        self.assertEqual(code, 3)
        self.assertIn("malformed target", err.getvalue())

    def test_already_owned_is_noop(self):
        self.entry["owner_session_id"] = NEW
        self.entry["owner_session"] = "Widget Review"
        self.write_entry()
        self.who = indexes.Caller("session", ("Widget Review", NEW))
        before = self.file.read_bytes()
        code, out, _ = self.run_transfer()
        self.assertEqual(code, 0)
        self.assertIn("nothing to change", out)
        self.assertEqual(self.file.read_bytes(), before)

    def test_a_record_without_a_session_id_is_skipped_unless_it_is_the_owners(self):
        (self.sessions / "990005.json").write_text(json.dumps({"name": "Unrelated", "pid": 990005}))
        self.assertEqual(self.run_transfer()[0], 0)
        (self.sessions / "990006.json").write_text(json.dumps({"name": "Widget Docs", "pid": 990006}))
        self.entry["owner_session_id"] = OLD
        self.write_entry()
        self.assertIn("cannot identify session record 990006.json", self.run_transfer()[2])

    def test_unreadable_session_record_refused(self):
        (self.sessions / "990004.json").write_text("{")
        self.assertIn("cannot identify session record 990004.json", self.run_transfer()[2])

    def test_unreadable_registry_entry_refused_without_write(self):
        before = self.file.read_bytes()
        (self.registry / "registry.d" / "broken.yaml").write_text("indexes: [")
        code, _, err = self.run_transfer()
        self.assertEqual(code, 3)
        self.assertIn("cannot read registry entry", err)
        self.assertEqual(self.file.read_bytes(), before)

    def test_inline_registry_entry_refused(self):
        self.file.unlink()
        (self.registry / "registry.yaml").write_text(yaml.safe_dump({
            "groups": {"work": {"readers": ["*"]}}, "indexes": {"widget": self.entry}}))
        code, _, err = self.run_transfer()
        self.assertEqual(code, 3)
        self.assertIn("exactly one registry.d entry", err)
