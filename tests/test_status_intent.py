"""Intent updates preserve status fields and refuse accidental losses."""
import io
import json
import os
import sys
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import standin
from test_v7 import Tree
from fleetwatch import data, prune, render_text, resume, settings, status, write_status


class StatusIntent(Tree):
    def setUp(self):
        super().setUp()
        self.reg("My Session", "sid-9", pid=300)
        self.target = os.path.join(self.paths["status"], "my-session.json")
        self.ppids = {500: 400, 400: 300, 300: 1}

    def command(self, *argv, now=None):
        out, err = io.StringIO(), io.StringIO()
        code = status.run(list(argv), out, err, paths=self.paths, ppids=self.ppids, start_pid=500, now=now)
        return code, out.getvalue(), err.getvalue()

    def write_status(self, payload, *argv, now=None):
        out, err = io.StringIO(), io.StringIO()
        code = write_status.run(list(argv), io.StringIO(json.dumps(payload)), out, err,
                                paths=self.paths, ppids=self.ppids, start_pid=500, now=now)
        return code, out.getvalue(), err.getvalue()

    def doc(self):
        with open(self.target) as fh:
            return json.load(fh)

    def raw(self):
        with open(self.target, "rb") as fh:
            return fh.read()

    def test_full_write_assigns_new_ids_and_reserves_caller_ids(self):
        todo = {"what": "Check draft", "due": "2099-01-01"}
        payload = {"upcoming": [todo], "questions": ["Ready?", {"q": "When?", "id": "abcd1234"}]}
        self.assertEqual(self.write_status(payload)[0], 0)
        first = self.doc()
        ids = [x["id"] for x in first["upcoming"] + first["questions"]]
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual(ids[-1], "abcd1234")
        for ident in ids:
            self.assertRegex(ident, r"^[a-f0-9]{8}$")
        self.assertEqual(self.write_status(payload)[0], 0)
        self.assertEqual(self.doc()["upcoming"], first["upcoming"])
        self.assertEqual(self.doc()["questions"], first["questions"])
        payload["questions"] = [{"q": "Another?", "id": ids[0]}]
        write_status.carry_ids(first, payload)
        self.assertNotEqual(payload["upcoming"][0]["id"], ids[0])

    def test_unrelated_idless_question_cannot_replace_a_protected_question(self):
        with self.assertRaises(write_status.StatusError):
            write_status.guard_changes({"questions": [{"q": "Keep?", "via": "status"}]},
                                       {"questions": [{"q": "Different?"}]}, [], [], 0, False)

    def test_conflicting_full_write_holds_are_reported(self):
        item = {"what": "Check draft", "id": "aaaa1111", "due": "2099-01-01"}
        self.assertEqual(self.write_status({"upcoming": [dict(item, snoozed_until="2099-02-01")]})[0], 0)
        for edit in ({"snoozed_until": "2099-03-01"}, {"done_at": "2026-01-01T12:00:00Z"}):
            code, _, err = self.write_status({"upcoming": [{**item, **edit}]})
            self.assertEqual(code, 0, err)
            self.assertIn("kept stored snoozed_until for aaaa1111", err)
            self.assertEqual(self.doc()["upcoming"][0]["snoozed_until"], "2099-02-01")
            self.assertNotIn("done_at", self.doc()["upcoming"][0])

    def test_status_question_requires_drop_or_answer(self):
        stale = {"working_on": "Reviewing an estimate"}
        for removal in ("drop ID", "drop text", "answer"):
            with self.subTest(removal=removal):
                self.assertEqual(self.command("question", "add", "Approve the estimate?")[0], 0)
                item = self.doc()["questions"][0]
                self.assertEqual(item["via"], "status")
                before = self.raw()
                code, out, err = self.write_status(stale)
                self.assertEqual((code, out), (2, ""))
                self.assertIn("refusing to drop protected item 'Approve the estimate?'", err)
                self.assertIn(item["id"], err)
                self.assertEqual(self.write_status(stale, "--dry-run"), (2, "", err))
                self.assertEqual(self.raw(), before)

                if removal == "answer":
                    self.assertEqual(self.command("question", "answer", item["id"])[0], 0)
                    args = ()
                else:
                    args = ("--drop", item["id"] if removal == "drop ID" else item["q"])
                code, _, err = self.write_status(stale, *args)
                self.assertEqual(code, 0, err)
                self.assertNotIn("questions", self.doc())

    def test_full_write_preserves_question_protection_and_allows_ordinary_omission(self):
        self.assertEqual(self.command("question", "add", "Approve the estimate?")[0], 0)
        stamped = self.doc()["questions"][0]
        ordinary = "Which format should the report use?"
        self.assertEqual(self.write_status({"questions": [stamped, ordinary]})[0], 0)
        stored, added = self.doc()["questions"]
        self.assertEqual(stored, stamped)
        self.assertEqual(added["q"], ordinary)
        self.assertRegex(added["id"], r"^[a-f0-9]{8}$")
        self.assertEqual(self.write_status({"questions": [stamped["q"]]})[0], 0)
        self.assertEqual(self.doc()["questions"], [stamped])
        code, out, err = self.command("show", "--json")
        self.assertEqual(code, 0, err)
        self.assertTrue(data.to_epoch(stamped["since"]))
        self.assertEqual(json.loads(out)["questions"], [{"q": stamped["q"], "id": stamped["id"],
                                                        "since": stamped["since"]}])

    def test_full_write_refuses_resurrection_until_revived(self):
        now = datetime(2026, 12, 8, 9, tzinfo=timezone(timedelta(hours=-7)))
        stamp = now.isoformat(timespec="seconds")
        todo = {"id": "aaaa1111", "what": "Review the estimate", "due": "2026-12-10", "kind": "todo"}
        question = {"id": "bbbb2222", "q": "Approve the estimate?"}
        for kind, action, field, item in (("todo", "done", "upcoming", todo),
                                          ("todo", "remove", "upcoming", todo),
                                          ("question", "answer", "questions", question)):
            with self.subTest(action=action):
                Path(self.target).unlink(missing_ok=True)
                ident = item["id"]
                payload = {field: [item]}
                self.assertEqual(self.write_status(payload, now=now)[0], 0)
                self.assertEqual(self.command(kind, action, ident, now=now)[0], 0)
                self.assertEqual(self.doc()["cleared"], [{"id": ident, "kind": kind, "at": stamp,
                                                          "by": f"{kind} {action}",
                                                          "content_id": write_status.content_id(field, item)}])
                before = self.raw()
                code, out, err = self.write_status(payload, now=now)
                self.assertEqual((code, out), (2, ""))
                self.assertIn(item.get("what", item.get("q")), err)
                self.assertIn(f"cleared at {stamp} by fleetwatch status {kind} {action}", err)
                self.assertIn(f"--revive {ident}", err)
                self.assertEqual(self.write_status(payload, "--dry-run", now=now), (2, "", err))
                self.assertEqual(self.raw(), before)

                code, out, err = self.write_status(payload, "--dry-run", "--revive", ident, now=now)
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(out)["cleared"], [])
                self.assertEqual(self.raw(), before)
                code, _, err = self.write_status(payload, "--revive", ident, now=now)
                self.assertEqual(code, 0, err)
                self.assertEqual(self.doc()[field], [item])
                self.assertEqual(self.doc()["cleared"], [])

    def test_full_write_uses_only_live_clearance_records(self):
        now = datetime(2026, 12, 8, 9, tzinfo=timezone.utc)
        stamp = now.isoformat(timespec="seconds")
        cleared = {"id": "aaaa1111", "kind": "todo", "at": stamp, "by": "todo done"}
        forged = {**cleared, "id": "bbbb2222"}
        item = {"id": forged["id"], "q": "Approve the estimate?"}
        self.status("my-session.json", session="My Session", sessionId="sid-9", updated=stamp, cleared=[cleared])
        for payload in ({}, {"cleared": []}, {"cleared": "invalid"}, {"cleared": [forged], "questions": [item]}):
            with self.subTest(payload=payload):
                code, _, err = self.write_status(payload, now=now)
                self.assertEqual(code, 0, err)
                self.assertEqual(self.doc()["cleared"], [cleared])
        self.assertEqual(self.doc()["questions"], [item])

    def test_full_write_refuses_idless_replays_until_revived(self):
        todo = {"what": "Review the estimate", "due": "2026-12-20", "kind": "todo"}
        for kind, action, field, item in (("todo", "done", "upcoming", todo),
                                          ("question", "answer", "questions", "Approve the estimate?")):
            with self.subTest(field=field):
                Path(self.target).unlink(missing_ok=True)
                payload = {field: [item]}
                self.assertEqual(self.write_status(payload)[0], 0)
                self.assertEqual(write_status.content_id(field, self.doc()[field][0]),
                                 write_status.content_id(field, item))
                self.assertEqual(self.command(kind, action, "estimate")[0], 0)
                ident = self.doc()["cleared"][0]["id"]
                before = self.raw()
                code, _, err = self.write_status(payload)
                self.assertEqual(code, 2, err)
                self.assertIn(f"--revive {ident}", err)
                self.assertEqual(self.raw(), before)
                self.assertEqual(self.write_status(payload, "--revive", ident)[0], 0)
                self.assertEqual(write_status.content_id(field, self.doc()[field][0]),
                                 write_status.content_id(field, item))
                self.assertEqual(self.doc()["cleared"], [])

    def test_bulk_clear_records_every_removed_item(self):
        fields = {
            "upcoming": [{"what": "First form", "due": "2026-12-20", "id": "aaaa1111"},
                         {"what": "Second form", "due": "2026-12-21", "id": "aaaa2222"}],
            "questions": [{"q": "First question?", "id": "bbbb1111"},
                          {"q": "Second question?", "id": "bbbb2222"}],
        }
        for field, entries in fields.items():
            with self.subTest(field=field):
                Path(self.target).unlink(missing_ok=True)
                self.assertEqual(self.write_status(fields)[0], 0)
                self.assertEqual(self.command("clear", f"--{field}")[0], 0)
                doc = self.doc()
                self.assertEqual(doc[field], [])
                self.assertCountEqual([x["id"] for x in doc.get("cleared", [])], [x["id"] for x in entries])
                for item in entries:
                    code, _, err = self.write_status({**fields, field: [item]})
                    self.assertEqual(code, 2, err)
                    self.assertIn(f"--revive {item['id']}", err)

    def test_clearance_records_expire_on_both_writers(self):
        now = datetime(2026, 12, 16, 9, tzinfo=timezone.utc)
        expired = {"id": "aaaa1111", "kind": "todo", "by": "todo remove",
                   "at": (now - timedelta(days=15)).isoformat(timespec="seconds")}
        recent = {**expired, "id": "bbbb2222", "at": (now - timedelta(days=14)).isoformat(timespec="seconds")}
        for writer in ("status", "write-status"):
            with self.subTest(writer=writer):
                self.status("my-session.json", session="My Session", sessionId="sid-9", cleared=[expired, recent])
                if writer == "status":
                    code, _, err = self.command("working-on", "Checking the estimate", now=now)
                else:
                    code, _, err = self.write_status({"upcoming": [{"id": expired["id"], "what": "Review the estimate",
                                                                    "due": "2026-12-20"}]}, now=now)
                self.assertEqual(code, 0, err)
                self.assertEqual(self.doc()["cleared"], [recent])

    def test_readers_hide_clearance_records_and_question_provenance(self):
        self.reg("My Session", "sid-9", pid=os.getpid())
        self.assertEqual(self.command("question", "add", "Approve the estimate?")[0], 0)
        self.assertEqual(self.command("question", "add", "Which format should the report use?")[0], 0)
        self.assertEqual(self.command("question", "answer", "Which format")[0], 0)
        item = self.doc()["questions"][0]
        visible = {"q": item["q"], "id": item["id"], "since": item["since"]}
        code, out, err = self.command("show", "--json")
        self.assertEqual(code, 0, err)
        shown = json.loads(out)
        self.assertNotIn("cleared", shown)
        self.assertEqual(shown["questions"], [visible])
        sections, stale, warnings = standin.collect_view(self.paths)
        snapshot = render_text.to_json(sections, stale, standin.NOW, 3600, warnings)
        shown = snapshot["sections"]["questions"][0]
        self.assertNotIn("cleared", shown)
        self.assertEqual(shown["questions"], [visible])

    def test_untracked_wait_warning_follows_items_and_settings(self):
        config = Path(self.tmp.name) / "config"
        config.mkdir()
        with mock.patch.dict(os.environ, {"FLEETWATCH_CONFIG_DIR": str(config)}):
            code, _, err = self.command("working-on", "Waiting on YOU for the install check")
            self.assertEqual(code, 0, err)
            self.assertEqual(err.count("warning:"), 1)
            self.assertIn('fleetwatch status todo add "..." --kind checkin --due <date>', err)
            self.assertEqual(self.doc()["working_on"], "Waiting on YOU for the install check")

            for field, item in (("upcoming", {"what": "Check install", "due": "2026-12-10"}),
                                ("questions", {"q": "Is the install ready?"})):
                with self.subTest(field=field):
                    self.assertNotIn("warning:", self.write_status(
                        {"working_on": "waiting on you", field: [item]})[2])
                    self.assertEqual(self.command("working-on", "waiting on you")[2], "")
                    if field == "upcoming":
                        self.assertEqual(self.command("todo", "done", "Check install")[0], 0)
                    else:
                        self.assertEqual(self.command("question", "answer", "Is the install ready?")[0], 0)
            self.assertEqual(self.command("working-on", "Reviewing the install")[2], "")
            self.assertNotIn("warning:", self.write_status({"working_on": "Reviewing the install"})[2])

            code, _, err = self.write_status({"working_on": "waiting for you"})
            self.assertEqual(code, 0, err)
            self.assertEqual(err.count("warning:"), 1)
            self.assertEqual(self.doc()["working_on"], "waiting for you")
            (config / "settings.toml").write_text('[status]\nwaiting_phrases = ["awaiting your signoff"]\n')
            self.assertIn("warning:", self.command("working-on", "Awaiting your signoff")[2])
            (config / "settings.toml").write_text("[status]\nwaiting_phrases = []\n")
            self.assertNotIn("warning:", self.write_status({"working_on": "waiting on you"})[2])

    def test_wait_warning_reads_board_holds_before_and_after_legacy_id_assignment(self):
        item = {"what": "Check draft", "due": "2099-01-01"}
        self.status("my-session.json", sessionId="sid-9", upcoming=[item])
        key = data.item_key("sid-9", data.parse_upcoming_item(item))
        payload = {"working_on": "waiting on you", "upcoming": [item]}
        with mock.patch("fleetwatch.config.load_state", return_value=({"holds": {key: {"done": True}}}, None)):
            self.assertIn("waiting on you, no to-do", self.write_status(payload, "--dry-run")[2])
            self.assertIn("waiting on you, no to-do", self.write_status(payload)[2])
            self.assertIn("waiting on you, no to-do", self.command("working-on", "waiting on you")[2])
        self.assertEqual(self.command("working-on", "waiting on you")[2], "")

    def test_invalid_waiting_phrases_warns_and_uses_defaults(self):
        err = io.StringIO()
        self.assertTrue(settings.untracked_wait({"working_on": "your call"},
                        {"status": {"waiting_phrases": "waiting"}}, err=err))
        self.assertIn("status.waiting_phrases", err.getvalue())

    def test_done_items_do_not_suppress_untracked_wait_warning(self):
        done = {"id": "aaaa1111", "what": "Review draft", "due": "2026-12-10", "kind": "todo",
                "done_at": "2026-12-07T12:00:00-07:00"}
        for field in ("done_at", "done"):
            with self.subTest(field=field):
                item = dict(done) if field == "done_at" else {k: v for k, v in done.items() if k != "done_at"}
                if field == "done":
                    item["done"] = True
                self.status("my-session.json", session="My Session", sessionId="sid-9",
                            working_on="Reviewing draft", upcoming=[item])
                self.assertIn("warning:", self.command("working-on", "waiting on you")[2])
                self.assertIn("warning:", self.write_status({"working_on": "waiting on you",
                                                              "upcoming": [item]})[2])
        self.assertTrue(settings.untracked_wait({"working_on": "waiting on you",
                                                 "upcoming": None, "questions": None}, raw={}))

    def test_wait_phrases_use_word_boundaries(self):
        config = Path(self.tmp.name) / "config"
        config.mkdir()
        (config / "settings.toml").write_text('[status]\nwaiting_phrases = ["awaiting signoff"]\n')
        with mock.patch.dict(os.environ, {"FLEETWATCH_CONFIG_DIR": str(config)}):
            for text in ("Waiting on your CI runner", "your callback handler", "awaiting signoffhandler"):
                with self.subTest(text=text):
                    self.assertNotIn("warning:", self.command("working-on", text)[2])
            for text in ("waiting on you", "needs your review", "Your OK?", "awaiting signoff"):
                with self.subTest(text=text):
                    self.assertIn("warning:", self.command("working-on", text)[2])

    def test_scope_commands_round_trip(self):
        self.command("working-on", "Keep this")
        self.assertEqual(self.command("scope"), (0, "Scope: all areas on\n", ""))
        self.assertEqual(self.command("scope", "  Release\t  Notes ", "off")[0], 0)
        self.assertEqual(self.command("scope", "Billing", "off")[0], 0)
        self.assertEqual(self.doc()["scope"], {"release notes": False, "billing": False})
        self.assertEqual(self.doc()["working_on"], "Keep this")
        self.assertEqual(self.command("scope"), (0, "Scope off: billing, release notes\n", ""))
        self.assertIn("Scope off: billing, release notes\n", self.command("show")[1])
        self.assertEqual(self.command("scope", "RELEASE NOTES", "on")[0], 0)
        self.assertEqual(self.doc()["scope"], {"billing": False})
        self.assertEqual(self.command("scope", "billing", "on")[0], 0)
        self.assertNotIn("scope", self.doc())
        self.assertNotIn("Scope", self.command("show")[1])

    def test_scope_refuses_everyone(self):
        self.command("working-on", "Keep this")
        before = self.raw()
        self.assertEqual(self.command("scope", " Everyone ", "on"), (0, "scope: everyone is always on\n", ""))
        code, _, err = self.command("scope", " Everyone ", "off")
        self.assertNotEqual(code, 0)
        self.assertIn("everyone", err)
        self.assertEqual(self.raw(), before)
        code, _, err = self.write_status({"scope": {"EVERYONE": False}})
        self.assertNotEqual(code, 0)
        self.assertIn("everyone", err)
        self.assertEqual(self.raw(), before)

    def test_scope_refuses_a_twenty_first_entry(self):
        for i in range(20):
            code, _, err = self.command("scope", "area %d" % i, "off")
            self.assertEqual(code, 0, err)
        before = self.raw()
        code, _, err = self.command("scope", "overflow", "off")
        self.assertNotEqual(code, 0)
        self.assertIn("20", err)
        self.assertEqual(self.raw(), before)
        excessive = {**self.doc()["scope"], "overflow": False}
        code, _, err = self.write_status({"scope": excessive})
        self.assertNotEqual(code, 0)
        self.assertIn("20", err)
        self.assertEqual(self.raw(), before)

    def test_scope_payload_validates_and_normalizes_keys(self):
        for bad, message in (([], "object"), ({"billing": 0}, "boolean"), ({" ": False}, "1 to 40"),
                             ({"x" * 41: False}, "1 to 40"), ({"x\x7fy": False}, "control")):
            with self.subTest(scope=bad):
                code, _, err = self.write_status({"scope": bad})
                self.assertNotEqual(code, 0)
                self.assertIn(message, err)
                self.assertFalse(os.path.exists(self.target))
        code, _, err = self.write_status({"scope": {" Straße\t  Notes ": False, "Shipping": True}})
        self.assertEqual(code, 0, err)
        self.assertEqual(self.doc()["scope"], {"strasse notes": False})

    def test_full_write_drops_omitted_scope_and_reports_it(self):
        code, _, err = self.write_status({"scope": {"release": False}})
        self.assertEqual(code, 0, err)
        self.assertEqual(self.doc()["scope"], {"release": False})
        code, _, err = self.write_status({"working_on": "Reviewing docs"})
        self.assertEqual(code, 0, err)
        self.assertNotIn("scope", self.doc())
        self.assertIn('this write drops the scope the last status declared; send "scope" on every write', err)

    def test_takeover_full_write_keeps_omitted_scope(self):
        code, _, err = self.write_status({"scope": {"release": False}})
        self.assertEqual(code, 0, err)
        self.reg("My Session", "sid-next", pid=300)
        code, out, err = self.write_status({"working_on": "Reviewing docs"})
        self.assertEqual(code, 0, err)
        self.assertIn("took over status file from session sid-9", out)
        self.assertEqual(self.doc()["sessionId"], "sid-next")
        self.assertEqual(self.doc()["scope"], {"release": False})
        self.assertNotIn("drops the scope", err)

    def test_unnamed_write_uses_clean_folder_and_id(self):
        self.reg("Quick Fox", "abcdef01-2345", pid=300,
                 extra={"nameSource": "derived", "cwd": "/Users/alex/My\x1b Project/"})
        target = os.path.join(self.paths["status"], "my-project-abcdef01.json")
        self.assertEqual(self.write_status({}, "--print-path"), (0, target + "\n", ""))
        code, _, err = self.write_status({"working_on": "Reviewing docs"})
        self.assertEqual(code, 0, err)
        self.assertEqual(os.listdir(self.paths["status"]), [os.path.basename(target)])
        with open(target) as fh:
            doc = json.load(fh)
        self.assertEqual(doc["session"], "My Project abcdef01")
        self.assertEqual(doc["sessionId"], "abcdef01-2345")
        self.assertIs(doc["unnamed"], True)
        code, out, err = self.command("show", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), doc)

    def test_unnamed_status_uses_session_when_no_folder(self):
        self.reg("Quick Fox", "abcdef01-2345", pid=300, extra={"nameSource": "derived", "cwd": None})
        code, _, err = self.command("working-on", "Reviewing docs")
        self.assertEqual(code, 0, err)
        with open(os.path.join(self.paths["status"], "session-abcdef01.json")) as fh:
            doc = json.load(fh)
        self.assertEqual(doc["session"], "session abcdef01")
        self.assertIs(doc["unnamed"], True)

    def test_unnamed_helpers_keep_existing_refusal(self):
        for name, entrypoint in (("wt-docs", "cli"), ("Quick Fox", "sdk-cli")):
            with self.subTest(name=name, entrypoint=entrypoint):
                self.reg(name, "abcdef01-2345", pid=300,
                         extra={"nameSource": "derived", "entrypoint": entrypoint})
                for code, _, err in (self.command("working-on", "Reviewing docs"),
                                     self.write_status({"working_on": "Reviewing docs"})):
                    self.assertEqual(code, 3, err)
                    self.assertIn("helper sessions don't write status; the session that started you does", err)
                self.assertEqual(os.listdir(self.paths["status"]), [])

    def test_forced_derived_helper_keeps_its_registry_name(self):
        self.reg("wt-docs", "abcdef01-2345", pid=300,
                 extra={"nameSource": "derived", "cwd": "/Users/alex/docs"})
        target = os.path.join(self.paths["status"], "wt-docs.json")
        self.assertEqual(self.write_status({}, "--print-path"), (0, target + "\n", ""))
        code, _, err = self.write_status({"working_on": "Reviewing docs"}, "--force")
        self.assertEqual(code, 0, err)
        code, out, err = self.command("--force", "show", "--json")
        self.assertEqual(code, 0, err)
        doc = json.loads(out)
        self.assertEqual(doc["session"], "wt-docs")
        self.assertEqual(doc["working_on"], "Reviewing docs")
        self.assertNotIn("unnamed", doc)

    def test_unnamed_rename_keeps_items_and_ids(self):
        sid = "abcdef01-2345"
        extra = {"nameSource": "derived", "cwd": "/Users/alex/docs"}
        automatic = os.path.join(self.paths["status"], "docs-abcdef01.json")
        renamed = os.path.join(self.paths["status"], "release-docs.json")
        for writer in ("status", "write-status"):
            with self.subTest(writer=writer):
                self.reg("Quick Fox", sid, pid=300, extra=extra)
                code, _, err = self.command("question", "add", "Which form?")
                self.assertEqual(code, 0, err)
                self.assertEqual(self.command("todo", "add", "Send form", "--due", "2026-12-10")[0], 0)
                with open(automatic) as fh:
                    before = json.load(fh)
                self.assertIs(before["unnamed"], True)
                self.reg("Release Docs", sid, pid=300, extra={**extra, "nameSource": "user"})
                if writer == "status":
                    code, _, err = self.command("working-on", "Reviewing docs")
                else:
                    code, _, err = self.write_status({"working_on": "Reviewing docs", "questions": ["Which form?"],
                        "upcoming": [{"what": "Send form", "due": "2026-12-10", "kind": "todo"}]})
                self.assertEqual(code, 0, err)
                self.assertFalse(os.path.exists(automatic))
                with open(renamed) as fh:
                    after = json.load(fh)
                self.assertEqual(after["session"], "Release Docs")
                self.assertEqual(after["sessionId"], sid)
                self.assertNotIn("unnamed", after)
                self.assertEqual(after["questions"], before["questions"])
                self.assertEqual(after["upcoming"], before["upcoming"])
                os.unlink(renamed)

    def test_unnamed_sessions_in_one_folder_have_distinct_files(self):
        for sid in ("abcdef01-2345", "fedcba98-7654"):
            self.reg("Quick Fox", sid, pid=300, extra={"nameSource": "derived", "cwd": "/Users/alex/docs"})
            code, _, err = self.write_status({"working_on": "Reviewing docs"})
            self.assertEqual(code, 0, err)
        self.assertEqual(sorted(os.listdir(self.paths["status"])), ["docs-abcdef01.json", "docs-fedcba98.json"])

    def test_commands_and_legacy_readers(self):
        due = (datetime.now().astimezone().date() + timedelta(days=3)).isoformat()
        self.assertEqual(self.command("todo", "add", "Send form", "--due", due)[0], 0)
        item = self.doc()["upcoming"][0]
        self.assertRegex(item["id"], r"^[0-9a-f]{8}$")
        self.assertNotIn("yours", item)
        self.assertEqual(self.command("question", "add", "Which form?")[0], 0)
        q = self.doc()["questions"][0]
        self.assertRegex(q["id"], r"^[0-9a-f]{8}$")
        self.assertEqual(data.items_of(self.doc()["questions"])[0][0], "Which form?")
        self.assertEqual(data.session_upcoming(self.doc(), "My Session", [])[0]["what"], "Send form")
        self.assertEqual(prune.open_items(self.doc()), (1, 1))
        self.assertEqual(resume.left_of(self.doc())["questions"], 1)
        self.assertEqual(self.command("working-on", "Waiting for form")[0], 0)
        code, out, _ = self.command("show", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["working_on"], "Waiting for form")
        self.assertEqual(self.command("question", "answer", q["id"])[0], 0)
        self.assertEqual(self.command("todo", "done", item["id"])[0], 0)
        self.assertEqual(self.doc()["questions"], [])
        self.assertEqual(self.doc()["upcoming"], [])

    def test_ambiguous_match_refused_with_candidates(self):
        self.command("todo", "add", "Send first form", "--due", "2026-12-10")
        self.command("todo", "add", "Send second form", "--due", "2026-12-11")
        before = self.raw()
        code, _, err = self.command("todo", "remove", "form")
        self.assertEqual(code, 2)
        self.assertIn("Send first form", err)
        self.assertIn("Send second form", err)
        self.assertEqual(self.raw(), before)
        code, _, err = self.command("todo", "remove", "missing")
        self.assertEqual(code, 2)
        self.assertIn("Send first form", err)
        self.assertEqual(self.raw(), before)

    def test_clear_one_list_preserves_other_fields(self):
        self.command("todo", "add", "Send form", "--due", "2026-12-10")
        self.command("question", "add", "Which form?")
        self.command("working-on", "Waiting")
        self.assertEqual(self.command("clear", "--questions")[0], 0)
        self.assertEqual(self.doc()["questions"], [])
        self.assertEqual(len(self.doc()["upcoming"]), 1)
        self.assertEqual(self.command("clear", "--upcoming")[0], 0)
        self.assertEqual(self.doc()["upcoming"], [])
        self.assertEqual(self.doc()["working_on"], "Waiting")

    def test_legacy_items_gain_ids_without_changing_reader_text(self):
        legacy = {"upcoming": [{"what": "Legacy", "due": "2026-12-10"}], "questions": ["Old question"]}
        self.status("my-session.json", sessionId="sid-9", **legacy)
        self.assertEqual(self.write_status(legacy)[0], 0)
        code, out, _ = self.command("show")
        self.assertEqual(code, 0)
        self.assertIn("Old question", out)
        self.assertNotIn("id", self.doc()["upcoming"][0])
        self.assertEqual(self.command("todo", "edit", "Legacy", "--snooze", "3d")[0], 0)
        doc = self.doc()
        self.assertIn("snoozed_until", doc["upcoming"][0])
        self.assertEqual(doc["upcoming"][0]["what"], "Legacy")
        self.assertEqual(doc["questions"][0]["q"], "Old question")
        self.assertIn("id", doc["upcoming"][0])
        self.assertIn("id", doc["questions"][0])

    def test_legacy_items_show_the_same_id_on_every_call(self):
        self.write_status({"upcoming": [{"what": "Legacy", "due": "2026-12-10"}],
                           "questions": ["Old question", "Old question"]})
        first = self.command("show")[1]
        self.assertEqual(self.command("show")[1], first)
        code, _, err = self.command("question", "answer", "zzzz")
        self.assertNotEqual(code, 0)
        _, _, err2 = self.command("question", "answer", "zzzz")
        self.assertEqual(err, err2)
        ident = first.split("Questions:")[1].split()[0]
        self.assertRegex(ident, "^[0-9a-f]{8}$")
        self.assertIn(ident, err)
        code, out, err = self.command("question", "answer", ident)
        self.assertEqual(code, 0, err)
        self.assertIn(ident, out)
        doc = self.doc()
        self.assertEqual([q["q"] for q in doc["questions"]], ["Old question"])
        self.assertNotIn(ident, [q["id"] for q in doc["questions"]])
        self.assertEqual(len({q["id"] for q in doc["questions"]} | {doc["upcoming"][0]["id"]}), 2)

    def test_write_status_guard_and_explicit_change(self):
        due = (datetime.now().astimezone().date() + timedelta(days=3)).isoformat()
        later = (datetime.now().astimezone().date() + timedelta(days=10)).isoformat()
        self.write_status({"upcoming": [{"what": "Send form", "due": due}]})
        before = self.raw()
        code, _, err = self.write_status({"working_on": "x"})
        self.assertEqual(code, 2)
        self.assertIn("Send form", err)
        self.assertEqual(self.raw(), before)
        code, _, _ = self.write_status({"upcoming": [{"what": "Send form", "due": later}]})
        self.assertEqual(code, 2)
        self.assertEqual(self.raw(), before)
        code, _, _ = self.write_status({"upcoming": [{"what": "Send form", "due": later}]}, "--change", "Send form")
        self.assertEqual(code, 0)
        code, _, err = self.write_status({"session": "untrusted", "sessionId": "wrong", "updated": "old",
                                          "upcoming": []}, "--drop", "Send form")
        self.assertEqual(code, 0, err)
        self.assertIn("Send form", err)
        self.assertEqual(self.doc()["sessionId"], "sid-9")

    def test_guard_compares_timed_due_with_end_of_local_day(self):
        self.enterContext(mock.patch.object(data, "LOCAL_TZ", timezone(timedelta(hours=-7))))
        code, _, err = self.command("todo", "add", "Send form", "--due", "2026-12-03T09:00-07:00")
        self.assertEqual(code, 0, err)
        item = self.doc()["upcoming"][0]
        before = self.raw()
        date_only = {"upcoming": [dict(item, due="2026-12-03")]}
        code, _, err = self.write_status(date_only)
        self.assertEqual(code, 2, err)
        self.assertIn("refusing to change protected item 'Send form'", err)
        self.assertEqual(self.raw(), before)
        code, _, err = self.write_status(date_only, "--change", item["id"])
        self.assertEqual(code, 0, err)
        code, _, err = self.write_status({"upcoming": [dict(item, due="2026-12-03T18:00-07:00")]})
        self.assertEqual(code, 0, err)
        self.assertTrue(self.doc()["upcoming"][0]["due"].startswith("2026-12-03T18:00"))

    def test_guard_accepts_whitespace_around_stored_due(self):
        item = {"what": "Send form", "due": "2026-12-03"}
        code, _, err = self.write_status({"upcoming": [item]})
        self.assertEqual(code, 0, err)
        doc = self.doc()
        doc["upcoming"][0]["due"] = "  2026-12-03 \t"
        with open(self.target, "w") as fh:
            json.dump(doc, fh)
        code, _, err = self.write_status({"upcoming": [item]})
        self.assertEqual(code, 0, err)

    def test_far_future_item_is_protected(self):
        far = (datetime.now().astimezone().date() + timedelta(days=90)).isoformat()
        payload = {"upcoming": [{"what": "Far event", "due": far}]}
        self.assertEqual(self.write_status(payload)[0], 0)
        before = self.raw()
        code, _, err = self.write_status({"upcoming": []})
        self.assertEqual(code, 2)
        self.assertIn("Far event", err)
        self.assertEqual(self.raw(), before)
        self.assertEqual(self.write_status({"upcoming": []}, "--drop", "Far event")[0], 0)
        self.assertEqual(self.doc()["upcoming"], [])
        self.assertEqual(self.write_status(payload)[0], 0)
        self.assertEqual(self.command("todo", "done", "Far event")[0], 0)
        self.assertEqual(self.doc()["upcoming"], [])

    def test_removing_the_legacy_key_needs_no_override(self):
        item = {"what": "Send the form", "due": "2026-12-10", "id": "aaaa0001"}
        with open(self.target, "w") as fh:
            json.dump({"sessionId": "sid-9", "upcoming": [dict(item, yours=True)]}, fh)
        code, _, err = self.write_status({"upcoming": [item]})
        self.assertEqual(code, 0, err)
        self.assertNotIn("yours", err)
        self.assertEqual(self.doc()["upcoming"][0]["id"], item["id"])

    def test_done_marker_completes_an_item(self):
        item = {"what": "Send the form", "due": "2026-12-10"}
        self.assertEqual(self.write_status({"upcoming": [item]})[0], 0)
        code, _, err = self.write_status({"upcoming": [dict(item, done=True)]})
        self.assertEqual(code, 0, err)
        self.assertEqual(self.doc()["upcoming"], [])

    def test_done_marker_completes_an_item_with_an_unreadable_stored_due(self):
        item = {"id": "aaaa0001", "what": "Send the form", "due": "bad-date"}
        Path(self.target).write_text(json.dumps({"sessionId": "sid-9", "upcoming": [item]}))
        completed = {"id": item["id"], "what": item["what"], "done": True}
        code, _, err = self.write_status({"upcoming": [completed]})
        self.assertEqual(code, 0, err)
        self.assertIn("removed aaaa0001: Send the form", err)
        self.assertEqual(self.doc()["upcoming"], [])

    def test_write_protects_each_stored_reminder_until_named_or_dated(self):
        text = "Pick a venue"
        dated = {"what": text, "kind": "todo", "due": "2026-12-10"}
        Path(self.target).write_text(json.dumps({"sessionId": "sid-9", "remind": [text, text]}))
        before = self.raw()
        for payload in ({}, {"remind": [text]}, {"upcoming": [dated]}):
            with self.subTest(payload=payload):
                code, _, err = self.write_status(payload)
                self.assertEqual(code, 2, err)
                self.assertIn("refusing to drop protected item 'Pick a venue'", err)
                self.assertEqual(self.raw(), before)
        code, _, err = self.write_status({"upcoming": [dated], "remind": [text]})
        self.assertEqual(code, 0, err)
        dated["id"] = self.doc()["upcoming"][0]["id"]
        self.assertEqual(self.doc()["upcoming"], [dated])
        self.assertEqual(self.doc()["remind"], [text])
        # The text names a dated item and a reminder; the write keeps the dated item, so it drops the reminder.
        code, _, err = self.write_status({"upcoming": [dated]}, "--drop", text)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.doc()["upcoming"], [dated])
        self.assertNotIn("remind", self.doc())
        Path(self.target).write_text(json.dumps({"sessionId": "sid-9", "remind": [text]}))
        code, _, err = self.write_status({"upcoming": [{"what": text, "kind": "todo"}]})
        self.assertEqual(code, 1, err)
        self.assertIn("every to-do needs a due date", err)
        code, _, err = self.write_status({}, "--drop", text.upper())
        self.assertEqual(code, 0, err)
        self.assertNotIn("remind", self.doc())

    def test_status_edit_strips_legacy_keys(self):
        items = [{"what": "Send the form", "yours": value} for value in (True, False, "yes")]
        with open(self.target, "w") as fh:
            json.dump({"sessionId": "sid-9", "upcoming": items}, fh)
        code, _, err = self.command("working-on", "Reading the form")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.doc()["upcoming"]), len(items))
        for item in self.doc()["upcoming"]:
            self.assertNotIn("yours", item)

    def test_duplicate_items_cannot_be_silently_collapsed_or_named_ambiguously(self):
        due = (datetime.now().astimezone().date() + timedelta(days=2)).isoformat()
        item = {"what": "Repeated", "due": due}
        self.write_status({"upcoming": [item, item]})
        before = self.raw()
        code, _, err = self.write_status({"upcoming": [item]})
        self.assertEqual(code, 2)
        self.assertIn("Repeated", err)
        self.assertEqual(self.raw(), before)
        code, _, err = self.write_status({"upcoming": []}, "--drop", "Repeated")
        self.assertEqual(code, 2)
        self.assertIn("candidates", err)
        self.assertEqual(self.raw(), before)

    def test_concurrent_adds_keep_both(self):
        results = []
        def add(name):
            results.append(self.command("question", "add", name)[0])
        threads = [threading.Thread(target=add, args=(name,)) for name in ("First?", "Second?")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(results), [0, 0])
        self.assertEqual({x["q"] for x in self.doc()["questions"]}, {"First?", "Second?"})

    def test_clear_takes_over_stopped_session_and_keeps_items(self):
        self.write_status({"persona": "Robin", "working_on": "old", "questions": ["Keep?"],
                           "upcoming": [{"what": "Keep task", "due": "2026-12-10"}]})
        legacy = {**self.doc(), "remind": ["Keep note"]}
        with open(self.target, "w") as fh:
            json.dump(legacy, fh)
        self.command("working-on", "old")  # assign stable IDs to both items
        previous = self.doc()
        self.reg("My Session", "sid-new", pid=300)
        code, out, err = self.command("working-on", "new")
        self.assertEqual(code, 0, err)
        self.assertIn("took over status file from session sid-9 (no longer running)", out)
        expected = {**previous, "sessionId": "sid-new", "working_on": "new", "taken_over_from": ["sid-9"]}
        expected["updated"] = self.doc()["updated"]
        self.assertEqual(self.doc(), expected)

    def test_successor_write_takes_over_and_keeps_other_fields(self):
        self.command("question", "add", "Keep?")
        self.command("todo", "add", "Keep task", "--due", "2026-12-10")
        previous = self.doc()
        legacy = {**previous, "upcoming": [dict(previous["upcoming"][0], yours=False)]}
        with open(self.target, "w") as fh:
            json.dump(legacy, fh)
        self.reg("My Session", "sid-next", pid=300)
        code, out, err = self.write_status({"working_on": "new"}, "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["upcoming"], previous["upcoming"])
        self.assertEqual(self.doc(), legacy)
        code, out, err = self.write_status({"working_on": "new"})
        self.assertEqual(code, 0, err)
        self.assertIn("took over status file from session sid-9 (no longer running)", out)
        self.assertEqual(self.doc()["questions"], previous["questions"])
        self.assertEqual(self.doc()["upcoming"], previous["upcoming"])

    def rename_onto_stopped_name(self):
        """sid-9 owns my-session.json with items, is renamed to "Bar", and bar.json is sid-2's (stopped)."""
        self.command("question", "add", "Keep?")
        self.command("todo", "add", "Keep task", "--due", "2026-12-10")
        mine = self.doc()
        bar = os.path.join(self.paths["status"], "bar.json")
        with open(bar, "w") as fh:
            json.dump({"session": "Bar", "sessionId": "sid-2", "updated": "2026-11-01T09:00:00+00:00",
                       "working_on": "stopped work", "questions": [{"q": "Theirs?", "id": "0badf00d"}]}, fh)
        with open(bar, "rb") as fh:
            stopped = fh.read()
        self.reg("Bar", "sid-9", pid=300)
        return mine, bar, stopped

    def assert_kept_own_file(self, mine, bar, stopped, out, err):
        parked = os.path.join(self.paths["status"], prune.PRUNED, "bar.json")
        self.assertTrue(os.path.realpath(parked).startswith(os.path.realpath(self.tmp.name)))
        with open(bar) as fh:
            now = json.load(fh)
        self.assertEqual(now["sessionId"], "sid-9")
        self.assertEqual(now["session"], "Bar")
        self.assertEqual(now["questions"], mine["questions"] + [{"q": "Theirs?", "id": "0badf00d"}])
        self.assertEqual(now["upcoming"], mine["upcoming"])
        self.assertFalse(os.path.exists(self.target))
        with open(parked, "rb") as fh:
            self.assertEqual(fh.read(), stopped)
        self.assertIn("moved the stopped session sid-2's status file aside to %s" % parked, out)
        self.assertNotIn("took over", out)
        self.assertNotIn("removed", err)

    def test_rename_onto_stopped_name_keeps_own_items_via_status(self):
        mine, bar, stopped = self.rename_onto_stopped_name()
        self.status("earlier.json", session="Earlier", sessionId="sid-9", updated="2020-01-01T00:00:00Z",
                    questions=[{"q": "Obsolete?"}])
        code, out, err = self.command("working-on", "renamed")
        self.assertEqual(code, 0, err)
        self.assert_kept_own_file(mine, bar, stopped, out, err)

    def test_rename_refuses_stale_snapshot_and_leaves_both_files_unchanged(self):
        self.assertEqual(self.command("working-on", "Beta work")[0], 0)
        beta = Path(self.target)
        alpha = beta.with_name("alpha.json")
        self.reg("Alpha", "sid-alpha", pid=2 ** 22 + 12345)
        beta_ppids, self.ppids = self.ppids, {500: 2 ** 22 + 12345}
        payload = {"questions": [{"q": "Approve the estimate?", "id": "aaaa1111"}]}
        self.assertEqual(self.write_status(payload)[0], 0)
        self.assertEqual(self.command("question", "answer", "aaaa1111")[0], 0)
        self.ppids = beta_ppids
        self.reg("Alpha", "sid-9", pid=300)
        before = (alpha.read_bytes(), beta.read_bytes())
        code, _, err = self.write_status(payload)
        self.assertEqual(code, 2, err)
        self.assertIn("--revive aaaa1111", err)
        self.assertEqual((alpha.read_bytes(), beta.read_bytes()), before)
        self.assertFalse(alpha.with_name(prune.PRUNED).exists())

        self.assertEqual(self.write_status(json.loads(before[1]))[0], 0)
        self.assertEqual(self.write_status(payload)[0], 2)
        self.assertEqual(self.write_status(json.loads(alpha.read_bytes()))[0], 0)

    def test_rename_carry_skips_cleared_ids_and_content_but_keeps_expired_items(self):
        now = datetime(2026, 12, 16, 9, tzinfo=timezone.utc)
        cleared = {"q": "Approve the estimate?", "id": "aaaa1111"}
        expired = {"q": "Old question?", "id": "bbbb2222"}
        self.assertEqual(self.write_status({"questions": [expired]}, now=now - timedelta(days=15))[0], 0)
        self.assertEqual(self.command("question", "answer", expired["id"], now=now - timedelta(days=15))[0], 0)
        self.assertEqual(self.write_status({"questions": [cleared]}, now=now)[0], 0)
        self.assertEqual(self.command("question", "answer", cleared["id"], now=now)[0], 0)
        self.status("alpha.json", session="Alpha", sessionId="sid-alpha", questions=[
            {**cleared, "q": "An older version of the question?"}, cleared["q"],
            {**cleared, "id": "cccc3333"}, expired])
        self.reg("Alpha", "sid-9", pid=300)
        self.target = os.path.join(self.paths["status"], "alpha.json")
        self.assertEqual(self.command("working-on", "Beta work", now=now)[0], 0)
        code, _, err = self.write_status(self.doc(), now=now)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.doc()["questions"], [expired])
        self.assertEqual([x["id"] for x in self.doc()["cleared"]], [cleared["id"]])

    def test_rename_onto_stopped_name_keeps_own_items_via_write_status(self):
        mine, bar, stopped = self.rename_onto_stopped_name()
        code, out, err = self.write_status({"working_on": "renamed", "questions": ["Keep?"],
                                            "upcoming": [{"what": "Keep task", "due": "2026-12-10",
                                                          "kind": "todo"}]})
        self.assertEqual(code, 0, err)
        self.assert_kept_own_file(mine, bar, stopped, out, err)

    def test_rename_onto_stopped_name_guards_own_items(self):
        mine, bar, stopped = self.rename_onto_stopped_name()
        for fields, label in (({}, "Keep?"), ({"questions": ["Keep?"]}, "Keep task")):
            with self.subTest(label=label):
                code, out, err = self.write_status({"working_on": "renamed", **fields})
                self.assertEqual(code, 2, out)
                self.assertIn("refusing to drop protected item %r" % label, err)
        with open(bar, "rb") as fh:
            self.assertEqual(fh.read(), stopped)
        self.assertEqual(self.doc(), mine)
        self.assertFalse(os.path.exists(os.path.join(self.paths["status"], prune.PRUNED)))

    def test_rename_onto_stopped_name_dry_run_moves_nothing(self):
        mine, bar, stopped = self.rename_onto_stopped_name()
        code, out, err = self.write_status({"working_on": "renamed", "questions": ["Keep?"],
                                            "upcoming": [{"what": "Keep task", "due": "2026-12-10",
                                                          "kind": "todo"}]}, "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["questions"], mine["questions"] + [{"q": "Theirs?", "id": "0badf00d"}])
        with open(bar, "rb") as fh:
            self.assertEqual(fh.read(), stopped)
        self.assertEqual(self.doc(), mine)
        self.assertFalse(os.path.exists(os.path.join(self.paths["status"], prune.PRUNED)))

    STOPPED_ALPHA = {
        "session": "Alpha", "sessionId": "sid-2", "updated": "2026-11-01T09:00:00+00:00", "working_on": "alpha work",
        "upcoming": [{"id": "cccc3333", "what": "Overdue form", "due": "2026-11-20", "kind": "deadline", "yours": True},
                     {"id": "eeee5555", "what": "Finished", "due": "2026-11-21", "kind": "todo", "yours": True,
                      "done": True},
                     {"id": "aaaa0001", "what": "Same id as mine", "due": "2026-11-22", "kind": "todo",
                      "yours": False}],
        "questions": [{"id": "dddd4444", "q": "Which form?"}],
        "watches": [{"kind": "pr_stale", "repo": "example-org/widget", "days": 2},
                    {"kind": "pr_checks_failed", "repo": "example-org/mine"}]}

    def rename_beta_onto_stopped_alpha(self):
        """sid-9 owns beta.json, then is renamed Alpha; alpha.json is stopped sid-2's, with open items."""
        self.reg("Beta", "sid-9", pid=300)
        self.target = os.path.join(self.paths["status"], "beta.json")
        code, _, err = self.write_status({
            "working_on": "beta work", "questions": [{"q": "Mine?", "id": "aaaa0002"}],
            "upcoming": [{"id": "aaaa0001", "what": "My task", "due": "2026-12-10", "kind": "todo"}],
            "watches": [{"kind": "pr_checks_failed", "repo": "Example-Org/Mine"}]})
        self.assertEqual(code, 0, err)
        alpha = os.path.join(self.paths["status"], "alpha.json")
        with open(alpha, "w") as fh:
            json.dump(self.STOPPED_ALPHA, fh)
        with open(alpha, "rb") as fh:
            stopped = fh.read()
        self.reg("Alpha", "sid-9", pid=300)
        return alpha, stopped

    def assert_carried(self, alpha, stopped, out):
        with open(alpha) as fh:
            now = json.load(fh)
        self.assertEqual((now["session"], now["sessionId"]), ("Alpha", "sid-9"))
        self.assertEqual([x["id"] for x in now["upcoming"]], ["aaaa0001", "cccc3333"])
        self.assertEqual(now["upcoming"][0]["what"], "My task")
        self.assertEqual(now["upcoming"][1], {k: v for k, v in self.STOPPED_ALPHA["upcoming"][0].items()
                                              if k != "yours"})
        self.assertTrue(all("yours" not in item for item in now["upcoming"]))
        self.assertEqual(now["questions"], [{"q": "Mine?", "id": "aaaa0002"}, {"id": "dddd4444", "q": "Which form?"}])
        self.assertEqual(now["watches"], [{"kind": "pr_checks_failed", "repo": "Example-Org/Mine"},
                                          {"kind": "pr_stale", "repo": "example-org/widget", "days": 2}])
        self.assertFalse(os.path.exists(self.target))
        parked = os.path.join(self.paths["status"], prune.PRUNED, "alpha.json")
        with open(parked, "rb") as fh:
            self.assertEqual(fh.read(), stopped)
        self.assertIn("moved the stopped session sid-2's status file aside to %s" % parked, out)
        self.assertIn("carried from session sid-2: 1 upcoming item (cccc3333), 1 question (dddd4444), "
                      "1 watch (pr_stale example-org/widget)", out)

    def test_takeover_requires_matching_name_and_valid_stored_upcoming(self):
        self.reg("My-Session", "sid-9", pid=300)
        self.status("my-session.json", session="My Session", sessionId="stopped")
        before = self.raw()
        self.assertEqual(self.command("working-on", "New")[0], 2)
        self.assertEqual(self.write_status({})[0], 2)
        self.assertEqual(self.raw(), before)
        self.reg("My Session", "sid-9", pid=300)
        for malformed in (5, "text", [5]):
            self.status("my-session.json", session="My Session", sessionId="stopped", upcoming=malformed)
            before = self.raw()
            self.assertEqual(self.write_status({})[0], 2)
            self.assertEqual(self.raw(), before)
        self.status("my-session.json", session="My Session", sessionId="stopped")
        self.assertEqual(self.write_status({})[0], 0)
        self.assertNotIn("upcoming", self.doc())
        self.reg("My-Session", "sid-9", pid=300)
        self.assertEqual(self.command("working-on", "New")[0], 0)

    def test_rename_uses_free_slots_in_the_replacement_and_keeps_one_hold(self):
        mine = {"id": "abcd1234", "what": "Draft", "snoozed_until": "2099-01-01"}
        other = {"id": "abcd1234", "what": "Draft", "done_at": "2026-01-01T12:00:00Z"}
        doc = {"upcoming": [mine]}
        write_status.carry({"upcoming": [other]}, doc)
        self.assertNotIn("done_at", mine)
        watches = [{"kind": "pr_stale", "repo": "example-org/repo%d" % n} for n in range(50)]
        self.status("my-session.json", session="My Session", sessionId="sid-9",
                    updated="2026-01-01T09:00:00Z", watches=watches)
        self.reg("Alpha", "sid-9", pid=300)
        extra = {"kind": "pr_stale", "repo": "example-org/widget"}
        self.status("alpha.json", session="Alpha", sessionId="stopped", watches=[extra])
        code, _, err = self.write_status({"watches": watches[:1]})
        self.assertEqual(code, 0, err)
        saved = json.loads(Path(self.paths["status"], "alpha.json").read_text())
        self.assertEqual(saved["watches"], [watches[0], extra])

    def test_rename_merges_reminders_and_caps_watches_against_payload(self):
        self.status("my-session.json", session="My Session", sessionId="sid-9",
                    updated="2026-01-01T09:00:00Z", remind=["Keep"])
        self.reg("Alpha", "sid-9", pid=300)
        self.status("alpha.json", session="Alpha", sessionId="stopped", remind=["Keep", "Also"],
                    watches=[{"kind": "bad"}, {"kind": "pr_stale", "repo": "example-org/widget"}])
        watches = [{"kind": "pr_stale", "repo": "example-org/repo%d" % n} for n in range(50)]
        code, out, err = self.write_status({"remind": ["Keep"], "watches": watches})
        self.assertEqual(code, 0, err)
        saved = json.loads(Path(self.paths["status"], "alpha.json").read_text())
        self.assertEqual(saved["remind"], ["Keep", "Also"])
        self.assertEqual(saved["watches"], watches)
        self.assertNotIn("example-org/widget", out)

    def test_source_label_survives_pending_index_transfer(self):
        source = {"kind": "source", "label": "rules", "dest": "/tmp/rules", "url": "https://example.com/rules"}
        self.status("my-session.json", session="My Session", sessionId="sid-9", updated="2026-01-01T09:00:00Z")
        self.status("alpha.json", session="Alpha", sessionId="stopped", watches=[source])
        self.reg("Alpha", "sid-9", pid=300)
        code, out, err = self.write_status({})
        self.assertEqual(code, 0, err)
        self.assertIn("source rules", out)
        self.assertEqual(json.loads(Path(self.paths["status"], "alpha.json").read_text())["watches"], [source])

    def test_rename_onto_stopped_name_carries_open_items_via_status(self):
        alpha, stopped = self.rename_beta_onto_stopped_alpha()
        code, out, err = self.command("working-on", "renamed")
        self.assertEqual(code, 0, err)
        self.assert_carried(alpha, stopped, out)

    def test_rename_onto_stopped_name_keeps_both_idless_same_text_deadlines(self):
        mine = {"what": "Send the form", "kind": "deadline", "due": "2026-12-10"}
        theirs = dict(mine, due="2026-12-03")
        for full_write in (False, True):
            with self.subTest(full_write=full_write):
                self.reg("Beta", "sid-9", pid=300)
                code, _, err = self.write_status({"upcoming": [mine]})
                self.assertEqual(code, 0, err)
                stopped = Path(self.paths["status"], "alpha.json")
                stopped.write_text(json.dumps({"sessionId": "stopped", "upcoming": [theirs]}))
                self.reg("Alpha", "sid-9", pid=300)
                if full_write:
                    code, _, err = self.write_status({"upcoming": [mine]})
                else:
                    code, _, err = self.command("working-on", "renamed")
                self.assertEqual(code, 0, err)
                saved = json.loads(stopped.read_text())["upcoming"]
                self.assertEqual([item["due"] for item in saved], [mine["due"], theirs["due"]])
                stopped.unlink()

    def test_rename_onto_stopped_name_carries_open_items_via_write_status(self):
        alpha, stopped = self.rename_beta_onto_stopped_alpha()
        code, out, err = self.write_status({"working_on": "renamed", "questions": [{"q": "Mine?", "id": "aaaa0002"}],
                                            "upcoming": [{"id": "aaaa0001", "what": "My task", "due": "2026-12-10",
                                                          "kind": "todo"}],
                                            "watches": [{"kind": "pr_checks_failed", "repo": "Example-Org/Mine"}]})
        self.assertEqual(code, 0, err)
        self.assert_carried(alpha, stopped, out)
        self.assertNotIn("removed", err)
        self.assertNotIn("drops", err)

    def test_carried_items_survive_and_the_parked_copy_restores(self):
        alpha, stopped = self.rename_beta_onto_stopped_alpha()
        self.assertEqual(self.command("working-on", "renamed")[0], 0)
        self.reg("Gamma", "sid-9", pid=300)
        code, _, err = self.command("working-on", "renamed again")
        self.assertEqual(code, 0, err)
        with open(os.path.join(self.paths["status"], "gamma.json")) as fh:
            self.assertIn("cccc3333", [x["id"] for x in json.load(fh)["upcoming"]])
        self.assertFalse(os.path.exists(alpha))
        msg, ok = prune.restore_named(self.paths["status"], "Alpha")
        self.assertTrue(ok, msg)
        with open(alpha, "rb") as fh:
            self.assertEqual(fh.read(), stopped)

    def test_carried_ids_and_session_id_print_clean(self):
        """The stopped file was written by another session: its ids reach the screen only cleaned."""
        hostile = "cc\x1b[2J\u2028\u202e" + "x" * 80
        for via in ("status", "write-status"):
            with self.subTest(via=via):
                self.setUp()
                alpha, _ = self.rename_beta_onto_stopped_alpha()
                with open(alpha) as fh:
                    doc = json.load(fh)
                doc["sessionId"] = "sid-\x1b]0;evil\x07\u2029" + "y" * 80
                doc["upcoming"][0]["id"] = hostile
                doc["questions"][0]["id"] = hostile + "q"
                doc["watches"][0]["repo"] = "example-org/\x1b[31mwidget\u2028"
                with open(alpha, "w") as fh:
                    json.dump(doc, fh)
                if via == "status":
                    code, out, err = self.command("working-on", "renamed")
                else:
                    code, out, err = self.write_status({
                        "working_on": "renamed", "questions": [{"q": "Mine?", "id": "aaaa0002"}],
                        "upcoming": [{"id": "aaaa0001", "what": "My task", "due": "2026-12-10", "kind": "todo"}]})
                self.assertEqual(code, 0, err)
                for bad in ("\x1b", "\x07", "\u2028", "\u2029", "\u202e"):
                    self.assertNotIn(bad, out)
                lines = out.splitlines()
                self.assertEqual(len(lines), len(out.split("\n")) - 1, repr(out))
                moved = [ln for ln in lines if ln.startswith("moved the stopped session ")]
                carried = [ln for ln in lines if ln.startswith("carried from session ")]
                self.assertEqual((len(moved), len(carried)), (1, 1), lines)
                self.assertIn("1 upcoming item (cc[2J", carried[0])
                self.assertIn("1 question (cc[2J", carried[0])
                self.assertNotIn("pr_stale", carried[0])
                self.assertNotIn("x" * 41, out)
                self.assertNotIn("y" * 41, out)
                with open(alpha) as fh:
                    self.assertIn(hostile, [x["id"] for x in json.load(fh)["upcoming"]])
                if via == "status":
                    # The carried items now live in the caller's file; later output about them is clean too.
                    code, _, err = self.command("todo", "done", "nothing like it")
                    self.assertEqual(code, 2)
                    for bad in ("\x1b", "\u2028", "\u202e"):
                        self.assertNotIn(bad, err)
                    for argv in (("show",), ("todo", "done", "Overdue form"), ("question", "answer", "Which form")):
                        code, out, err = self.command(*argv)
                        self.assertEqual(code, 0, (argv, err))
                        self.assertIn("cc[2J", out, argv)
                        for bad in ("\x1b", "\u2028", "\u202e"):
                            self.assertNotIn(bad, out, argv)

    def test_rename_carry_dry_run_moves_nothing(self):
        alpha, stopped = self.rename_beta_onto_stopped_alpha()
        mine = self.doc()
        code, out, err = self.write_status({"working_on": "renamed", "upcoming": mine["upcoming"]}, "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertEqual([x["id"] for x in json.loads(out)["upcoming"]], ["aaaa0001", "cccc3333"])
        self.assertEqual([x["id"] for x in json.loads(out)["questions"]], ["dddd4444"])
        with open(alpha, "rb") as fh:
            self.assertEqual(fh.read(), stopped)
        self.assertEqual(self.doc(), mine)
        self.assertFalse(os.path.exists(os.path.join(self.paths["status"], prune.PRUNED)))

    def test_two_live_sessions_refuse_takeover_without_writing(self):
        self.command("question", "add", "Keep?")
        before = self.raw()
        self.reg("My Session", "sid-next", pid=300)
        self.reg("Other Session", "sid-9", pid=301)
        with mock.patch.object(data, "pid_alive", side_effect=lambda pid: pid == 301):
            for action in (lambda: self.command("working-on", "new"),
                           lambda: self.write_status({"working_on": "new"})):
                code, _, err = action()
                self.assertEqual(code, 2)
                self.assertIn("/rename", err)
                self.assertEqual(self.raw(), before)

    def test_recent_busy_session_refuses_takeover(self):
        self.command("question", "add", "Keep?")
        before = self.raw()
        self.reg("My Session", "sid-next", pid=300)
        self.reg("Former", "sid-9", pid=301,
                 extra={"status": "busy", "updatedAt": int(time.time() * 1000)})
        with mock.patch.object(data, "pid_alive", return_value=False):
            code, _, err = self.write_status({"working_on": "new"})
        self.assertEqual(code, 2, err)
        self.assertIn("/rename", err)
        self.assertEqual(self.raw(), before)

    def test_write_status_reports_removed_questions_without_refusing(self):
        ident = "0badf00d"
        self.assertEqual(self.write_status({"questions": [{"id": ident, "q": "Which form?"}]})[0], 0)
        code, _, err = self.write_status({"questions": []})
        self.assertEqual(code, 0, err)
        self.assertIn("removed question %s: Which form?" % ident, err)
        self.assertEqual(self.doc()["questions"], [])

    def test_invalid_due_names_item_for_stored_and_new_values(self):
        self.write_status({"upcoming": [{"what": "Real task", "due": "2026-12-10"}]})
        doc = self.doc()
        doc["upcoming"][0]["due"] = "bad-date"
        with open(self.target, "w") as fh:
            json.dump(doc, fh)
        code, _, err = self.write_status({})
        self.assertEqual(code, 2, err)
        self.assertIn("invalid due for stored item", err)
        self.assertIn("Real task", err)
        doc["upcoming"][0]["due"] = "2026-12-10"
        with open(self.target, "w") as fh:
            json.dump(doc, fh)
        code, _, err = self.write_status({"upcoming": [{"what": "Real task", "due": "bad-date"}]})
        self.assertEqual(code, 1, err)
        self.assertIn("Real task", err)

    def test_invalid_stored_due_can_be_dropped_only_when_named(self):
        self.command("todo", "add", "Broken task", "--due", "2026-12-10")
        self.command("todo", "add", "Other task", "--due", "2026-12-11")
        doc = self.doc()
        broken, other = doc["upcoming"]
        broken["due"] = "bad-date"
        with open(self.target, "w") as fh:
            json.dump(doc, fh)
        before = self.raw()
        with self.subTest(drop="other item"):
            code, _, err = self.write_status({"upcoming": []}, "--drop", other["id"])
            self.assertEqual(code, 2, err)
            self.assertIn("invalid due for stored item 'Broken task'", err)
            self.assertIn("fleetwatch status todo done %s" % broken["id"], err)
            self.assertEqual(self.raw(), before)
        with self.subTest(drop="broken item"):
            code, _, err = self.write_status({"upcoming": [other]}, "--drop", broken["id"])
            self.assertEqual(code, 0, err)
            self.assertIn("removed %s: Broken task" % broken["id"], err)
            self.assertEqual(self.doc()["upcoming"], [other])

    def test_text_and_kind_edits_under_same_id_need_change(self):
        item = {"what": "Original", "kind": "todo", "id": "aaaa0001", "due": "2026-12-10"}
        with open(self.target, "w") as fh:
            json.dump({"sessionId": "sid-9", "upcoming": [dict(item, yours=False)]}, fh)
        before = self.raw()
        for edits in ({"what": "Rewritten"}, {"kind": "deadline"}):
            changed = {**item, **edits}
            code, _, err = self.write_status({"upcoming": [changed]})
            self.assertEqual(code, 2, err)
            self.assertIn("--change", err)
            self.assertEqual(self.raw(), before)
        self.assertEqual(self.write_status({"upcoming": [{**item, "what": "Rewritten"}]},
                                           "--change", item["id"])[0], 0)

    def test_kind_edits_on_items_without_ids_need_change(self):
        for kind in ("deadline", "milestone"):
            with self.subTest(kind=kind):
                item = {"what": "Send form", "kind": kind, "due": "2026-12-10"}
                self.status("my-session.json", sessionId="sid-9", upcoming=[item])
                self.assertEqual(self.doc()["upcoming"], [item])
                changed = {"upcoming": [dict(item, kind="todo")]}
                code, _, err = self.write_status(changed)
                self.assertEqual(code, 2, err)
                self.assertIn("use --change 'Send form'", err)
                self.assertEqual(self.doc()["upcoming"], [item])
                code, _, err = self.write_status(changed, "--change", "Send form")
                self.assertEqual(code, 0, err)
                self.assertEqual(self.doc()["upcoming"], changed["upcoming"])
                self.assertEqual(self.write_status({"upcoming": []}, "--drop", "Send form")[0], 0)

    def test_casefolded_text_match_with_omitted_id_still_guards_kind(self):
        item = {"what": "Send form", "kind": "deadline", "due": "2026-12-10"}
        stored = dict(item, id="aaaa0001")
        self.assertEqual(self.write_status({"upcoming": [stored]})[0], 0)
        before = self.raw()
        payload = {"upcoming": [dict(item, what="SEND FORM", kind="todo")]}
        code, _, err = self.write_status(payload)
        self.assertEqual(code, 2, err)
        self.assertIn("use --change 'aaaa0001'", err)
        self.assertEqual(self.raw(), before)
        code, _, err = self.write_status(payload, "--change", stored["id"])
        self.assertEqual(code, 0, err)
        self.assertEqual(self.doc()["upcoming"], [dict(payload["upcoming"][0], id=stored["id"])])

    def test_casefolded_idless_text_cannot_bypass_kind_protection(self):
        item = {"what": "Send form", "kind": "deadline", "due": "2026-12-10"}
        self.status("my-session.json", sessionId="sid-9", upcoming=[item])
        before = self.raw()
        for ident in ({}, {"id": "aaaa0001"}):
            with self.subTest(ident=ident):
                payload = {"upcoming": [dict(item, what="SEND FORM", kind="todo", **ident)]}
                code, _, err = self.write_status(payload)
                self.assertEqual(code, 2, err)
                self.assertIn("use --change 'Send form'", err)
                self.assertEqual(self.raw(), before)

    def test_reordered_casefolded_idless_items_match_by_kind_and_due(self):
        item = {"what": "Send form", "kind": "deadline", "due": "2026-12-03"}
        old = [item, dict(item, kind="todo"), dict(item, due="2026-12-10")]
        for entries in (list(reversed(old)), [dict(entry, what="SEND FORM") for entry in reversed(old)]):
            with self.subTest(entries=entries):
                self.status("my-session.json", sessionId="sid-9", upcoming=old)
                code, _, err = self.write_status({"upcoming": entries})
                self.assertEqual(code, 0, err)
                self.assertEqual(self.doc()["upcoming"], entries)

    def test_duplicate_text_replacements_match_ids_before_text(self):
        earlier = (datetime.now().astimezone().date() + timedelta(days=2)).isoformat()
        later = (datetime.now().astimezone().date() + timedelta(days=5)).isoformat()
        self.command("todo", "add", "Repeated", "--due", later)
        self.command("todo", "add", "Repeated", "--due", earlier)
        items = self.doc()["upcoming"]
        code, _, err = self.write_status({"upcoming": list(reversed(items))})
        self.assertEqual(code, 0, err)
        self.assertEqual(self.doc()["upcoming"], list(reversed(items)))

    def test_duplicate_text_cannot_spend_another_items_id(self):
        due = (datetime.now().astimezone().date() + timedelta(days=2)).isoformat()
        self.command("todo", "add", "Repeated", "--due", due)
        self.command("todo", "add", "Repeated", "--due", due)
        first, second = self.doc()["upcoming"]
        before = self.raw()
        code, _, err = self.write_status({"upcoming": [second]}, "--drop", second["id"])
        self.assertEqual(code, 2, err)
        self.assertIn(first["id"], err)
        self.assertEqual(self.raw(), before)

    def test_empty_match_and_short_id_prefix_are_refused(self):
        self.command("question", "add", "Which form?")
        ident = self.doc()["questions"][0]["id"]
        before = self.raw()
        for query in ("", ident[:3]):
            code, _, err = self.command("question", "answer", query)
            self.assertEqual(code, 2, err)
            self.assertEqual(self.raw(), before)
        self.assertEqual(self.command("question", "answer", ident[:4])[0], 0)

    def test_malformed_status_file_names_path_and_move_aside(self):
        with open(self.target, "w") as fh:
            fh.write("{broken")
        for action in (lambda: self.command("working-on", "new"),
                       lambda: self.write_status({"working_on": "new"})):
            code, _, err = action()
            self.assertEqual(code, 2)
            self.assertIn(self.target, err)
            self.assertIn("move it aside", err)
        with open(self.target) as fh:
            self.assertEqual(fh.read(), "{broken")

    def test_fallback_uses_the_later_filename_for_equal_times(self):
        for filename, value in (("z.json", "last"), ("a.json", "first")):
            self.status(filename, session="Former", sessionId="sid-9", working_on=value,
                        updated="2026-01-01T09:00:00Z")
        code, out, err = self.command("show", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["working_on"], "last")

    def test_a_file_the_board_cannot_show_is_carried_forward_not_lost(self):
        self.status("a.json", session="Former", sessionId="sid-9", questions=["Approve the refund?"])
        code, _, err = self.command("working-on", "Reviewing")
        self.assertEqual(code, 0, err)
        self.assertEqual([q["q"] if isinstance(q, dict) else q for q in self.doc()["questions"]],
                         ["Approve the refund?"])

    def test_renamed_write_warns_about_watches_from_old_file(self):
        self.write_status({"watches": [{"kind": "pr_stale", "repo": "example-org/widget", "days": 3}]})
        self.reg("New Name", "sid-9", pid=300)
        code, _, err = self.write_status({"working_on": "new"})
        self.assertEqual(code, 0, err)
        self.assertIn("drops the 1 watch", err)

    def test_theirs_and_alias_are_refused(self):
        for flag in ("--theirs", "--not-yours"):
            for date in ((), ("--due", "2026-12-10")):
                with self.subTest(flag=flag, date=date):
                    code, _, err = self.command("todo", "add", "Team event", *date, flag)
                    self.assertEqual(code, 2, err)
                    self.assertEqual(err, "fleetwatch status: --theirs was removed in 1.4: every to-do is shown to you; "
                                     "keep a session's own task in its notes\n")
                    self.assertFalse(os.path.exists(self.target))

class StatusEdit(Tree):
    """`todo edit` and `question edit` change one item in place and keep its ID."""

    command, write_status, doc, raw = (StatusIntent.command, StatusIntent.write_status,
                                       StatusIntent.doc, StatusIntent.raw)

    def setUp(self):
        super().setUp()
        self.reg("My Session", "sid-9", pid=300)
        self.target = os.path.join(self.paths["status"], "my-session.json")
        self.ppids = {500: 400, 400: 300, 300: 1}
        self.command("todo", "add", "Example item", "--due", "2026-12-04")
        self.command("todo", "add", "Other item", "--due", "2026-12-20", "--kind", "meeting")
        self.command("question", "add", "Which form?")
        self.command("question", "add", "Other question?")
        self.todo = self.doc()["upcoming"][0]
        self.other_todo = self.doc()["upcoming"][1]
        self.question = self.doc()["questions"][0]
        self.other_question = self.doc()["questions"][1]

    def test_edit_due_keeps_id_and_prints_change(self):
        code, out, err = self.command("todo", "edit", self.todo["id"], "--due", "2026-12-11")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, "changed %s: due 2026-12-04 -> 2026-12-11\n" % self.todo["id"])
        self.assertEqual(self.doc()["upcoming"][0], dict(self.todo, due="2026-12-11"))

    def test_edit_text_and_kind(self):
        code, out, _ = self.command("todo", "edit", self.todo["id"], "--text", "Renamed item")
        self.assertEqual(code, 0)
        self.assertIn("text", out)
        self.assertEqual(self.doc()["upcoming"][0], dict(self.todo, what="Renamed item"))
        self.assertEqual(self.command("todo", "edit", self.todo["id"], "--kind", "meeting")[0], 0)
        self.assertEqual(self.doc()["upcoming"][0]["kind"], "meeting")

    def test_edit_all_three_at_once(self):
        code, out, _ = self.command("todo", "edit", self.todo["id"], "--due", "2026-12-11",
                                    "--text", "Renamed item", "--kind", "meeting")
        self.assertEqual(code, 0)
        self.assertEqual(self.doc()["upcoming"][0],
                         {"id": self.todo["id"], "what": "Renamed item", "due": "2026-12-11", "kind": "meeting"})
        for part in ("due 2026-12-04 -> 2026-12-11", "kind todo -> meeting", "text"):
            self.assertIn(part, out)

    def test_edit_leaves_other_items_untouched(self):
        self.command("working-on", "Keep this")
        self.command("todo", "edit", self.todo["id"], "--due", "2026-12-11")
        self.command("question", "edit", self.question["id"], "--text", "Which other form?")
        doc = self.doc()
        self.assertEqual(doc["upcoming"][1], self.other_todo)
        self.assertEqual(doc["questions"][1], self.other_question)
        self.assertEqual(doc["working_on"], "Keep this")

    def test_edit_accepts_a_later_due_date_and_matches_by_prefix(self):
        code, _, err = self.command("todo", "edit", self.todo["id"][:4], "--due", "2027-06-01")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.doc()["upcoming"][0]["due"], "2027-06-01")

    def test_invalid_date_or_kind_changes_nothing(self):
        before = self.raw()
        code, _, err = self.command("todo", "edit", self.todo["id"], "--due", "next week")
        self.assertNotEqual(code, 0)
        add_err = self.command("todo", "add", "x", "--due", "next week")[2]
        self.assertEqual(err.replace("Example item", "x"), add_err)
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit) as raised:
            self.command("todo", "edit", self.todo["id"], "--kind", "bogus")
        self.assertNotEqual(raised.exception.code, 0)
        self.assertEqual(self.raw(), before)

    def test_unknown_id_exits_nonzero_and_changes_nothing(self):
        before = self.raw()
        code, _, err = self.command("todo", "edit", "zzzzzzzz", "--due", "2026-12-11")
        self.assertNotEqual(code, 0)
        self.assertIn("no match", err)
        code, _, _ = self.command("question", "edit", "zzzzzzzz", "--text", "New?")
        self.assertNotEqual(code, 0)
        self.assertEqual(self.raw(), before)

    def test_edit_that_changes_nothing_says_so(self):
        before = self.raw()
        code, out, _ = self.command("todo", "edit", self.todo["id"], "--due", "2026-12-04",
                                    "--text", "Example item")
        self.assertEqual(code, 0)
        self.assertIn("nothing to change", out)
        self.assertEqual(self.raw(), before)
        code, out, _ = self.command("question", "edit", self.question["id"], "--text", "Which form?")
        self.assertEqual(code, 0)
        self.assertIn("nothing to change", out)
        self.assertEqual(self.raw(), before)

    def test_edit_needs_a_field(self):
        before = self.raw()
        self.assertNotEqual(self.command("todo", "edit", self.todo["id"])[0], 0)
        self.assertEqual(self.raw(), before)

    def test_todo_edit_cannot_clear_the_due_date(self):
        before = self.raw()
        self.assertNotEqual(self.command("todo", "edit", self.todo["id"], "--due", "")[0], 0)
        self.assertEqual(self.raw(), before)

    def test_question_edit_keeps_id_and_since(self):
        doc = self.doc()
        doc["questions"][0]["since"] = "2026-11-01T09:00:00-07:00"
        with open(self.target, "w") as fh:
            json.dump(doc, fh)
        stored = self.doc()["questions"][0]
        code, out, _ = self.command("question", "edit", stored["id"], "--text", "New wording?")
        self.assertEqual(code, 0)
        self.assertIn("changed %s" % stored["id"], out)
        self.assertEqual(self.doc()["questions"][0], dict(stored, q="New wording?"))
        self.assertEqual(self.doc()["questions"][0]["since"], "2026-11-01T09:00:00-07:00")


    def store(self, **doc):
        with open(self.target, "w") as fh:
            json.dump(dict({"session": "My Session", "sessionId": "sid-9", "updated": "2026-11-01T09:00:00-07:00"}, **doc), fh)

    def test_an_empty_question_is_refused_when_added_or_reworded(self):
        before = self.raw()
        for text in ("", "   ", "\t \n"):
            with self.subTest(text=text):
                self.assertEqual(self.command("question", "add", text)[0], 2)
                code, _, err = self.command("question", "edit", self.question["id"], "--text", text)
                self.assertEqual(code, 2)
                self.assertIn("must not be empty", err)
        self.assertEqual(self.raw(), before)

    def test_editing_a_stored_undated_todo_needs_a_due_date(self):
        self.store(upcoming=[{"what": "Old undated", "id": "0badf00d", "kind": "milestone"}])
        before = self.raw()
        for field in (("--text", "Renamed"), ("--kind", "meeting"), ("--text", "New", "--snooze", "3d"),
                      ("--kind", "todo", "--unsnooze"), ("--text", "New", "--undone")):
            code, _, err = self.command("todo", "edit", "0badf00d", *field)
            self.assertEqual(code, 2, field)
            self.assertIn("--due", err)
        self.assertEqual(self.raw(), before)
        code, _, err = self.command("todo", "edit", "0badf00d", "--text", "Renamed", "--due", "2026-12-11")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.doc()["upcoming"][0]["due"], "2026-12-11")

    def test_a_pre_1_5_item_with_the_yours_key_can_be_edited_and_loses_it(self):
        self.store(upcoming=[{"what": "Before 1.5", "id": "0badf00d", "due": "2026-12-04", "kind": "todo", "yours": True}])
        code, out, err = self.command("todo", "edit", "0badf00d", "--due", "2026-12-11")
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(self.doc()["upcoming"], [{"what": "Before 1.5", "id": "0badf00d", "due": "2026-12-11",
                                                  "kind": "todo"}])

    def test_a_stored_item_with_no_kind_reads_as_data_reads_it(self):
        self.store(upcoming=[{"what": "No kind", "id": "0badf00d", "due": "2026-12-04"}])
        self.assertEqual(data.upcoming_kind({"what": "No kind"}), "milestone")
        code, out, _ = self.command("todo", "edit", "0badf00d", "--kind", "todo")
        self.assertEqual(code, 0)
        self.assertIn("kind milestone -> todo", out)
        self.assertEqual(self.doc()["upcoming"][0]["kind"], "todo")
        self.store(upcoming=[{"what": "No kind", "id": "0badf00d", "due": "2026-12-04"}])
        before = self.raw()
        code, out, _ = self.command("todo", "edit", "0badf00d", "--kind", "milestone")
        self.assertEqual((code, out), (0, "nothing to change\n"))
        self.assertEqual(self.raw(), before)

    def test_nothing_to_change_touches_no_file_not_even_a_stopped_sessions(self):
        mine, bar, stopped = StatusIntent.rename_onto_stopped_name(self)
        folder = self.paths["status"]
        files = {name: (Path(folder, name).read_bytes(), os.stat(os.path.join(folder, name)).st_mtime_ns)
                 for name in os.listdir(folder)}
        todo = mine["upcoming"][0]
        for argv in (("todo", "edit", todo["id"], "--due", todo["due"]),
                     ("question", "edit", mine["questions"][0]["id"], "--text", mine["questions"][0]["q"])):
            code, out, err = self.command(*argv)
            self.assertEqual((code, out, err), (0, "nothing to change\n", ""), argv)
            self.assertEqual(sorted(os.listdir(folder)), sorted(files), argv)
            self.assertFalse(os.path.exists(os.path.join(folder, prune.PRUNED)), argv)
            for name, (content, mtime) in files.items():
                path = os.path.join(folder, name)
                self.assertEqual((Path(path).read_bytes(), os.stat(path).st_mtime_ns), (content, mtime), (argv, name))
        self.assertEqual(self.doc()["updated"], mine["updated"])


class StatusDocs(unittest.TestCase):
    readme = Path(__file__).resolve().parents[1] / "README.md"

    def test_docs_explain_that_change_cannot_remove_a_due_date(self):
        protection = next(line for line in self.readme.read_text().splitlines()
                          if line.startswith("- Every stored upcoming item is protected"))
        self.assertIn("An open item with a due date must keep a due date, even with `--change`.", protection)

    def test_docs_explain_done_marker_as_explicit_completion(self):
        prose = self.readme.read_text().split("### `fleetwatch write-status` in detail", 1)[1].split("\n## ", 1)[0]
        self.assertTrue(any("`done: true`" in line and "explicit completion" in line and "`--drop`" in line
                            for line in prose.splitlines()))

    def test_docs_explain_explicit_bulk_clear_without_drop(self):
        prose = self.readme.read_text().split("### `fleetwatch status` for single changes", 1)[1]
        prose = prose.split("### `fleetwatch write-status` in detail", 1)[0]
        self.assertTrue(any("`fleetwatch status clear --upcoming`" in line and "without `--drop`" in line
                            for line in prose.splitlines()))

    def test_15_upgrade_documents_refusals_and_recovery(self):
        prose = self.readme.read_text().split("### `fleetwatch status` for single changes", 1)[1]
        prose = prose.split("\n## ", 1)[0]
        self.assertIn("Upgrading to 1.5", prose)
        for snippet in (
            "bad upcoming item 'Rotate the staging key': the yours key was removed in 1.5; every upcoming item "
            "is shown to you. Keep a session's own task in its notes, not in upcoming.",
            "bad upcoming item 'Pick a venue': every to-do needs a due date "
            "(YYYY-MM-DD or an ISO date-time, local if no offset)",
            "`--change ID-OR-TEXT`",
            "`fleetwatch status todo done ID-OR-TEXT`",
            "`fleetwatch --json`",
        ):
            with self.subTest(snippet=snippet):
                self.assertIn(snippet, prose)
        self.assertNotIn("accepted and ignored in 1.4", prose)

    def test_setup_leads_with_status_and_uses_full_writes_for_loops(self):
        instructions = self.readme.read_text().split("```markdown\n   ## fleetwatch: report your status", 1)[1]
        instructions = instructions.split("   ```", 1)[0]
        self.assertIn("fleetwatch status", instructions)
        self.assertLess(instructions.index("fleetwatch status"), instructions.index("fleetwatch write-status"))
        self.assertRegex(" ".join(instructions.split()), r"loop or schedule.*fleetwatch write-status")

    def test_help_and_readme_describe_takeover_and_protected_omission(self):
        notes = self.readme.read_text().split("### `fleetwatch write-status` in detail", 1)[1]
        notes = notes.split("\n## ", 1)[0]
        help_text = write_status.build_parser().format_help()
        for source, text in (("README", notes), ("help", help_text)):
            prose = " ".join(text.replace("`", "").split())
            with self.subTest(source=source):
                self.assertNotIn("Absent fields are not written", prose)
                self.assertIn("A takeover carries the old file forward", prose)
                self.assertIn("A write that omits upcoming is refused while a protected item is stored", prose)
                self.assertIn("live file", prose)
                self.assertIn("--print-path", prose)
                self.assertIn("--revive ID", prose)
