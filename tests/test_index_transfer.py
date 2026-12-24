"""Ownership transfer uses isolated session records and a temporary registry."""
import contextlib
import io
import json
import os
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")

from fleetwatch import data, index_cli, index_orphans, indexes, policy, search_cmd, settings, status, write_status  # noqa: E402
from fleetwatch.memory import refresh  # noqa: E402
from tests.test_presence_guard import standin  # noqa: E402
from tests import no_system_policy  # noqa: F401  (never this machine's real lock)


OLD = "aa11bb22-0000-4000-8000-000000000001"
NEW = "cc33dd44-0000-4000-8000-000000000002"
THIRD = "ee55ff66-0000-4000-8000-000000000003"


class RegistryFixture(unittest.TestCase):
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


class IndexTransfer(RegistryFixture):
    def test_raw_session_identity_is_authorized_but_cleaned_for_display(self):
        raw_caller = "Widget \x1b[31mDocs\u202e"
        raw_target = "Widget \x1b[31mReview\u202e"
        self.record(OLD, raw_caller, 990001)
        self.record(NEW, raw_target, 990002)
        self.entry["group"] = "work"
        self.entry["owner_session"] = raw_caller
        self.write_entry()
        self.who = indexes.Caller("session", (raw_caller, OLD), bound=True)
        rules = policy.Policy(True, frozenset({"work"}),
                              {"work": {"readers": ["work"],
                                        "extra_readers": {"widget": [NEW]}}})
        calls = standin(self, self.home, rules)
        code, out, err = self.run_transfer()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.result()["owner_session"], raw_target)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][3],
                         "transfer widget to %s for session '%s'" %
                         (data.clean(raw_target), data.clean(raw_caller)))
        challenge = json.loads(bytes.fromhex(calls[0][5]))
        self.assertEqual(challenge[4:6], [raw_caller, OLD])
        self.assertIn(data.clean(raw_target), out)
        self.assertIn(data.clean(raw_caller), out)
        for shown in (out, calls[0][3]):
            self.assertNotIn("\x1b", shown)
            self.assertNotIn("\u202e", shown)

    def test_transfer_in_shared_registry_preserves_other_entry_bytes(self):
        other = "  archive: # keep this entry exactly\n    group: closed\n    owner_session_id: untouched\n"
        original = self.file.read_text()
        self.file.write_text(original + other)
        self.assertEqual(self.run_transfer("--add-transcripts", OLD)[0], 0)
        self.assertTrue(self.file.read_text().endswith(other))
        self.assertEqual(self.result()["owner_session_id"], NEW)
        self.assertEqual(yaml.safe_load(self.file.read_text())["indexes"]["archive"],
                         {"group": "closed", "owner_session_id": "untouched"})

    def test_terminal_correction_removes_mistaken_reader_and_keeps_history(self):
        self.entry["group"] = "ferpa"
        self.write_entry()
        self.who = indexes.Caller("owner")
        index_cli.transfer_index("widget", THIRD, add_transcripts=[OLD])
        self.assertIsNone(indexes.read_refusal(indexes.load_registry(),
                          indexes.Caller("session", ("Widget Archive", THIRD)), "widget"))
        index_cli.transfer_index("widget", NEW, remove_transcripts=[THIRD])
        result = self.result()
        self.assertEqual(result["owner_session_id"], NEW)
        self.assertEqual(result["transcripts"]["sessions"], [OLD, NEW])
        self.assertIsNotNone(indexes.read_refusal(indexes.load_registry(),
                             indexes.Caller("session", ("Widget Archive", THIRD)), "widget"))
        self.assertIsNone(indexes.read_refusal(indexes.load_registry(),
                          indexes.Caller("session", ("Widget Review", NEW)), "widget"))

    def test_terminal_correction_removes_every_duplicate_transcript_id(self):
        self.entry["group"] = "ferpa"
        self.entry["transcripts"]["sessions"] = [OLD, THIRD, THIRD]
        self.write_entry()
        self.who = indexes.Caller("owner")
        index_cli.transfer_index("widget", NEW, remove_transcripts=[THIRD])
        self.assertNotIn(THIRD, self.result()["transcripts"]["sessions"])
        self.assertIsNotNone(indexes.read_refusal(indexes.load_registry(),
                             indexes.Caller("session", ("Widget Archive", THIRD)), "widget"))

    def test_terminal_correction_refuses_removing_and_adding_same_id(self):
        self.entry["group"] = "ferpa"
        self.entry["transcripts"]["sessions"].append(THIRD)
        self.write_entry()
        self.who = indexes.Caller("owner")
        before = self.file.read_bytes()
        code, out, err = self.run_transfer("--remove-transcripts", THIRD, "--add-transcripts", THIRD)
        self.assertEqual((code, out), (3, ""))
        self.assertEqual(len(err.splitlines()), 1)
        self.assertIn("cannot both remove and add", err)
        self.assertEqual(self.file.read_bytes(), before)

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


class Takeover(RegistryFixture):
    def setUp(self):
        super().setUp()
        self.folder = self.home / "status"
        self.folder.mkdir()
        self.path = self.folder / "widget-review.json"
        self.projects = self.home / "projects"
        (self.projects / "example").mkdir(parents=True)
        self.enterContext(mock.patch.dict(os.environ, {
            "FLEETWATCH_STATUS_DIR": str(self.folder), "FLEETWATCH_PROJECTS_DIR": str(self.projects)}))
        self.who = indexes.Caller("session", ("Widget Review", NEW))
        self.path.write_text(json.dumps({"session": "Widget Review", "sessionId": OLD}))

    def login(self, sid):
        path = self.projects / "example" / (sid + ".jsonl")
        path.write_text(json.dumps({"type": "session-owner", "via": "login", "sessionId": sid,
                                    "forkedFrom": {"sessionId": OLD}}) + "\n")
        return path

    def test_takeover_keeps_invalid_watch_for_repair(self):
        watch = {"kind": "source", "label": "Widget-feed", "url": "https://example.com/feed",
                 "dest": str(self.home / "feed.txt"),
                 "follow": {"link": "widget", "dest": str(self.home / "pages.txt"),
                            "text": str(self.home / "body.txt"), "exclude": ""}}
        self.path.write_text(json.dumps({"session": "Widget Review", "sessionId": OLD,
                                         "watches": [watch]}))
        taken = []
        doc = write_status.current(str(self.folder), "Widget Review", NEW,
                                   sessions_dir=str(self.sessions), taken=taken)
        self.assertEqual(doc["watches"], [watch])
        self.assertEqual(len(taken), 1)
        refused_out, refused_err = io.StringIO(), io.StringIO()
        with mock.patch.object(write_status, "guard_changes",
                               side_effect=write_status.StatusError("refused for test", 2)):
            code = write_status.run([], io.StringIO(json.dumps({"working_on": "Review the feed"})),
                                    refused_out, refused_err, ppids={}, start_pid=990002)
        self.assertEqual(code, 2)
        self.assertIn("refused for test", refused_err.getvalue())
        self.assertNotIn("stored watches need repair", refused_err.getvalue())
        self.assertEqual(json.loads(self.path.read_text())["watches"], [watch])
        original = self.path.read_bytes()
        for command, payload in (("status", None), ("write-status", {"working_on": "Review the feed"})):
            with self.subTest(command=command):
                self.path.write_bytes(original)
                warning = self.update(payload)
                self.assertEqual(warning.count("stored watches need repair"), 1)
                self.assertIn(f"fleetwatch {command}: warning: stored watches need repair", warning)
                self.assertIn("follow.exclude", warning)
                self.assertEqual(json.loads(self.path.read_text())["watches"], [watch])
                self.assertNotIn("stored watches need repair", self.update())
        backout = self.update({"watches": []})
        self.assertIn("wrote %s" % self.path, backout)
        self.assertNotIn("stored watches need repair", backout)
        self.assertEqual(json.loads(self.path.read_text())["watches"], [])

    def update(self, payload=None, preview=False):
        out, err = io.StringIO(), io.StringIO()
        if payload is not None:
            code = write_status.run(["--dry-run"] if preview else [], io.StringIO(json.dumps(payload)), out, err,
                                    ppids={}, start_pid=990002)
        else:
            code = status.run(["working-on", "Check the draft"], out, err, ppids={}, start_pid=990002)
        self.assertEqual(code, 0, err.getvalue())
        return out.getvalue() + err.getvalue()

    def questions(self):
        return json.loads(self.path.read_text()).get("questions", [])

    def diagnostics(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(index_cli.main(["status"]), 0)
        return output.getvalue(), " ".join(row.detail for row in index_orphans.doctor_checks())

    def test_managed_advisory_refuses_answer_move_and_write_conversion(self):
        self.login(NEW)
        self.update()
        item = self.questions()[0]
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(status.run(["question", "answer", item["id"]], out, err,
                                    ppids={}, start_pid=990002), 2)
        self.assertIn("transfer the index", err.getvalue())
        self.assertEqual(self.questions()[0]["id"], item["id"])
        payload = {"upcoming": [{"id": item["id"], "what": item["q"],
                                 "kind": "checkin", "due": "2026-12-31"}]}
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(write_status.run([], io.StringIO(json.dumps(payload)), out, err,
                                          ppids={}, start_pid=990002), 2)
        self.assertIn("transfer the index", err.getvalue())
        self.who = indexes.Caller("owner")
        index_cli.transfer_index("widget", NEW)
        self.assertEqual(self.questions(), [])

    def test_shared_registry_file_prints_manual_transfer_instruction(self):
        self.file.write_text(yaml.safe_dump({"indexes": {"widget": self.entry,
                                                           "other": dict(self.entry)}}))
        self.login(NEW)
        output = self.update()
        self.assertIn("by hand", output)
        self.assertNotIn("fleetwatch index transfer widget", output)

    def test_advisory_is_hidden_from_other_sessions(self):
        self.login(NEW)
        self.update()
        item = self.questions()[0]
        self.who = indexes.Caller("session", ("Widget Archive", THIRD))
        self.assertEqual(data.public_questions([item], NEW), [])
        self.who = indexes.Caller("session", ("Widget Review", NEW))
        self.assertEqual(data.public_questions([item], NEW)[0]["q"], item["q"])

    def test_unrelated_pull_candidates_hide_managed_advisory(self):
        self.login(NEW)
        self.update()
        advisory = self.questions()[0]
        ordinary = {"id": "abc12345", "q": "Which draft?"}
        doc = json.loads(self.path.read_text())
        doc["questions"].extend([ordinary, {"id": "def67890", "q": "Which reviewer?"}])
        self.path.write_text(json.dumps(doc))
        self.who = indexes.Caller("session", ("Widget Archive", THIRD))
        out, err = io.StringIO(), io.StringIO()
        code = status.run(["question", "pull", "no-match", "--from", NEW], out, err,
                          ppids={}, start_pid=990003)
        self.assertEqual(code, 2)
        self.assertIn("Which draft?", err.getvalue())
        self.assertNotIn(advisory["q"], err.getvalue())
        self.assertNotIn(advisory["id"], err.getvalue())
        out, err = io.StringIO(), io.StringIO()
        code = status.run(["question", "pull", "Which", "--from", NEW], out, err,
                          ppids={}, start_pid=990003)
        self.assertEqual(code, 2)
        self.assertIn("ambiguous match", err.getvalue())
        self.assertIn("Which reviewer?", err.getvalue())
        self.assertNotIn(advisory["q"], err.getvalue())

    def test_plain_show_hides_managed_advisory_for_unrelated_session(self):
        self.login(NEW)
        self.update()
        advisory = self.questions()[0]
        self.who = indexes.Caller("session", ("Widget Archive", THIRD))
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(status.run(["show"], out, err, ppids={}, start_pid=990002), 0, err.getvalue())
        self.assertNotIn(advisory["q"], out.getvalue())
        self.assertNotIn(advisory["id"], out.getvalue())

    def test_reconciled_advisory_prints_removal(self):
        self.login(NEW)
        self.update()
        self.entry["owner_session_id"] = NEW
        self.write_entry()
        output = self.update()
        self.assertIn("removed index ownership advisory", output)
        self.assertEqual(self.questions(), [])

    def test_handover_keeps_new_advisory_with_its_session(self):
        self.login(NEW)
        self.path.write_text(json.dumps({"session": "Widget Review", "sessionId": OLD,
                                         "upcoming": [{"id": "ab12cd34", "what": "Review draft",
                                                       "due": "2026-12-31", "kind": "todo"}]}))
        (self.folder / "widget-archive.json").write_text(json.dumps(
            {"session": "Widget Archive", "sessionId": THIRD}))
        counts, _ = status.transfer_items(data.default_paths(), "Widget Review", False,
                                          NEW, THIRD, "move")
        self.assertEqual(counts["todo"], 1)
        self.assertEqual(counts["question"], 0)
        self.assertEqual(len(self.questions()), 1)

    def test_login_takeover_never_moves_indexes_and_only_explicit_transfers_clear_questions(self):
        self.login(NEW)
        protected = self.file.with_name("grades.yaml")
        protected.write_text(yaml.safe_dump({"indexes": {"grades": dict(self.entry, group="ferpa")}}))
        before = self.file.read_bytes(), protected.read_bytes()
        output = self.update()
        self.assertIn("/login continuation", output)
        self.assertIn("group ferpa", output)
        self.assertIn("owner must run this at a terminal", output)
        self.assertIn("group work", output)
        self.assertEqual((self.file.read_bytes(), protected.read_bytes()), before)
        questions = self.questions()
        self.assertEqual(len(questions), 2)
        self.update({"questions": [], "taken_over_from": [THIRD]})
        self.assertEqual(self.questions(), questions)
        self.assertEqual(json.loads(self.path.read_text())["taken_over_from"], [OLD])
        for report in self.diagnostics():
            self.assertIn("Widget Review took over", report)
            self.assertIn("index transfer grades", report)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(search_cmd.main(["--index", "grades", "draft"]), 3)
        self.assertIn("owned by your previous session ID " + OLD, err.getvalue())
        for question in questions:
            argv = shlex.split(question["q"].split(": ", 1)[1])
            self.assertIn(shlex.join(argv), output)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                self.assertEqual(index_cli.main(argv[2:]), 3 if argv[3] == "grades" else 0)
        self.assertEqual(self.result()["owner_session_id"], NEW)
        self.assertEqual(protected.read_bytes(), before[1])
        self.assertEqual(len(self.questions()), 1)
        self.who = indexes.Caller("owner")
        index_cli.transfer_index("grades", THIRD)
        self.assertEqual(len(self.questions()), 1)
        index_cli.transfer_index("grades", NEW)
        self.assertEqual(self.questions(), [])
        for report in self.diagnostics():
            self.assertNotIn("orphaned", report)

    def test_full_takeover_and_next_write_reconcile_ownership(self):
        before = self.file.read_bytes()
        payload = {"taken_over_from": [THIRD]}
        self.assertEqual(write_status.validate(payload), {})
        self.assertIn("index transfer widget", self.update(payload, preview=True))
        self.assertFalse(self.questions())
        self.assertIn("index transfer widget", self.update(payload))
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(len(self.questions()), 1)
        self.entry["owner_session_id"] = THIRD
        self.write_entry()
        self.update()
        self.assertEqual(self.questions(), [])

    def test_forged_login_cannot_take_a_live_file_read_or_reveal_a_protected_index(self):
        self.entry["group"] = "ferpa"
        self.write_entry()
        self.login(NEW)
        with mock.patch.object(data, "pid_alive", return_value=True):
            self.assertEqual(status.run(["working-on", "Change"], io.StringIO(), io.StringIO(),
                                        ppids={}, start_pid=990002), 2)
            self.assertEqual(index_orphans.doctor_checks(), [])
        self.update()
        self.who = indexes.Caller("session", ("Widget Archive", THIRD))
        self.login(THIRD)
        with mock.patch.object(data, "pid_alive", side_effect=lambda pid: pid == 990003):
            for report in self.diagnostics():
                self.assertIn("1 orphaned index", report)
                for secret in ("widget", "ferpa", OLD, NEW):
                    self.assertNotIn(secret, report)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(search_cmd.main(["--index", "widget", "draft"]), 3)
            self.assertNotIn("previous session ID", err.getvalue())
            self.assertNotIn("index transfer", err.getvalue())

    def test_preexisting_login_only_informs_owner_and_read_is_bounded(self):
        self.path.unlink()
        transcript = self.login(NEW)
        with mock.patch.object(data, "pid_alive", side_effect=lambda pid: pid == 990002):
            self.assertNotIn("index transfer", self.diagnostics()[1])
            self.who = indexes.Caller("owner")
            for report in self.diagnostics():
                self.assertIn("Widget Review reports a /login continuation", report)
            transcript.write_text(" " * write_status.FORK_TAIL_BYTES + "\n" + transcript.read_text())
            self.assertNotIn("orphaned", self.diagnostics()[1])

    def test_rename_preserves_the_record_and_repeated_takeovers_are_bounded(self):
        prior = ["old-%d" % n for n in range(index_orphans.MAX_PREVIOUS)]
        self.path.write_text(json.dumps({"session": "Widget Review", "sessionId": OLD,
                                         "taken_over_from": prior}))
        (self.folder / "mine.json").write_text(json.dumps({"session": "Mine", "sessionId": NEW}))
        self.assertIn("index transfer widget", self.update())
        self.assertEqual(json.loads(self.path.read_text())["taken_over_from"], prior[1:] + [OLD])
        before = self.questions()
        self.assertEqual(len(before), 1)
        self.path.write_text(json.dumps(dict(json.loads(self.path.read_text()), sessionId=OLD)))
        self.update({})
        self.assertEqual(self.questions(), before)
        self.assertEqual(json.loads(self.path.read_text())["taken_over_from"], prior[1:] + [OLD])

    def test_command_quotes_every_argument_as_one_shell_word(self):
        values = ["a' ; echo other", "$(example)", "two words"]
        self.assertEqual(shlex.split(index_orphans.command(*values)),
                         ["fleetwatch", "index", "transfer", values[0],
                          "--to-session", values[1], "--add-transcripts", values[2]])
