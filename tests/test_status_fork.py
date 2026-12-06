"""A fork of the status file's owner takes the file over; anything short of a proven fork is refused."""
import io
import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_v7 import Tree
from fleetwatch import status, write_status

OWNER_PID = os.getpid()    # a live process, so the owner's record counts as live
HOST_PID, FORK_PID, CALLER_PID = 700, 5001, 5002
OLD, NEW = "sid-old", "sid-new"
FORK_ARGS = "/opt/agent/bin/agent --session-id sid-new --fork-session --resume /tmp/projects/x/sid-old.jsonl"


class Table:
    """A stand-in process table: ppids by pid, full arguments by pid, and a readable flag."""

    def __init__(self, parents, args, readable=True):
        self.parents, self.args, self.process_unreadable = parents, args, not readable
        self.unreadable = False

    def get(self, pid, default=None):
        return self.parents.get(pid, default)

    def process_args(self, pid):
        value = self.args.get(pid)
        if value is None:
            self.process_unreadable = True
        return value


class StatusFork(Tree):
    def setUp(self):
        super().setUp()
        self.started = time.time() - 600
        self.target = os.path.join(self.paths["status"], "billing-api.json")
        with open(self.target, "w") as fh:
            json.dump({"session": "Billing API", "sessionId": OLD, "updated": "2026-12-01T10:00:00-07:00",
                       "working_on": "invoices", "questions": [{"q": "Which form?", "id": "aaaa1111"}],
                       "upcoming": [{"what": "send the invoice", "kind": "deadline", "due": "2026-12-20",
                                     "id": "bbbb2222"}]}, fh)
        # the owner's interactive host, and the fork two levels below it
        self.reg("Billing API", OLD, pid=OWNER_PID)
        self.reg("Billing API", NEW, pid=FORK_PID, extra={"startedAt": int(self.started * 1000)})
        self.parents = {CALLER_PID: FORK_PID, FORK_PID: HOST_PID, HOST_PID: OWNER_PID, OWNER_PID: 1}
        self.args = {FORK_PID: FORK_ARGS, HOST_PID: "agent --bg-pty-host /tmp/x.sock", OWNER_PID: "agent --resume sid-old",
                     CALLER_PID: "python -m fleetwatch"}
        self.transcript(OLD, self.started - 30)

    def transcript(self, sid, mtime):
        folder = os.path.join(self.paths["projects"], "-Users-alex-widget")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, sid + ".jsonl")
        with open(path, "w") as fh:
            fh.write("{}\n")
        os.utime(path, (mtime, mtime))

    def table(self, **kw):
        return Table(kw.get("parents", self.parents), kw.get("args", self.args), kw.get("readable", True))

    def status_cmd(self, ppids, *argv):
        out, err = io.StringIO(), io.StringIO()
        code = status.run(list(argv), out, err, paths=self.paths, ppids=ppids, start_pid=CALLER_PID)
        return code, out.getvalue(), err.getvalue()

    def write_cmd(self, ppids, payload, *argv):
        out, err = io.StringIO(), io.StringIO()
        code = write_status.run(list(argv), io.StringIO(json.dumps(payload)), out, err,
                                paths=self.paths, ppids=ppids, start_pid=CALLER_PID)
        return code, out.getvalue(), err.getvalue()

    def doc(self):
        with open(self.target) as fh:
            return json.load(fh)

    def assert_refused(self, code, err):
        self.assertEqual(code, 2, err)
        self.assertIn("belongs to another live session", err)
        self.assertEqual(self.doc()["sessionId"], OLD)

    def test_a_fork_of_the_owner_takes_the_file_over_keeping_every_item(self):
        code, out, err = self.status_cmd(self.table(), "working-on", "invoices, part two")
        self.assertEqual(code, 0, err)
        self.assertIn("took over status file from session %s (this session is its fork)" % OLD, out)
        doc = self.doc()
        self.assertEqual(doc["sessionId"], NEW)
        self.assertEqual(doc["working_on"], "invoices, part two")
        self.assertEqual([q["id"] for q in doc["questions"]], ["aaaa1111"])
        self.assertEqual([u["id"] for u in doc["upcoming"]], ["bbbb2222"])

    def test_show_reads_the_owners_file_for_the_fork(self):
        code, out, err = self.status_cmd(self.table(), "show")
        self.assertEqual(code, 0, err)
        self.assertIn("send the invoice", out)

    def test_write_status_takes_over_the_same_way(self):
        code, out, err = self.write_cmd(self.table(), {"working_on": "next"})
        self.assertEqual(code, 0, err)
        self.assertIn("took over status file from session %s (this session is its fork)" % OLD, out)
        doc = self.doc()
        self.assertEqual((doc["sessionId"], doc["working_on"]), (NEW, "next"))
        self.assertEqual([u["id"] for u in doc["upcoming"]], ["bbbb2222"])
        self.assertEqual([q["id"] for q in doc["questions"]], ["aaaa1111"])

    def test_write_status_refuses_a_non_fork(self):
        args = {**self.args, FORK_PID: "agent --resume sid-new"}
        code, _, err = self.write_cmd(self.table(args=args), {"working_on": "x"})
        self.assert_refused(code, err)

    def test_an_unrelated_live_namesake_is_refused(self):
        parents = {CALLER_PID: FORK_PID, FORK_PID: HOST_PID, HOST_PID: 1}   # the owner is not above it
        code, _, err = self.status_cmd(self.table(parents=parents), "working-on", "x")
        self.assert_refused(code, err)

    def test_a_namesake_that_is_not_a_fork_is_refused(self):
        args = {**self.args, FORK_PID: "agent --session-id sid-new --resume sid-new"}
        code, _, err = self.status_cmd(self.table(args=args), "working-on", "x")
        self.assert_refused(code, err)

    def test_a_child_started_under_the_owner_without_the_fork_flag_is_refused(self):
        args = {**self.args, FORK_PID: "agent -p summarize --session-id sid-new"}
        code, _, err = self.status_cmd(self.table(args=args), "working-on", "x")
        self.assert_refused(code, err)

    def test_the_flag_inside_another_argument_does_not_count(self):
        args = {**self.args, FORK_PID: "agent --append-system-prompt use--fork-session-never"}
        code, _, err = self.status_cmd(self.table(args=args), "working-on", "x")
        self.assert_refused(code, err)

    def test_a_fork_whose_owner_transcript_is_still_growing_is_refused(self):
        self.transcript(OLD, self.started + 120)
        code, _, err = self.status_cmd(self.table(), "working-on", "x")
        self.assert_refused(code, err)

    def test_a_write_within_the_slack_still_counts_as_stopped(self):
        self.transcript(OLD, self.started + 3)
        code, _, err = self.status_cmd(self.table(), "working-on", "x")
        self.assertEqual(code, 0, err)

    def test_no_owner_transcript_is_refused(self):
        os.unlink(os.path.join(self.paths["projects"], "-Users-alex-widget", OLD + ".jsonl"))
        code, _, err = self.status_cmd(self.table(), "working-on", "x")
        self.assert_refused(code, err)

    def test_an_unreadable_process_table_is_refused(self):
        code, _, err = self.status_cmd(self.table(readable=False), "working-on", "x")
        self.assertNotEqual(code, 0)
        self.assertEqual(self.doc()["sessionId"], OLD)

    def test_arguments_missing_for_the_callers_process_are_refused(self):
        args = {k: v for k, v in self.args.items() if k != FORK_PID}
        code, _, err = self.status_cmd(self.table(args=args), "working-on", "x")
        self.assert_refused(code, err)

    def test_a_record_without_a_start_time_is_refused(self):
        self.reg("Billing API", NEW, pid=FORK_PID, extra={"startedAt": None})
        code, _, err = self.status_cmd(self.table(), "working-on", "x")
        self.assert_refused(code, err)

    def test_a_dead_owner_record_never_counts_as_the_live_host(self):
        os.unlink(os.path.join(self.paths["sessions"], "%d.json" % OWNER_PID))
        self.reg("Billing API", OLD, pid=4194999)
        # the owner is gone: the ordinary stopped-session takeover applies, not the fork rule
        code, out, err = self.status_cmd(self.table(), "working-on", "x")
        self.assertEqual(code, 0, err)
        self.assertIn("(no longer running)", out)


if __name__ == "__main__":
    unittest.main()
