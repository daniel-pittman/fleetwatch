"""`fleetwatch handover` folds one session's items and indexes into another, with temp folders only."""
import contextlib
import io
import json
import os
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import yaml

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")
sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_v7 import Tree  # noqa: E402
from fleetwatch import __main__ as cli, data, handover, index_cli, indexes, policy, settings, status  # noqa: E402
from fleetwatch.memory import refresh  # noqa: E402
from tests.test_presence_guard import standin  # noqa: E402
from tests import no_system_policy  # noqa: F401  (never this machine's real lock)

ME = "aa11bb22-0000-4000-8000-000000000001"
BILLING = "cc33dd44-0000-4000-8000-000000000002"
ME_PID, BILLING_PID = 990001, 990002


class Handover(Tree):
    def setUp(self):
        super().setUp()
        home = Path(self.tmp.name) / "home"
        cfg, data_dir = home / ".config" / "fleetwatch", home / ".local" / "share" / "fleetwatch"
        for folder in (cfg, data_dir):
            folder.mkdir(parents=True)
        self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_STATE_HOME": str(home / ".local" / "state"), "XDG_DATA_HOME": str(home / ".local" / "share"),
            "FLEETWATCH_CONFIG_DIR": str(cfg), "FLEETWATCH_SESSIONS_DIR": self.paths["sessions"],
            "FLEETWATCH_NO_MIGRATE": "1"}))
        previous = refresh.SETTINGS
        self.addCleanup(refresh.configure, previous)
        refresh.configure(settings.indexer(raw={
            "paths": {"data_dir": str(data_dir), "projects_dir": str(home / "projects")},
            "groups": {"protected": ["ferpa"]},
            "routing": {"sources": {"codex": [], "antigravity": []}}}, cfg_dir=cfg))
        self.registry = cfg / "indexes"
        (self.registry / "registry.d").mkdir(parents=True)
        (self.registry / "registry.yaml").write_text(yaml.safe_dump({
            "groups": {"work": {"readers": ["*"]}, "ferpa": {"readers": []}, "closed": {"readers": []}}}))
        self.live = {ME_PID, BILLING_PID}
        self.enterContext(mock.patch.object(data, "pid_alive", side_effect=lambda pid: pid in self.live))
        self.who = indexes.Caller("session", ("Widget Docs", ME))
        self.enterContext(mock.patch.object(indexes, "classify_caller", side_effect=lambda: self.who))
        self.reg("Widget Docs", ME, pid=ME_PID)
        self.reg("Billing API", BILLING, pid=BILLING_PID)
        self.mine = os.path.join(self.paths["status"], "widget-docs.json")
        self.theirs = os.path.join(self.paths["status"], "billing-api.json")
        self.put(self.mine, "Widget Docs", ME,
                 upcoming=[{"what": "send the signed form", "due": "2026-12-12", "kind": "deadline", "id": "9c0d1e2f"},
                           {"what": "print the bracket", "due": "2026-12-10", "kind": "meeting", "id": "3ab96bfb"}],
                 questions=[{"q": "Which form, A or B?", "id": "aa11bb22"}])
        self.put(self.theirs, "Billing API", BILLING,
                 upcoming=[{"what": "rotate the key", "due": "2026-12-20", "kind": "todo", "id": "0a0b0c0d"}])
        self.add_index("widget", ME, "Widget Docs")

    def put(self, path, session, sid, **fields):
        doc = {"session": session, "sessionId": sid, "updated": "2026-12-01T08:00:00-07:00", **fields}
        Path(path).write_text(json.dumps(doc))

    def load(self, path):
        return json.loads(Path(path).read_text())

    def add_index(self, name, owner_sid, owner_name, group="work"):
        entry = {"group": group, "owner_session": owner_name, "owner_session_id": owner_sid,
                 "transcripts": {"sessions": [owner_sid], "project_dir": ["/Users/alex/widget"]},
                 "privacy": {"allowlist": "widget/scan_allowlist.yaml"}}
        (self.registry / "registry.d" / (name + ".yaml")).write_text(
            yaml.safe_dump({"indexes": {name: entry}}, sort_keys=False))

    def index(self, name="widget"):
        return yaml.safe_load((self.registry / "registry.d" / (name + ".yaml")).read_text())["indexes"][name]

    def handover(self, *argv, pid=ME_PID):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = handover.run(list(argv), out, err, paths=self.paths, ppids={500: pid, pid: 1}, start_pid=500)
        return code, out.getvalue(), err.getvalue()

    def end_billing(self):
        """Billing API ends; Widget Docs is the receiver that pulls its work."""
        self.live = {ME_PID}
        self.live.discard(BILLING_PID)

    def seed_clearance(self, receiver, ident):
        doc = self.load(receiver)
        doc["cleared"] = [{"id": ident, "at": datetime.now(timezone.utc).isoformat(), "by": "todo done"}]
        Path(receiver).write_text(json.dumps(doc))

    def assert_item_clearance_transferred(self, holder, receiver, ident):
        with self.subTest(side="holder"):
            self.assertIn(ident, {x["id"] for x in self.load(holder).get("cleared", [])})
        with self.subTest(side="receiver"):
            self.assertNotIn(ident, {x["id"] for x in self.load(receiver)["cleared"]})


class HandTo(Handover):
    def test_takeover_warns_once_for_a_kept_invalid_watch(self):
        doc = self.load(self.mine)
        doc.update(sessionId="stopped", watches=[{"kind": "invalid"}])
        Path(self.mine).write_text(json.dumps(doc))
        args = ("--to", "Billing API", "--no-index")
        code, _, err = self.handover(*args, "--dry-run")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.load(self.mine), doc)
        code, out, err = self.handover(*args)
        self.assertEqual(code, 0, err)
        self.assertIn("2 to-dos and 1 question", out)
        self.assertIn("fleetwatch handover: warning: stored watches need repair", err)
        self.assertEqual((out + err).count("stored watches need repair"), 1)
        self.assertEqual(self.load(self.mine)["watches"], doc["watches"])
        self.assertEqual(self.load(self.mine)["sessionId"], ME)
        self.assertEqual(self.handover(*args)[2], "")

    def test_two_enforced_indexes_need_one_handover_prompt(self):
        self.add_index("gadget", ME, "Widget Docs")
        calls = standin(self, Path(self.tmp.name) / "home",
                        policy.Policy(True, frozenset({"work"})))
        code, out, err = self.handover("--to", "Billing API")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(len(calls), 1)
        self.assertIn("handover gadget, widget", calls[0][3])
        self.assertIn("transferred index widget", out)
        self.assertIn("transferred index gadget", out)

    def test_to_moves_items_and_owned_index(self):
        code, out, err = self.handover("--to", "Billing API")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.load(self.mine)["upcoming"], [])
        self.assertEqual(self.load(self.mine)["questions"], [])
        self.assertEqual({x["id"] for x in self.load(self.theirs)["upcoming"]}, {"0a0b0c0d", "9c0d1e2f", "3ab96bfb"})
        self.assertEqual(self.load(self.theirs)["questions"][0]["id"], "aa11bb22")
        entry = self.index()
        self.assertEqual((entry["owner_session_id"], entry["owner_session"]), (BILLING, "Billing API"))
        self.assertEqual(entry["transcripts"]["sessions"], [ME, BILLING])
        self.assertLess(out.index("moved todo"), out.index("transferred index widget"))
        self.assertTrue(out.endswith("handed 2 to-dos, 1 question and 1 index to Billing API\n"), out)

    def test_to_transfers_item_clearance(self):
        ident = "9c0d1e2f"
        self.seed_clearance(self.theirs, ident)
        code, _, err = self.handover("--to", "Billing API", "--no-index")
        self.assertEqual(code, 0, err)
        self.assert_item_clearance_transferred(self.mine, self.theirs, ident)

    def test_index_option_limits_the_transfer(self):
        self.add_index("gadget", ME, "Widget Docs")
        code, out, err = self.handover("--to", "Billing API", "--index", "gadget")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.index("gadget")["owner_session_id"], BILLING)
        self.assertEqual(self.index("widget")["owner_session_id"], ME)
        self.assertIn("1 index", out)

    def test_no_index_skips_indexes(self):
        code, out, _ = self.handover("--to", "Billing API", "--no-index")
        self.assertEqual(code, 0)
        self.assertEqual(self.index()["owner_session_id"], ME)
        self.assertTrue(out.endswith("handed 2 to-dos and 1 question to Billing API\n"), out)
        self.assertEqual([x["by"] for x in self.load(self.mine)["cleared"]], ["handover"] * 3)

    def test_index_and_no_index_conflict(self):
        self.assertEqual(self.handover("--to", "Billing API", "--index", "widget", "--no-index")[0], 2)

    def test_needs_exactly_one_direction(self):
        self.assertEqual(self.handover()[0], 2)
        self.assertEqual(self.handover("--to", "Billing API", "--from", "Billing API")[0], 2)

    def test_unknown_session_is_a_usage_error(self):
        code, _, err = self.handover("--to", "Nobody")
        self.assertEqual(code, 2)
        self.assertIn("unknown session", err)

    def test_dry_run_changes_nothing(self):
        before = [Path(p).read_bytes() for p in (self.mine, self.theirs)]
        entry = (self.registry / "registry.d" / "widget.yaml").read_bytes()
        code, out, err = self.handover("--to", "Billing API", "--dry-run")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([Path(p).read_bytes() for p in (self.mine, self.theirs)], before)
        self.assertEqual((self.registry / "registry.d" / "widget.yaml").read_bytes(), entry)
        self.assertIn("would move todo", out)
        self.assertIn("would transfer index widget", out)
        self.assertIn("would hand 2 to-dos, 1 question and 1 index to Billing API", out)

    def test_refused_index_exits_3_and_keeps_items_moved(self):
        # A delegated caller may not transfer an index, even one its session owns.
        self.who = indexes.Caller("delegated", ("Widget Docs", ME), "agent")
        code, out, err = self.handover("--to", "Billing API")
        self.assertEqual(code, 3)
        self.assertIn("delegated", err)
        self.assertEqual(self.load(self.mine)["upcoming"], [])
        self.assertIn("2 to-dos and 1 question", out)
        self.assertIn("1 index refused", out)


    def test_fresh_receiver_with_a_record_takes_items_and_index(self):
        # B5: Billing API has a session record but has never written a status file.
        os.unlink(self.theirs)
        code, out, err = self.handover("--to", "Billing API")
        self.assertEqual((code, err), (0, ""))
        theirs = self.load(self.theirs)
        self.assertEqual((theirs["session"], theirs["sessionId"]), ("Billing API", BILLING))
        self.assertEqual({x["id"] for x in theirs["upcoming"]}, {"9c0d1e2f", "3ab96bfb"})
        self.assertEqual(self.index()["owner_session_id"], BILLING)
        self.assertTrue(out.endswith("handed 2 to-dos, 1 question and 1 index to Billing API\n"), out)

    def test_fresh_receiver_takes_an_index_only_handover(self):
        os.unlink(self.theirs)
        self.put(self.mine, "Widget Docs", ME)
        code, out, err = self.handover("--to", "Billing API")
        self.assertEqual((code, err), (0, ""))
        self.assertFalse(os.path.exists(self.theirs))
        self.assertEqual(self.index()["owner_session_id"], BILLING)
        self.assertEqual(out.splitlines()[-1], "handed 1 index to Billing API")

    def test_registry_read_error_is_a_refusal(self):
        # B6: the index step could not even list the holder's indexes.
        with mock.patch.object(index_cli, "owned_indexes", side_effect=OSError("registry.yaml unreadable")):
            code, out, err = self.handover("--to", "Billing API")
        self.assertEqual(code, 3)
        self.assertIn("indexes refused: the registry could not be read (registry.yaml unreadable)", err)
        self.assertEqual(self.load(self.mine)["upcoming"], [])
        self.assertIn("the index step was refused", out.splitlines()[-1])
        self.assertNotIn("registry.yaml unreadable", out)      # the cause prints once, on stderr
        self.assertEqual(err.count("registry.yaml unreadable"), 1)
        self.assertTrue(out.splitlines()[-1].startswith("handed 2 to-dos and 1 question to Billing API; "), out)

    def test_question_failure_after_todos_moved_prints_what_moved(self):
        # B6: the to-do step writes, then the receiver's different question with the same id stops
        # the question step. The moved to-dos are reported and the summary claims nothing more.
        self.put(self.theirs, "Billing API", BILLING, questions=[{"q": "Another question", "id": "aa11bb22"}])
        code, out, err = self.handover("--to", "Billing API")
        self.assertEqual(code, 2)
        self.assertEqual(out.count("moved todo"), 2)
        self.assertIn("already holds a different question with id aa11bb22", err)
        self.assertNotIn("nothing moved", err)          # the to-dos did move
        self.assertIn("the questions did not move", err)
        self.assertEqual(out.splitlines()[-1],
                         "handed 2 to-dos to Billing API; the questions did not move and no index was tried")
        self.assertEqual(self.load(self.mine)["upcoming"], [])
        self.assertEqual([x["id"] for x in self.load(self.mine)["questions"]], ["aa11bb22"])
        self.assertEqual(self.index()["owner_session_id"], ME)
        self.put(self.mine, "Widget Docs", ME, upcoming=[{"what": "one more", "due": "2026-12-14", "id": "12121212"}],
                 questions=[{"q": "Which form, A or B?", "id": "aa11bb22"}])
        code, out, _ = self.handover("--to", "Billing API", "--no-index")
        self.assertEqual((code, out.splitlines()[-1]), (2, "handed 1 to-do to Billing API; the questions did not move"))

    def test_index_option_refuses_an_index_the_holder_does_not_own(self):
        # B7: with --to the holder is the caller; gadget belongs to Billing API.
        self.add_index("gadget", BILLING, "Billing API")
        before = (self.registry / "registry.d" / "gadget.yaml").read_bytes()
        code, out, err = self.handover("--to", "Billing API", "--index", "gadget", "--index", "nonesuch")
        self.assertEqual(code, 3)
        self.assertIn("index gadget: refused: this session does not own it", err)
        self.assertIn("index nonesuch: refused: this session does not own it", err)
        self.assertEqual((self.registry / "registry.d" / "gadget.yaml").read_bytes(), before)
        self.assertNotIn(ME, self.index("gadget")["transcripts"]["sessions"])
        self.assertIn("2 indexes refused", out)

    def test_sessions_dir_reaches_a_transfer_that_takes_it(self):
        seen = []

        def transfer(name, to_session, add_transcripts=(), dry_run=False, sessions_dir=None):
            seen.append((name, to_session, sessions_dir))
            return "transferred index %s" % name

        with mock.patch.object(index_cli, "transfer_index", transfer):
            code, out, err = self.handover("--to", "Billing API")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(seen, [("widget", BILLING, self.paths["sessions"])])


class DryRunMigration(unittest.TestCase):
    """B8: a dry run changes nothing, so the startup migration is skipped for it."""

    def run_cli(self, *argv):
        with mock.patch.object(cli.migrate, "migrate_defaults") as migrate, \
                mock.patch.object(handover, "main", return_value=0), mock.patch.object(status, "main", return_value=0):
            cli.main(list(argv))
        return migrate.called

    def test_dry_run_skips_the_migration(self):
        self.assertFalse(self.run_cli("handover", "--to", "Billing API", "--dry-run"))

    def test_only_the_handover_position_counts(self):
        # `status ... move|pull` has no --dry-run, and a later "move"/"pull" word is not a subcommand.
        self.assertTrue(self.run_cli("status", "todo", "move", "--all", "--to", "Billing API", "--dry-run"))
        self.assertTrue(self.run_cli("status", "question", "pull", "--all", "--from", "Billing API", "--dry-run"))
        self.assertTrue(self.run_cli("status", "show", "move", "--dry-run"))

    def test_other_commands_still_migrate(self):
        self.assertTrue(self.run_cli("handover", "--to", "Billing API"))
        self.assertTrue(self.run_cli("status", "todo", "move", "--all", "--to", "Billing API"))
        self.assertTrue(self.run_cli("status", "show", "--dry-run"))


class TakeFrom(Handover):
    def setUp(self):
        super().setUp()
        self.add_index("widget", BILLING, "Billing API")
        self.who = indexes.Caller("session", ("Widget Docs", ME))
        self.end_billing()

    def remove_billing_records(self):
        Path(self.theirs).unlink()
        (Path(self.paths["sessions"]) / f"{BILLING_PID}.json").unlink()

    def test_pull_warns_if_the_takeover_was_written_before_the_holder_write_failed(self):
        self.put(self.mine, "Widget Docs", "stopped", watches=[{"kind": "invalid"}])
        with mock.patch.object(status.write_status, "write_document_at", side_effect=OSError("write failed")):
            code, _, err = self.handover("--from", BILLING, "--no-index")
        self.assertEqual(code, 1)
        self.assertIn("write failed", err)
        self.assertEqual(self.load(self.mine)["sessionId"], ME)
        self.assertEqual(err.count("stored watches need repair"), 1)

    def add_restricted_indexes(self):
        self.add_index("archive", BILLING, "Billing API", group="closed")
        self.add_index("grades", BILLING, "Billing API", group="ferpa")

    def assert_unknown_source(self, query):
        self.assertEqual(self.handover("--from", query),
                         (2, "", f"fleetwatch handover: unknown session {query}; give a session name or session ID\n"))

    def assert_successor_transfers(self):
        code, out, err = self.handover("--from", BILLING)
        self.assertEqual(code, 3, err)
        self.assertIn("transferred index widget", out)
        self.assertIn("index archive:", err)
        self.assertIn("cannot read", err)
        self.assertIn("index grades:", err)
        self.assertIn("The owner must run this at a terminal: fleetwatch index transfer grades "
                      f"--to-session {ME} --add-transcripts {BILLING}", err)
        self.assertEqual(self.index()["owner_session_id"], ME)
        for name in ("archive", "grades"):
            self.assertEqual(self.index(name)["owner_session_id"], BILLING)

    def test_unrelated_session_cannot_discover_indexes_or_trigger_presence(self):
        self.remove_billing_records()
        self.add_restricted_indexes()
        self.status("other.json", session="Widget Docs", sessionId="other", taken_over_from=[BILLING])
        calls = standin(self, Path(self.tmp.name) / "home", policy.Policy(True, frozenset({"work"})))
        self.assert_unknown_source("unknown")
        self.assert_unknown_source(BILLING)
        self.assertEqual(calls, [])
        self.assertEqual(self.index()["owner_session_id"], BILLING)

    def test_recorded_successor_still_obeys_transfer_rules(self):
        self.remove_billing_records()
        self.add_restricted_indexes()
        self.put(self.mine, "Widget Docs", ME, taken_over_from=[BILLING, "another"])
        self.assert_successor_transfers()

    def test_only_the_recorded_session_can_use_its_history(self):
        self.remove_billing_records()
        self.put(self.mine, "Widget Docs", ME, taken_over_from=[BILLING])
        for caller in (indexes.Caller("delegated", ("Widget Docs", ME), "agent"),
                       indexes.Caller("session", ("Widget Docs", "other"))):
            with self.subTest(caller=caller):
                self.who = caller
                self.assert_unknown_source(BILLING)

    def test_login_hint_needs_a_recorded_takeover(self):
        self.remove_billing_records()
        self.add_restricted_indexes()
        projects = Path(self.paths["projects"]) / "widget"
        projects.mkdir()
        (projects / f"{ME}.jsonl").write_text(json.dumps({
            "type": "session-owner", "via": "login", "sessionId": ME, "forkedFrom": {"sessionId": BILLING}}))
        Path(self.mine).unlink()
        self.assert_unknown_source(BILLING)
        # The first write must actually take over the old session's same-name file.
        self.put(self.mine, "Widget Docs", BILLING)
        out, err = io.StringIO(), io.StringIO()
        code = status.run(["working-on", "Review the draft"], out, err, paths=self.paths, ppids={}, start_pid=ME_PID)
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("/login continuation", out.getvalue())
        self.assertEqual(self.load(self.mine)["taken_over_from"], [BILLING])
        self.assert_successor_transfers()

    def test_mistyped_source_stays_unknown_when_registry_is_unreadable(self):
        self.remove_billing_records()
        self.put(self.mine, "Widget Docs", ME, taken_over_from=[BILLING])
        with mock.patch.object(index_cli, "owned_indexes", side_effect=OSError("registry unreadable")) as lookup:
            self.assert_unknown_source(BILLING[:-1] + "9")
            lookup.assert_not_called()

    def test_only_an_exact_owner_id_can_replace_a_missing_source(self):
        self.remove_billing_records()
        self.put(self.mine, "Widget Docs", ME, taken_over_from=[BILLING])
        before = Path(self.mine).read_bytes()
        for args in [("--from", BILLING[:-1]), ("--from", BILLING + "0"), ("--from", "Billing API"),
                     ("--from", BILLING, "--no-index"), ("--to", BILLING)]:
            with self.subTest(args=args):
                code, _, err = self.handover(*args)
                self.assertEqual(code, 2)
                self.assertIn("unknown session", err)
        code, out, err = self.handover("--from", BILLING, "--dry-run")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("would pull 1 index from " + BILLING, out)
        self.assertEqual(self.index()["owner_session_id"], BILLING)
        code, out, err = self.handover("--from", BILLING)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("pulled 1 index from " + BILLING, out)
        self.assertEqual(self.index()["owner_session_id"], ME)
        self.assertEqual(Path(self.mine).read_bytes(), before)
        self.assertFalse(Path(self.theirs).exists())
        self.assert_unknown_source(BILLING)

    def test_missing_source_does_not_bypass_protection(self):
        self.remove_billing_records()
        self.put(self.mine, "Widget Docs", ME, taken_over_from=[BILLING])
        self.add_index("widget", BILLING, "Billing API", group="ferpa")
        code, out, err = self.handover("--from", BILLING)
        self.assertEqual(code, 3)
        self.assertIn("1 index refused", out)
        self.assertIn("protected group", err)
        self.assertIn("The owner must run this at a terminal: fleetwatch index transfer widget "
                      f"--to-session {ME} --add-transcripts {BILLING}", err)
        self.assertEqual(self.index()["owner_session_id"], BILLING)

    def test_from_ended_session_pulls_items_and_claims_index(self):
        code, out, err = self.handover("--from", "Billing API")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.load(self.theirs)["upcoming"], [])
        ids = {x["id"] for x in self.load(self.mine)["upcoming"]}
        self.assertIn("0a0b0c0d", ids)
        entry = self.index()
        self.assertEqual((entry["owner_session_id"], entry["owner_session"]), (ME, "Widget Docs"))
        self.assertIn(BILLING, entry["transcripts"]["sessions"])
        self.assertTrue(out.endswith("pulled 1 to-do and 1 index from Billing API\n"), out)

    def test_from_transfers_item_clearance(self):
        ident = "0a0b0c0d"
        self.seed_clearance(self.mine, ident)
        code, _, err = self.handover("--from", "Billing API", "--no-index")
        self.assertEqual(code, 0, err)
        self.assert_item_clearance_transferred(self.theirs, self.mine, ident)

    def test_protected_index_is_refused_but_items_still_move(self):
        self.add_index("widget", BILLING, "Billing API", group="ferpa")
        code, out, err = self.handover("--from", "Billing API")
        self.assertEqual(code, 3)
        self.assertIn("protected group", err)
        self.assertEqual(self.index()["owner_session_id"], BILLING)
        self.assertIn("0a0b0c0d", {x["id"] for x in self.load(self.mine)["upcoming"]})
        self.assertIn("1 index refused", out)

    def test_index_option_refuses_an_index_the_ended_session_does_not_own(self):
        # B7: with --from the holder is the ended session; gadget belongs to the caller already.
        self.add_index("gadget", ME, "Widget Docs")
        before = (self.registry / "registry.d" / "gadget.yaml").read_bytes()
        code, out, err = self.handover("--from", "Billing API", "--index", "gadget")
        self.assertEqual(code, 3)
        self.assertIn("index gadget: refused: Billing API does not own it", err)
        self.assertEqual((self.registry / "registry.d" / "gadget.yaml").read_bytes(), before)
        self.assertNotIn(BILLING, self.index("gadget")["transcripts"]["sessions"])

    def test_live_session_is_refused(self):
        self.live.add(BILLING_PID)
        before = self.load(self.theirs)
        code, _, err = self.handover("--from", "Billing API")
        self.assertEqual(code, 2)
        self.assertIn("still running", err)
        self.assertEqual(self.load(self.theirs), before)
        self.assertEqual(self.index()["owner_session_id"], BILLING)

    def test_dry_run_changes_nothing(self):
        before = [Path(p).read_bytes() for p in (self.mine, self.theirs)]
        code, out, _ = self.handover("--from", "Billing API", "--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual([Path(p).read_bytes() for p in (self.mine, self.theirs)], before)
        self.assertEqual(self.index()["owner_session_id"], BILLING)
        self.assertIn("would pull 1 to-do and 1 index from Billing API", out)


if __name__ == "__main__":
    unittest.main()
