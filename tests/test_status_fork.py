"""A fork of the status file's owner takes the file over; anything short of a proven fork is refused."""
import io
import json
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_v7 import Tree
from fleetwatch import status, watches, write_status

OWNER_PID = os.getpid()    # a live process, so the owner's record counts as live
HOST_PID, FORK_PID, CALLER_PID = 700, 5001, 5002
OLD, NEW = "sid-old", "sid-new"
FORK_ARGS = "/opt/agent/bin/agent --session-id sid-new --fork-session --resume /tmp/projects/x/sid-old.jsonl"


def continued(new, old=OLD):
    """A continued-in entry in the shape the agent host writes it."""
    return {"type": "continued-in", "timestamp": "2026-12-01T17:00:00.000Z", "sessionId": old,
            "continuedInSessionId": new}


def entry(kind, n=0):
    return {"type": kind, "operation": "enqueue", "timestamp": "2026-12-01T17:00:%02d.000Z" % n,
            "sessionId": OLD, "content": "x" * 40}


class NoGitHub:
    """A stand-in gh that finds nothing: the run's lookups return empty lists."""

    def __getattr__(self, name):
        return lambda *a, **kw: []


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
        self.transcript(OLD, [continued(NEW)])

    def transcript(self, sid, lines, before=b"", after=()):
        """The owner's transcript: `before` (raw bytes), then `lines`, then `after`, one JSON entry
        or raw string per line. Its mtime is now, after the fork started, as on a real host."""
        folder = os.path.join(self.paths["projects"], "-Users-alex-widget")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, sid + ".jsonl")
        with open(path, "wb") as fh:
            fh.write(before)
            for line in list(lines) + list(after):
                fh.write((line if isinstance(line, str) else json.dumps(line)).encode() + b"\n")
        return path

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

    def test_fork_takeover_keeps_board_hold_fields(self):
        doc = self.doc()
        doc["upcoming"][0]["snoozed_until"] = "2099-01-01"
        with open(self.target, "w") as fh:
            json.dump(doc, fh)
        code, _, err = self.write_cmd(self.table(), {"working_on": "next"})
        self.assertEqual(code, 0, err)
        self.assertEqual(self.doc()["upcoming"][0]["snoozed_until"], "2099-01-01")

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

    def test_a_dead_owner_record_never_counts_as_the_live_host(self):
        os.unlink(os.path.join(self.paths["sessions"], "%d.json" % OWNER_PID))
        self.reg("Billing API", OLD, pid=4194999)
        # the owner is gone: the ordinary stopped-session takeover applies, not the fork rule
        code, out, err = self.status_cmd(self.table(), "working-on", "x")
        self.assertEqual(code, 0, err)
        self.assertIn("(no longer running)", out)


    # -- the continued-in proof

    def test_the_owner_writing_after_the_fork_started_still_proves_the_fork(self):
        # the real case: the owner's host appends entries after continued-in, deep into a big file
        self.transcript(OLD, [continued(NEW)], before=b'{"type":"user"}\n' * 150000,
                        after=[entry("queue-operation", n) for n in range(5)])
        code, out, err = self.status_cmd(self.table(), "working-on", "x")
        self.assertEqual(code, 0, err)
        self.assertIn("(this session is its fork)", out)
        self.assertEqual(self.doc()["sessionId"], NEW)

    def test_continued_in_naming_another_session_is_refused(self):
        self.transcript(OLD, [continued("sid-other")], after=[entry("queue-operation")])
        code, _, err = self.status_cmd(self.table(), "working-on", "x")
        self.assert_refused(code, err)

    def test_continued_in_for_another_owner_is_refused(self):
        self.transcript(OLD, [continued(NEW, old="sid-elsewhere")])
        code, _, err = self.status_cmd(self.table(), "working-on", "x")
        self.assert_refused(code, err)

    def test_only_the_newest_continued_in_counts(self):
        self.transcript(OLD, [continued(NEW), entry("user"), continued("sid-later")])
        code, _, err = self.status_cmd(self.table(), "working-on", "x")
        self.assert_refused(code, err)

    def test_no_continued_in_is_refused(self):
        self.transcript(OLD, [entry("user", n) for n in range(3)])
        code, _, err = self.status_cmd(self.table(), "working-on", "x")
        self.assert_refused(code, err)

    def test_a_malformed_continued_in_line_is_refused(self):
        line = json.dumps(continued(NEW))[:-10]
        self.transcript(OLD, [line], after=[entry("queue-operation")])
        code, _, err = self.status_cmd(self.table(), "working-on", "x")
        self.assert_refused(code, err)

    def test_the_session_id_as_text_elsewhere_is_not_an_entry(self):
        # a message quoting the entry is JSON of another type: it never counts as the proof
        self.transcript(OLD, [{"type": "user", "message": json.dumps(continued(NEW))}])
        code, _, err = self.status_cmd(self.table(), "working-on", "x")
        self.assert_refused(code, err)

    def test_continued_in_beyond_the_tail_window_is_refused(self):
        # the boundary: only the last FORK_TAIL_BYTES are read, so an entry further back is not seen
        size = len(json.dumps(entry("queue-operation"))) + 1
        filler = [entry("queue-operation", n % 60) for n in range(write_status.FORK_TAIL_BYTES // size + 10)]
        self.transcript(OLD, [continued(NEW)], after=filler)
        path = os.path.join(self.paths["projects"], "-Users-alex-widget", OLD + ".jsonl")
        with open(path, "rb") as fh:
            body = fh.read()
        self.assertGreater(len(body) - body.index(b"continued-in"), write_status.FORK_TAIL_BYTES)
        code, _, err = self.status_cmd(self.table(), "working-on", "x")
        self.assert_refused(code, err)

    def test_continued_in_just_inside_the_tail_window_counts(self):
        size = len(json.dumps(entry("queue-operation"))) + 1
        filler = [entry("queue-operation", n % 60) for n in range((write_status.FORK_TAIL_BYTES - 4096) // size)]
        self.transcript(OLD, [continued(NEW)], before=b'{"type":"user"}\n' * 100000, after=filler)
        code, _, err = self.status_cmd(self.table(), "working-on", "x")
        self.assertEqual(code, 0, err)

    def test_a_child_with_the_flag_that_is_not_the_named_fork_is_refused(self):
        # a fork of another conversation, started under the live owner and given its name
        other, other_pid = "sid-other", 5003
        self.reg("Billing API", other, pid=other_pid)
        parents = {**self.parents, CALLER_PID: other_pid, other_pid: HOST_PID}
        args = {**self.args, other_pid: "agent --session-id sid-other --fork-session --resume sid-unrelated"}
        code, _, err = self.status_cmd(self.table(parents=parents, args=args), "working-on", "x")
        self.assert_refused(code, err)

    def test_a_fifo_at_the_transcript_name_is_refused_without_blocking(self):
        path = os.path.join(self.paths["projects"], "-Users-alex-widget", OLD + ".jsonl")
        os.unlink(path)
        os.mkfifo(path)
        code, _, err = self.status_cmd(self.table(), "working-on", "x")
        self.assert_refused(code, err)

    # -- messages on the fork paths

    def own_file(self):
        with open(os.path.join(self.paths["status"], "scratch.json"), "w") as fh:
            json.dump({"session": "scratch", "sessionId": NEW, "updated": "2026-12-01T11:00:00-07:00",
                       "working_on": "mine"}, fh)

    def test_a_fork_with_its_own_file_moves_the_live_owners_file_aside_as_its_fork(self):
        self.own_file()
        code, out, err = self.status_cmd(self.table(), "working-on", "x")
        self.assertEqual(code, 0, err)
        self.assertIn("moved session %s's status file aside to " % OLD, out)
        self.assertIn("(this session is its fork)", out)
        self.assertNotIn("stopped", out)
        self.assertEqual(self.doc()["sessionId"], NEW)
        self.assertEqual([u["id"] for u in self.doc()["upcoming"]], ["bbbb2222"])

    def test_write_status_says_the_same_for_a_fork_with_its_own_file(self):
        self.own_file()
        code, out, err = self.write_cmd(self.table(), {"working_on": "x"})
        self.assertEqual(code, 0, err)
        self.assertIn("(this session is its fork)", out)
        self.assertNotIn("stopped", out)

    def test_moved_aside_file_carries_board_hold_fields(self):
        doc = self.doc()
        doc["upcoming"][0]["done_at"] = "2026-12-07T10:00:00-07:00"
        with open(self.target, "w") as fh:
            json.dump(doc, fh)
        self.own_file()
        code, _, err = self.write_cmd(self.table(), {"working_on": "next"})
        self.assertEqual(code, 0, err)
        self.assertEqual(self.doc()["upcoming"][0]["done_at"], "2026-12-07T10:00:00-07:00")

    def test_a_stopped_owner_is_still_called_stopped_on_the_aside_path(self):
        self.own_file()
        os.unlink(os.path.join(self.paths["sessions"], "%d.json" % OWNER_PID))
        code, out, err = self.status_cmd(self.table(), "working-on", "x")
        self.assertEqual(code, 0, err)
        self.assertIn("moved the stopped session %s's status file aside" % OLD, out)
        self.assertNotIn("its fork", out)

    def test_a_handover_that_takes_the_file_over_says_so(self):
        with open(os.path.join(self.paths["status"], "docs-site.json"), "w") as fh:
            json.dump({"session": "Docs Site", "sessionId": "sid-docs", "updated": "2026-12-01T10:00:00-07:00",
                       "upcoming": [{"what": "review", "kind": "task", "id": "cccc3333"}]}, fh)
        self.reg("Docs Site", "sid-docs", pid=4194990)
        with open(os.path.join(self.paths["sessions"], "%d.json" % FORK_PID)) as fh:
            rec = json.load(fh)
        counts, lines = status.transfer_items(self.paths, "Billing API", False, NEW, "Docs Site", "pull",
                                              caller=write_status.Caller(rec, self.table(), self.paths["projects"]))
        self.assertEqual(counts["todo"], 1)
        self.assertIn("took over status file from session %s (this session is its fork)" % OLD, lines)

    # -- watch state follows the file

    def watch_state(self, sid, **extra):
        doc = {"version": 1, "sessionId": sid, "session": "Billing API", "owner_state": "stopped",
               "checked": "2026-12-01T10:00:00+00:00",
               "watches": {"external_activity:example-org/widget": {
                   "kind": "external_activity", "repo": "example-org/widget", "last_checked": None,
                   "error": None, "available": True, "seen": ["k1"],
                   "flags": [{"key": "k1", "ref": 7, "what": "comment"}]}}}
        doc.update(extra)
        watches.save_state(doc)

    def state(self, sid):
        path = watches.state_path(sid)
        if not os.path.exists(path):
            return None
        with open(path) as fh:
            return json.load(fh)

    def test_the_state_dir_is_the_temp_one(self):
        self.assertTrue(watches.state_dir().startswith(self.tmp.name))

    def test_a_fork_takeover_moves_the_watch_state(self):
        self.watch_state(OLD)
        code, _, err = self.status_cmd(self.table(), "working-on", "x")
        self.assertEqual(code, 0, err)
        self.assertIsNone(self.state(OLD))
        moved = self.state(NEW)
        self.assertEqual(moved["sessionId"], NEW)
        self.assertEqual(moved["watches"]["external_activity:example-org/widget"]["flags"][0]["ref"], 7)

    def test_a_write_status_fork_takeover_moves_the_watch_state(self):
        self.watch_state(OLD)
        code, _, err = self.write_cmd(self.table(), {"working_on": "x"})
        self.assertEqual(code, 0, err)
        self.assertIsNone(self.state(OLD))
        self.assertEqual(self.state(NEW)["sessionId"], NEW)

    def test_a_stopped_session_takeover_moves_the_watch_state(self):
        self.watch_state(OLD)
        os.unlink(os.path.join(self.paths["sessions"], "%d.json" % OWNER_PID))
        code, out, err = self.status_cmd(self.table(), "working-on", "x")
        self.assertEqual(code, 0, err)
        self.assertIn("(no longer running)", out)
        self.assertIsNone(self.state(OLD))
        self.assertEqual(self.state(NEW)["sessionId"], NEW)

    def test_the_aside_path_moves_the_watch_state_too(self):
        self.own_file()
        self.watch_state(OLD)
        code, _, err = self.status_cmd(self.table(), "working-on", "x")
        self.assertEqual(code, 0, err)
        self.assertIsNone(self.state(OLD))
        self.assertEqual(self.state(NEW)["sessionId"], NEW)

    def test_when_both_have_watch_state_the_new_one_is_kept(self):
        self.watch_state(OLD)
        self.watch_state(NEW, checked="2026-12-02T10:00:00+00:00", watches={})
        code, _, err = self.status_cmd(self.table(), "working-on", "x")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.state(NEW)["watches"], {})
        self.assertEqual(self.state(NEW)["checked"], "2026-12-02T10:00:00+00:00")
        self.assertEqual(self.state(OLD)["sessionId"], OLD)   # left for the watch run's cleanup

    def test_a_failed_status_write_moves_nothing(self):
        self.watch_state(OLD)
        with mock.patch.object(write_status, "write_document", side_effect=OSError("disk full")):
            code, _, err = self.status_cmd(self.table(), "working-on", "x")
        self.assertNotEqual(code, 0)
        self.assertEqual(self.state(OLD)["sessionId"], OLD)
        self.assertIsNone(self.state(NEW))

    def test_a_failed_write_status_moves_nothing(self):
        self.watch_state(OLD)
        with mock.patch.object(write_status, "write_document", side_effect=OSError("disk full")):
            code, _, err = self.write_cmd(self.table(), {"working_on": "x"})
        self.assertNotEqual(code, 0)
        self.assertEqual(self.state(OLD)["sessionId"], OLD)
        self.assertIsNone(self.state(NEW))

    def test_a_refused_takeover_moves_nothing(self):
        self.watch_state(OLD)
        self.transcript(OLD, [continued("sid-other")])
        code, _, err = self.status_cmd(self.table(), "working-on", "x")
        self.assert_refused(code, err)
        self.assertEqual(self.state(OLD)["sessionId"], OLD)
        self.assertIsNone(self.state(NEW))

    def test_a_watch_run_that_started_before_the_takeover_keeps_the_moved_state(self):
        # the run read the status files while the owner still held the file; the takeover then
        # wrote the file under the fork's id and moved the state, and the run's cleanup must keep it
        with open(self.target) as fh:
            stale = dict(json.load(fh), watches=[{"kind": "external_activity", "repo": "example-org/widget"}])
        with open(self.target, "w") as fh:
            json.dump(stale, fh)
        self.watch_state(OLD)
        self.watch_state("sid-gone")     # a session no status file declares: the cleanup clears it
        code, _, err = self.status_cmd(self.table(), "working-on", "x")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.state(NEW)["sessionId"], NEW)
        with mock.patch.object(watches, "_status_files", return_value=[stale]):
            watches.run(self.paths, out=io.StringIO(), parked_path=os.path.join(self.tmp.name, "parked.json"),
                        gh=NoGitHub())
        self.assertTrue(self.state(NEW)["watches"])
        self.assertEqual(self.state("sid-gone")["watches"], {})

if __name__ == "__main__":
    unittest.main()
