"""`fleetwatch status todo|question move` and `pull` hand items between sessions' status files."""
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import standin
from test_v7 import Tree
from fleetwatch import data, status, write_status

NOW = "2026-12-05T09:00:00-07:00"
DEAD_PID = 2 ** 22 + 12345


class StatusMove(Tree):
    def setUp(self):
        super().setUp()
        self.reg("My Session", "sid-me", pid=300)
        self.ppids = {500: 400, 400: 300, 300: 1}
        self.folder = self.paths["status"]
        self.mine = os.path.join(self.folder, "my-session.json")
        self.billing = os.path.join(self.folder, "billing-api.json")

    def command(self, *argv, as_session=None):
        out, err = io.StringIO(), io.StringIO()
        ppids = self.ppids if as_session is None else as_session
        code = status.run(list(argv), out, err, paths=self.paths, ppids=ppids, start_pid=500)
        return code, out.getvalue(), err.getvalue()

    def load(self, path):
        with open(path) as fh:
            return json.load(fh)

    def full_write(self, payload, pid):
        out, err = io.StringIO(), io.StringIO()
        code = write_status.run([], io.StringIO(json.dumps(payload)), out, err, paths=self.paths,
                                ppids={500: pid}, start_pid=500)
        return code, err.getvalue()

    def put(self, path, session, sid, **fields):
        doc = {"session": session, "sessionId": sid, "updated": "2026-12-01T08:00:00-07:00", **fields}
        Path(path).write_text(json.dumps(doc))

    def billing_session(self, live=True):
        self.reg("Billing API", "sid-bill", pid=os.getpid() if live else DEAD_PID)

    def seed(self, with_billing_file=True):
        self.put(self.mine, "My Session", "sid-me",
                 upcoming=[{"what": "print the bracket and test the fit", "due": "2026-12-10", "kind": "meeting",
                            "id": "3ab96bfb"},
                           {"what": "send the signed form", "due": "2026-12-12", "kind": "deadline", "id": "9c0d1e2f"}],
                 questions=[{"q": "Which form, A or B?", "since": "2026-12-02T10:00:00-07:00", "id": "aa11bb22"},
                            {"q": "Who approves refunds?", "id": "cc33dd44"}],
                 working_on="packing")
        if with_billing_file:
            self.put(self.billing, "Billing API", "sid-bill", working_on="invoices",
                     upcoming=[{"what": "rotate the key", "due": "2026-12-20", "kind": "todo", "id": "0a0b0c0d"}])


class MoveTests(StatusMove):
    def test_move_blocks_the_holders_snapshot_and_allows_the_receivers_live_file(self):
        self.billing_session()
        todo = {"id": "3ab96bfb", "what": "Print the bracket", "due": "2026-12-20", "kind": "todo"}
        self.put(self.mine, "My Session", "sid-me", upcoming=[todo])
        self.put(self.billing, "Billing API", "sid-bill", upcoming=[todo])
        self.assertEqual(self.command("todo", "done", todo["id"], as_session={500: os.getpid()})[0], 0)
        self.assertEqual(self.command("todo", "move", todo["id"], "--to", "Billing API")[0], 0)
        with self.subTest(side="holder"):
            code, err = self.full_write({"upcoming": [todo]}, 300)
            self.assertEqual(code, 2, err)
            self.assertIn("--revive 3ab96bfb", err)
        with self.subTest(side="receiver"):
            code, err = self.full_write(self.load(self.billing), os.getpid())
            self.assertEqual(code, 0, err)
            self.assertEqual(self.load(self.billing)["cleared"], [])

    def test_pull_records_the_removal_and_revives_the_arriving_id(self):
        self.billing_session(live=False)
        question = {"id": "aa11bb22", "q": "Which form?"}
        self.put(self.mine, "My Session", "sid-me", questions=[question])
        self.assertEqual(self.command("question", "answer", question["id"])[0], 0)
        self.put(self.billing, "Billing API", "sid-bill", questions=[question])
        self.assertEqual(self.command("question", "pull", question["id"], "--from", "Billing API")[0], 0)
        with self.subTest(side="holder"):
            code, err = self.full_write({"questions": [question["q"]]}, DEAD_PID)
            self.assertEqual(code, 2, err)
            self.assertIn("--revive aa11bb22", err)
        with self.subTest(side="receiver"):
            code, err = self.full_write(self.load(self.mine), 300)
            self.assertEqual(code, 0, err)
            self.assertEqual(self.load(self.mine)["cleared"], [])

    def test_move_todo_keeps_every_field_and_stamps_moved_from(self):
        self.billing_session()
        self.seed()
        code, out, err = self.command("todo", "move", "3ab96bfb", "--to", "Billing API")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, "moved todo 3ab96bfb to Billing API: print the bracket and test the fit\n")
        item = next(x for x in self.load(self.billing)["upcoming"] if x["id"] == "3ab96bfb")
        stamp = item.pop("moved_from")
        self.assertEqual(item, {"what": "print the bracket and test the fit", "due": "2026-12-10",
                                "kind": "meeting", "id": "3ab96bfb"})
        self.assertEqual((stamp["session"], stamp["sessionId"]), ("My Session", "sid-me"))
        self.assertTrue(data.to_epoch(stamp["at"]))
        self.assertEqual([x["id"] for x in self.load(self.mine)["upcoming"]], ["9c0d1e2f"])
        self.assertEqual(self.load(self.billing)["working_on"], "invoices")
        self.assertEqual(len(self.load(self.billing)["upcoming"]), 2)

    def test_move_question_keeps_id_and_since(self):
        self.billing_session()
        self.seed()
        code, out, _ = self.command("question", "move", "aa11", "--to", "sid-bill")
        self.assertEqual(code, 0)
        self.assertEqual(out, "moved question aa11bb22 to Billing API: Which form, A or B?\n")
        moved = self.load(self.billing)["questions"][0]
        self.assertEqual((moved["id"], moved["q"], moved["since"]), ("aa11bb22", "Which form, A or B?",
                                                                     "2026-12-02T10:00:00-07:00"))
        self.assertEqual(moved["moved_from"]["sessionId"], "sid-me")
        self.assertEqual([x["id"] for x in self.load(self.mine)["questions"]], ["cc33dd44"])

    def test_all_moves_every_item_one_line_each(self):
        self.billing_session()
        self.seed()
        code, out, _ = self.command("todo", "move", "--all", "--to", "Billing API")
        self.assertEqual(code, 0)
        self.assertEqual(len(out.splitlines()), 2)
        self.assertEqual(self.load(self.mine)["upcoming"], [])
        self.assertEqual({x["id"] for x in self.load(self.billing)["upcoming"]}, {"3ab96bfb", "9c0d1e2f", "0a0b0c0d"})
        self.assertEqual(len(self.load(self.mine)["questions"]), 2)

    def test_match_by_text(self):
        self.billing_session()
        self.seed()
        self.assertEqual(self.command("todo", "move", "signed form", "--to", "billing api")[0], 0)
        self.assertEqual([x["id"] for x in self.load(self.mine)["upcoming"]], ["3ab96bfb"])

    def test_second_move_overwrites_the_stamp_with_the_newest_holder(self):
        self.billing_session()
        self.seed()
        self.command("todo", "move", "3ab96bfb", "--to", "Billing API")
        billing_ppids = {500: 800, 800: 1}
        self.reg("Billing API", "sid-bill", pid=800)
        code, out, err = self.command("todo", "move", "3ab96bfb", "--to", "My Session", as_session=billing_ppids)
        self.assertEqual((code, err), (0, ""))
        item = next(x for x in self.load(self.mine)["upcoming"] if x["id"] == "3ab96bfb")
        self.assertEqual((item["moved_from"]["session"], item["moved_from"]["sessionId"]), ("Billing API", "sid-bill"))

    def test_refusals_exit_2(self):
        self.billing_session()
        self.seed()
        self.reg("Gone Session", "sid-gone", pid=DEAD_PID)
        cases = [
            (("todo", "move", "3ab96bfb", "--to", "Nobody Here"), "unknown session"),
            (("todo", "move", "3ab96bfb", "--to", "My Session"), "this session"),
            (("todo", "move", "3ab96bfb", "--to", "sid-me"), "this session"),
            (("todo", "pull", "--all", "--from", "Gone Session"), "never reported status"),
            (("todo", "move", "no such thing", "--to", "Billing API"), "no match"),
            (("todo", "move", "--to", "Billing API"), "give an item"),
            (("todo", "move", "3ab96bfb", "--all", "--to", "Billing API"), "give an item"),
            (("question", "move", "zz", "--to", "Billing API"), "no match"),
        ]
        for argv, text in cases:
            with self.subTest(argv=argv):
                before = (self.load(self.mine), self.load(self.billing))
                code, out, err = self.command(*argv)
                self.assertEqual((code, out), (2, ""))
                self.assertIn(text, err)
                self.assertEqual((self.load(self.mine), self.load(self.billing)), before)

    def test_ambiguous_match_is_refused(self):
        self.billing_session()
        self.seed()
        code, _, err = self.command("todo", "move", "s", "--to", "Billing API")
        self.assertEqual(code, 2)
        self.assertIn("ambiguous", err)

    def test_id_conflict_shows_both_texts_and_moves_nothing(self):
        self.billing_session()
        self.seed()
        self.put(self.billing, "Billing API", "sid-bill",
                 upcoming=[{"what": "a different thing", "due": "2026-12-20", "kind": "todo", "id": "3ab96bfb"}])
        before = self.load(self.mine)
        code, out, err = self.command("todo", "move", "--all", "--to", "Billing API")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("a different thing", err)
        self.assertIn("print the bracket and test the fit", err)
        self.assertEqual(self.load(self.mine), before)

    def test_crash_between_the_writes_leaves_a_duplicate_and_a_rerun_completes(self):
        self.billing_session()
        self.seed()
        real_at = write_status.write_document_at
        calls = []

        def receiver(path, doc, sid):
            calls.append(doc["session"])
            return real_at(path, doc, sid)

        def flaky(folder, doc):
            calls.append(doc["session"])
            raise OSError("disk went away")

        with mock.patch.object(write_status, "write_document_at", receiver), \
                mock.patch.object(write_status, "write_document", flaky):
            code, _, _ = self.command("todo", "move", "3ab96bfb", "--to", "Billing API")
        self.assertEqual((code, calls), (1, ["Billing API", "My Session"]))
        self.assertIn("3ab96bfb", {x["id"] for x in self.load(self.billing)["upcoming"]})
        self.assertIn("3ab96bfb", {x["id"] for x in self.load(self.mine)["upcoming"]})
        code, out, err = self.command("todo", "move", "3ab96bfb", "--to", "Billing API")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("already on Billing API", out)
        self.assertEqual([x["id"] for x in self.load(self.mine)["upcoming"]], ["9c0d1e2f"])
        self.assertEqual(sum(x["id"] == "3ab96bfb" for x in self.load(self.billing)["upcoming"]), 1)


    def test_same_id_and_content_without_provenance_is_refused(self):
        # B3: identical legacy questions get the same content-derived id in both files; the
        # receiver's copy was never moved from the holder, so removing the holder's would lose it.
        self.billing_session()
        self.put(self.mine, "My Session", "sid-me", questions=["Ship it?"])
        self.put(self.billing, "Billing API", "sid-bill", questions=["Ship it?"])
        before = (self.load(self.mine), self.load(self.billing))
        code, out, err = self.command("question", "move", "Ship it", "--to", "Billing API")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("was not moved from My Session", err)
        self.assertEqual((self.load(self.mine), self.load(self.billing)), before)

    def test_move_to_a_session_with_a_record_but_no_status_file_creates_it(self):
        # B5: the receiver has never reported status; its document is made from its record.
        self.reg("Quiet Session", "sid-quiet", pid=os.getpid())
        self.seed()
        code, out, err = self.command("todo", "move", "3ab96bfb", "--to", "Quiet Session")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, "moved todo 3ab96bfb to Quiet Session: print the bracket and test the fit\n")
        quiet = self.load(os.path.join(self.folder, "quiet-session.json"))
        self.assertEqual((quiet["session"], quiet["sessionId"]), ("Quiet Session", "sid-quiet"))
        self.assertEqual([x["id"] for x in quiet["upcoming"]], ["3ab96bfb"])
        self.assertEqual([x["id"] for x in self.load(self.mine)["upcoming"]], ["9c0d1e2f"])

    def test_creating_a_receiver_file_never_replaces_another_sessions_file(self):
        self.reg("Quiet Session", "sid-quiet", pid=os.getpid())
        self.seed()
        squatter = os.path.join(self.folder, "quiet-session.json")
        self.put(squatter, "Someone Else", "sid-else", working_on="theirs")
        before = (self.load(self.mine), self.load(squatter))
        code, out, err = self.command("todo", "move", "3ab96bfb", "--to", "sid-quiet")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("already exists", err)
        self.assertEqual((self.load(self.mine), self.load(squatter)), before)

    def test_a_status_file_without_a_session_name_is_refused(self):
        # B1: an empty name would pick the path session.json, which may be another session's.
        self.reg("Blank Session", "sid-blank", pid=os.getpid())
        self.seed(with_billing_file=False)
        blank = os.path.join(self.folder, "blank.json")
        self.put(blank, "", "sid-blank")
        before = (self.load(self.mine), self.load(blank))
        code, out, err = self.command("todo", "move", "3ab96bfb", "--to", "sid-blank")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("no session name", err)
        self.assertEqual((self.load(self.mine), self.load(blank)), before)
        self.assertFalse(os.path.exists(os.path.join(self.folder, "session.json")))

    def test_a_name_shared_with_a_stopped_session_resolves_to_the_running_one(self):
        # B4: liveness by session ID; the stopped namesake does not borrow the running one's pid.
        self.billing_session(live=True)
        self.reg("Billing API", "sid-bill-old", pid=DEAD_PID)
        self.seed()
        self.put(os.path.join(self.folder, "billing-api-old.json"), "Billing API", "sid-bill-old")
        code, out, err = self.command("todo", "move", "3ab96bfb", "--to", "Billing API")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("3ab96bfb", {x["id"] for x in self.load(self.billing)["upcoming"]})


class PullTests(StatusMove):
    def test_pull_from_a_stopped_holder(self):
        self.billing_session(live=False)
        self.seed()
        code, out, err = self.command("todo", "pull", "0a0b", "--from", "Billing API")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, "pulled todo 0a0b0c0d from Billing API: rotate the key\n")
        item = next(x for x in self.load(self.mine)["upcoming"] if x["id"] == "0a0b0c0d")
        self.assertEqual((item["moved_from"]["session"], item["moved_from"]["sessionId"]), ("Billing API", "sid-bill"))
        self.assertEqual(self.load(self.billing)["upcoming"], [])
        self.assertEqual(self.load(self.billing)["working_on"], "invoices")

    def test_pull_all_questions(self):
        self.billing_session(live=False)
        self.seed()
        self.put(self.billing, "Billing API", "sid-bill",
                 questions=[{"q": "Ship it?", "id": "11112222"}, {"q": "Which region?", "id": "33334444"}])
        code, out, _ = self.command("question", "pull", "--all", "--from", "sid-bill")
        self.assertEqual((code, len(out.splitlines())), (0, 2))
        self.assertEqual(len(self.load(self.mine)["questions"]), 4)
        self.assertEqual(self.load(self.billing)["questions"], [])

    def test_pull_from_a_stopped_session_with_a_live_namesake(self):
        # B1 and B4: two files carry the name Billing API. The stopped one is pulled by its ID; the
        # running one's file at billing-api.json must come through untouched.
        self.billing_session(live=True)
        self.reg("Billing API", "sid-bill-old", pid=DEAD_PID)
        self.seed()
        old = os.path.join(self.folder, "billing-api-old.json")
        self.put(old, "Billing API", "sid-bill-old", working_on="old work",
                 upcoming=[{"what": "close the ledger", "due": "2026-12-18", "kind": "todo", "id": "5e5e5e5e"}])
        live_before = Path(self.billing).read_bytes()
        code, out, err = self.command("todo", "pull", "--all", "--from", "sid-bill-old")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, "pulled todo 5e5e5e5e from Billing API: close the ledger\n")
        self.assertEqual(Path(self.billing).read_bytes(), live_before)
        self.assertEqual((self.load(old)["sessionId"], self.load(old)["upcoming"]), ("sid-bill-old", []))
        self.assertIn("5e5e5e5e", {x["id"] for x in self.load(self.mine)["upcoming"]})

    def test_board_write_refuses_an_older_copy(self):
        self.seed()
        doc = self.load(self.billing)
        newer = Path(self.billing).with_name("renamed.json")
        newer.write_text(json.dumps(dict(doc, session="Renamed", updated="2099-01-01T01:00:00Z")))
        before = newer.read_bytes()
        with self.assertRaises(write_status.StatusError):
            write_status.write_document_at(self.billing, doc, "sid-bill")
        self.assertEqual(newer.read_bytes(), before)

    def test_write_document_at_refuses_a_file_of_another_session(self):
        self.seed()
        doc = dict(self.load(self.billing), working_on="replaced")
        before = Path(self.billing).read_bytes()
        with self.assertRaises(write_status.StatusError):
            write_status.write_document_at(self.billing, dict(doc, sessionId="sid-other"), "sid-other")
        with self.assertRaises(write_status.StatusError):
            write_status.write_document_at(self.billing, doc, None)
        with self.assertRaises(write_status.StatusError):
            write_status.write_document_at(self.billing, dict(doc, session="  "), "sid-bill")
        self.assertEqual(Path(self.billing).read_bytes(), before)
        write_status.write_document_at(self.billing, doc, "sid-bill")
        self.assertEqual(self.load(self.billing)["working_on"], "replaced")

    def test_pull_from_a_live_holder_is_refused(self):
        self.billing_session(live=True)
        self.seed()
        before = self.load(self.billing)
        code, out, err = self.command("todo", "pull", "0a0b", "--from", "Billing API")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("still running", err)
        self.assertIn("ask that session to move it", err)
        self.assertEqual(self.load(self.billing), before)


class SchemaTests(StatusMove):
    stamp = {"session": "My Session", "sessionId": "sid-me", "at": NOW}

    def test_moved_from_survives_validate(self):
        payload = {"upcoming": [{"what": "x", "due": "2026-12-10", "id": "3ab96bfb", "moved_from": self.stamp}],
                   "questions": [{"q": "y?", "id": "aa11bb22", "moved_from": self.stamp}]}
        cleaned = write_status.validate(payload)
        self.assertEqual(cleaned["upcoming"][0]["moved_from"], self.stamp)
        self.assertEqual(cleaned["questions"][0]["moved_from"], self.stamp)

    def test_malformed_moved_from_is_refused(self):
        for bad in ("me", {"session": "a"}, {**self.stamp, "extra": "x"}, {**self.stamp, "at": "later"},
                    {**self.stamp, "sessionId": 3}, {**self.stamp, "session": "   "},
                    {**self.stamp, "sessionId": "\x1b\x07"}, {**self.stamp, "sessionId": " \t "}):
            with self.subTest(bad=bad):
                with self.assertRaises(write_status.StatusError):
                    write_status.validate({"upcoming": [{"what": "x", "due": "2026-12-10", "moved_from": bad}]})
                with self.assertRaises(write_status.StatusError):
                    write_status.validate({"questions": [{"q": "x", "moved_from": bad}]})

    def test_moved_from_session_id_is_cleaned_like_the_name(self):
        cleaned = write_status.validate({"questions": [
            {"q": "y?", "moved_from": {**self.stamp, "sessionId": "sid\x1b[31m-me\x07"}}]})
        self.assertEqual(cleaned["questions"][0]["moved_from"]["sessionId"], "sid[31m-me")

    def billing_write(self, payload, *flags):
        self.reg("Billing API", "sid-bill", pid=800)
        out, err = io.StringIO(), io.StringIO()
        code = write_status.run(list(flags), io.StringIO(json.dumps(payload)), out, err,
                                paths=self.paths, ppids={600: 700, 700: 800, 800: 1}, start_pid=600)
        return code, err.getvalue()

    def test_a_moved_question_survives_a_full_write_that_omits_it(self):
        # B2: a looping receiver writes its whole status every firing.
        self.billing_session()
        self.seed()
        self.put(self.billing, "Billing API", "sid-bill", questions=[{"q": "Own question?", "id": "77778888"}])
        self.command("question", "move", "aa11bb22", "--to", "Billing API")
        stored = self.load(self.billing)
        code, err = self.billing_write({"working_on": "invoices", "questions": []})
        self.assertEqual(code, 2)
        self.assertIn("refusing to drop protected item 'Which form, A or B?'", err)
        self.assertIn("--drop 'aa11bb22'", err)
        self.assertEqual(self.load(self.billing), stored)
        code, err = self.billing_write({"working_on": "invoices"})
        self.assertEqual(code, 2)
        self.assertIn("refusing to drop protected item", err)
        code, err = self.billing_write({"working_on": "invoices", "questions": ["Which form, A or B?"]})
        self.assertEqual(code, 0, err)
        self.assertEqual([x["id"] for x in self.load(self.billing)["questions"]], ["aa11bb22"])
        self.assertEqual(self.load(self.billing)["questions"][0]["moved_from"]["sessionId"], "sid-me")
        code, err = self.billing_write({"working_on": "invoices", "questions": []}, "--drop", "aa11bb22")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.load(self.billing)["questions"], [])

    def test_a_moved_question_is_answered_with_status_question_answer(self):
        self.billing_session()
        self.seed()
        self.command("question", "move", "aa11bb22", "--to", "Billing API")
        self.reg("Billing API", "sid-bill", pid=800)
        code, out, err = self.command("question", "answer", "aa11bb22", as_session={500: 800, 800: 1})
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.load(self.billing)["questions"], [])

    def test_own_questions_stay_unprotected(self):
        self.billing_session()
        self.seed()
        self.put(self.billing, "Billing API", "sid-bill", questions=[{"q": "Own question?", "id": "77778888"}])
        code, err = self.billing_write({"working_on": "invoices", "questions": []})
        self.assertEqual(code, 0, err)
        self.assertEqual(self.load(self.billing)["questions"], [])

    def test_a_full_write_round_trips_a_moved_item(self):
        self.billing_session()
        self.seed()
        self.command("todo", "move", "3ab96bfb", "--to", "Billing API")
        billing_ppids = {600: 700, 700: 800, 800: 1}
        self.reg("Billing API", "sid-bill", pid=800)
        stored = self.load(self.billing)
        out, err = io.StringIO(), io.StringIO()
        code = write_status.run([], io.StringIO(json.dumps({"upcoming": stored["upcoming"]})), out, err,
                                paths=self.paths, ppids=billing_ppids, start_pid=600)
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("moved_from", {k for x in self.load(self.billing)["upcoming"] for k in x})

    def test_the_board_reads_a_moved_item_and_question(self):
        self.billing_session()
        self.seed()
        self.command("todo", "move", "--all", "--to", "Billing API")
        self.command("question", "move", "--all", "--to", "Billing API")
        sections, _, warnings = standin.collect_view(self.paths)
        self.assertEqual([w for w in warnings if "malformed" in w], [])
        rows = {r["name"]: r for key in sections for r in sections[key]}
        self.assertIn("Billing API", rows)
        items = data.session_upcoming(self.load(self.billing), "Billing API", [])
        self.assertEqual({i["what"] for i in items}, {"print the bracket and test the fit", "send the signed form",
                                                      "rotate the key"})
        self.assertEqual(len(data.questions_of(self.load(self.billing)["questions"])), 2)


if __name__ == "__main__":
    unittest.main()


class LabelAndCarry(StatusMove):
    def test_a_status_file_with_an_empty_session_still_gets_a_label(self):
        self.seed(with_billing_file=False)
        blank = os.path.join(self.folder, "blank.json")
        self.put(blank, "", "sid-blank")
        code, out, err = self.command("todo", "move", "3ab96bfb", "--to", "sid-blank")
        self.assertEqual(code, 2)
        self.assertIn("no session name", err)
        self.assertIn("(unnamed session)'s status file has no session name", err)

    def test_carry_ids_restores_a_dropped_moved_from_on_a_todo(self):
        stamp = {"session": "Billing API", "sessionId": "sid-bill", "at": NOW}
        old = {"upcoming": [{"what": "rotate the key", "due": "2026-12-20", "id": "0a0b0c0d", "moved_from": stamp}]}
        doc = {"upcoming": [{"what": "rotate the key", "due": "2026-12-20"}], "questions": []}
        write_status.carry_ids(old, doc)
        self.assertEqual(doc["upcoming"][0]["id"], "0a0b0c0d")
        self.assertEqual(doc["upcoming"][0]["moved_from"], stamp)


class CarryAfterMove(unittest.TestCase):
    """A rename onto a stopped holder's name must not drop an item the holder moved to this session."""

    STAMP = "2026-12-12T09:00:00+00:00"

    def test_carry_keeps_an_item_the_stopped_holder_moved_here(self):
        item = {"what": "Print the bracket", "kind": "todo", "due": "2026-12-20", "id": "e6ea6371"}
        holder = {"upcoming": [], "cleared": [{"id": "e6ea6371", "content_id": write_status.content_id("upcoming", item),
                                                "kind": "todo", "at": self.STAMP, "by": "todo move"}]}
        receiver = {"upcoming": [dict(item)]}
        write_status.carry(holder, receiver, stamp=self.STAMP)
        self.assertEqual([x["id"] for x in receiver["upcoming"]], ["e6ea6371"])
        self.assertNotIn("e6ea6371", [x.get("id") for x in receiver.get("cleared", [])])

    def test_content_id_ignores_since(self):
        with_since = {"q": "Approve the estimate?", "id": "aaaa1111", "since": "2026-12-01T09:00:00+00:00"}
        self.assertEqual(write_status.content_id("questions", with_since),
                         write_status.content_id("questions", "Approve the estimate?"))
