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

from fleetwatch import index_cli, indexes, settings  # noqa: E402
from fleetwatch.memory import refresh  # noqa: E402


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
        (self.sessions / (str(pid) + ".json")).write_text(json.dumps({"sessionId": sid, "name": name}))

    def run_transfer(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = index_cli.main(["transfer", "widget", "--to-session", NEW, *args])
        return code, out.getvalue(), err.getvalue()

    def result(self):
        return yaml.safe_load(self.file.read_text())["indexes"]["widget"]

    def test_owner_session_transfers_and_preserves_fields(self):
        code, out, err = self.run_transfer("--add-transcripts", THIRD, OLD)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("widget", out)
        self.assertIn("Widget Docs", out)
        self.assertIn("Widget Review", out)
        self.assertIn("group work", out)
        entry = self.result()
        self.assertEqual((entry["owner_session_id"], entry["owner_session"]), (NEW, "Widget Review"))
        self.assertEqual(entry["transcripts"]["sessions"], [OLD, NEW, THIRD])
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

    def test_orphan_claim_by_target(self):
        self.who = indexes.Caller("session", ("Widget Review", NEW))
        self.assertEqual(self.run_transfer()[0], 0)

    def test_orphan_refused_when_old_owner_live(self):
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

    def test_unreadable_session_record_refused(self):
        (self.sessions / "990004.json").write_text("{")
        self.assertIn("cannot identify session record", self.run_transfer()[2])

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
