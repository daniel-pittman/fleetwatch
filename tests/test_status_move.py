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
        self.reg("Quiet Session", "sid-quiet", pid=os.getpid() + 1)
        cases = [
            (("todo", "move", "3ab96bfb", "--to", "Nobody Here"), "unknown session"),
            (("todo", "move", "3ab96bfb", "--to", "My Session"), "this session"),
            (("todo", "move", "3ab96bfb", "--to", "sid-me"), "this session"),
            (("todo", "move", "3ab96bfb", "--to", "Quiet Session"), "never reported status"),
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
        real = write_status.write_document
        calls = []

        def flaky(folder, doc):
            calls.append(doc["session"])
            if len(calls) == 2:
                raise OSError("disk went away")
            return real(folder, doc)

        with mock.patch.object(write_status, "write_document", flaky):
            code, _, _ = self.command("todo", "move", "3ab96bfb", "--to", "Billing API")
        self.assertEqual((code, calls), (1, ["Billing API", "My Session"]))
        self.assertIn("3ab96bfb", {x["id"] for x in self.load(self.billing)["upcoming"]})
        self.assertIn("3ab96bfb", {x["id"] for x in self.load(self.mine)["upcoming"]})
        code, out, err = self.command("todo", "move", "3ab96bfb", "--to", "Billing API")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("already on Billing API", out)
        self.assertEqual([x["id"] for x in self.load(self.mine)["upcoming"]], ["9c0d1e2f"])
        self.assertEqual(sum(x["id"] == "3ab96bfb" for x in self.load(self.billing)["upcoming"]), 1)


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
                    {**self.stamp, "sessionId": 3}):
            with self.subTest(bad=bad):
                with self.assertRaises(write_status.StatusError):
                    write_status.validate({"upcoming": [{"what": "x", "due": "2026-12-10", "moved_from": bad}]})
                with self.assertRaises(write_status.StatusError):
                    write_status.validate({"questions": [{"q": "x", "moved_from": bad}]})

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
