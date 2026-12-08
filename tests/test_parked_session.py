"""A parked interactive session and its live background job share a board row."""
import asyncio
import json
import os
import tempfile
import unittest
import io
from unittest import mock

import test_app  # noqa: F401  (isolates configuration before fleetwatch loads)
import standin
from waiting import settle
from fleetwatch import app as fapp, data, iterm, jump, send


NAME = "Archive Helper"
INTERACTIVE = "11111111-1111-4111-8111-111111111111"
BACKGROUND = "22222222-2222-4222-8222-222222222222"
JOB = "a1b2c3d4"
TTY = "/dev/ttys088"


class ParkedFixture:
    def __init__(self, interactive=True, background=True, dead=False):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = standin.build(self.tmp.name)
        for folder in ("sessions", "status"):
            for name in os.listdir(self.paths[folder]):
                os.remove(os.path.join(self.paths[folder], name))
        self.interactive_pid = standin.DEAD_PID if dead else standin.PARENT_PID
        self.background_pid = standin.DEAD_PID if dead else os.getpid()
        if interactive:
            self.reg(INTERACTIVE, self.interactive_pid, "interactive", "idle", parkedJobId=JOB)
        if background:
            self.reg(BACKGROUND, self.background_pid, "bg", "busy", jobId=JOB)
            with open(os.path.join(self.paths["status"], "bg.json"), "w") as fh:
                json.dump({"session": NAME, "sessionId": BACKGROUND, "updated": standin.iso(-60),
                           "working_on": "sorting records", "questions": ["Keep the old index?"]}, fh)
        with open(os.path.join(self.tmp.name, "agents.json"), "w") as fh:
            json.dump([{"name": NAME, "sessionId": BACKGROUND, "kind": "background", "id": JOB,
                        "state": "busy"}] if background else [], fh)

    def reg(self, sid, pid, kind, status, **extra):
        row = {"name": NAME, "sessionId": sid, "pid": pid, "kind": kind,
               "cwd": "/tmp/example-project", "status": status,
               "statusUpdatedAt": standin.ms(-60), "updatedAt": standin.ms(-60)}
        row.update(extra)
        with open(os.path.join(self.paths["sessions"], sid + ".json"), "w") as fh:
            json.dump(row, fh)

    def records(self):
        return data.build_records(self.paths, standin.NOW, [], ppids={})

    def snapshot(self):
        sections, stale = data.classify(self.records(), standin.NOW, 86400, False)
        return fapp.Snapshot(sections, stale, standin.NOW, [], 21,
                             {"ttys": {self.interactive_pid: TTY, self.background_pid: "/dev/ttys077"},
                              "iterm": {TTY}, "err": None})

    def close(self):
        self.tmp.cleanup()


class ParkedSessionTests(unittest.TestCase):
    def test_linked_pair_has_background_data_and_interactive_target(self):
        fixture = ParkedFixture()
        try:
            snap = fixture.snapshot()
            self.assertEqual(len(snap.view["rows"]), 1)
            rec = snap.view["rows"][0]["r"]
            self.assertEqual((rec["sessionId"], rec["state"], rec["status"]["working_on"]),
                             (BACKGROUND, "busy", "sorting records"))
            self.assertEqual(snap.target(NAME, sid=BACKGROUND)[0], TTY)
            self.assertEqual(snap.send_target(BACKGROUND, NAME)[0], TTY)
            self.assertEqual(len(fapp.find_entries(snap)), 1)
            self.assertEqual(jump.tty_of(rec, snap.jump)[0], TTY)
        finally:
            fixture.close()

    def test_unlinked_background_has_attach_message(self):
        fixture = ParkedFixture(interactive=False)
        try:
            snap = fixture.snapshot()
            self.assertEqual(len(snap.view["rows"]), 1)
            expected = f"{NAME} is a background session; open it with `claude attach {JOB}`"
            self.assertEqual(snap.target(NAME, sid=BACKGROUND)[1], expected)
            self.assertEqual(snap.send_target(BACKGROUND, NAME)[1], expected)
        finally:
            fixture.close()

    def test_sending_checks_the_background_state_and_interactive_terminal(self):
        fixture = ParkedFixture()
        try:
            snap = fixture.snapshot()
            tty, _, rec = snap.send_target(BACKGROUND, NAME)
            checked = []
            def terminal(name, pid, target):
                checked.append((pid, target))
                return None
            with mock.patch.object(send, "terminal_problem", side_effect=terminal), \
                    mock.patch.object(iterm, "type_into_tty", return_value=(True, "")) as typed, \
                    mock.patch.object(iterm, "submit_tty", return_value=(True, "")), \
                    mock.patch.object(send.time, "sleep"):
                self.assertEqual(send.deliver(NAME, rec["pid"], BACKGROUND, tty, "Please review", fixture.paths,
                                              terminal_pid=rec["terminal_pid"], job_id=JOB), (True, ""))
            self.assertEqual(checked, [(fixture.interactive_pid, TTY)] * 2)
            typed.assert_called_once_with(TTY, "Please review")
            fixture.reg(INTERACTIVE, fixture.interactive_pid, "interactive", "idle", parkedJobId="other-job")
            with mock.patch.object(iterm, "type_into_tty") as typed:
                ok, reason = send.deliver(NAME, rec["pid"], BACKGROUND, tty, "Please review", fixture.paths,
                                          terminal_pid=rec["terminal_pid"], job_id=JOB)
            self.assertFalse(ok)
            self.assertIn("parked job or terminal changed", reason)
            typed.assert_not_called()
        finally:
            fixture.close()

    def test_parked_job_without_live_background_keeps_interactive_row(self):
        fixture = ParkedFixture(background=False)
        try:
            recs = fixture.records()
            self.assertEqual(len(recs), 1)
            self.assertEqual(recs[0]["sessionId"], INTERACTIVE)
            self.assertEqual(fixture.snapshot().target(NAME, sid=INTERACTIVE)[0], TTY)
        finally:
            fixture.close()

    def test_dead_pair_does_not_link(self):
        fixture = ParkedFixture(dead=True)
        try:
            recs = fixture.records()
            self.assertEqual({r["sessionId"] for r in recs}, {INTERACTIVE, BACKGROUND})
            self.assertFalse(any(r.get("terminal_pid") for r in recs))
        finally:
            fixture.close()

    def test_named_jump_uses_the_parked_terminal(self):
        fixture = ParkedFixture()
        try:
            env = {"FLEETWATCH_AGENTS_CMD": fixture.paths["command"],
                   "FLEETWATCH_SESSIONS_DIR": fixture.paths["sessions"],
                   "FLEETWATCH_JOBS_DIR": fixture.paths["jobs"],
                   "FLEETWATCH_STATUS_DIR": fixture.paths["status"], "FLEETWATCH_PS_CMD": "true"}
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, env), mock.patch.object(iterm, "jump_context", return_value=fixture.snapshot().jump), \
                    mock.patch.object(iterm, "jump_to_tty", return_value=(True, "")) as raised:
                self.assertEqual(jump.main([NAME], out, err), 0, err.getvalue())
            raised.assert_called_once_with(TTY)
        finally:
            fixture.close()

    def test_missing_and_unknown_link_fields_leave_the_records_separate(self):
        fixture = ParkedFixture()
        try:
            fixture.reg(BACKGROUND, fixture.background_pid, "bg", "busy", futureKey={"job": JOB})
            self.assertEqual({r["sessionId"] for r in fixture.records()}, {INTERACTIVE, BACKGROUND})
        finally:
            fixture.close()

    def test_ambiguous_job_holders_leave_the_records_separate(self):
        fixture = ParkedFixture()
        try:
            fixture.reg("33333333-3333-4333-8333-333333333333", fixture.background_pid,
                        "bg", "busy", jobId=JOB)
            self.assertEqual(len(fixture.records()), 3)
            self.assertFalse(any(r.get("terminal_pid") for r in fixture.records()))
        finally:
            fixture.close()

    def test_board_enter_t_ctrl_t_and_finder(self):
        fixture = ParkedFixture()
        calls = []
        try:
            async def go():
                app = fapp.FleetwatchApp(fixture.snapshot, interval=3600)
                async with app.run_test(size=(120, 40)) as pilot:
                    await settle(pilot, lambda: app.refreshes, "board load")
                    await pilot.press("3")
                    await settle(pilot, lambda: app.active == 2, "sessions tab")
                    self.assertEqual(len(fapp.find_entries(app.snapshot)), 1)
                    app.current.move_to(next(k for k in app.current._order
                                             if app.current._by_key[k].session == NAME
                                             and not app.current._by_key[k].section))
                    await pilot.press("enter")
                    await settle(pilot, lambda: calls, "jump")
                    self.assertEqual(calls[-1], TTY)
                    await pilot.press("t")
                    await settle(pilot, lambda: isinstance(app.screen, fapp.SendScreen), "send box")
                    await pilot.press("escape")
                    await pilot.press("ctrl+t")
                    await settle(pilot, lambda: len(calls) == 2, "review jump")
                    self.assertEqual(calls[-1], TTY)
                    await pilot.press("ctrl+k")
                    await settle(pilot, lambda: isinstance(app.screen, fapp.FindScreen), "finder")
                    self.assertEqual(len(app.screen.shown), 1)
                    await pilot.press("escape")
            with mock.patch.object(iterm, "jump_to_tty", side_effect=lambda tty: (calls.append(tty), (True, ""))[1]), \
                    mock.patch.object(fapp, "review_send", return_value=(False, "review request not sent", None)):
                asyncio.run(go())
        finally:
            fixture.close()

    def test_unlinked_background_keys_explain_attach(self):
        fixture = ParkedFixture(interactive=False)
        try:
            async def go():
                app = fapp.FleetwatchApp(fixture.snapshot, interval=3600)
                async with app.run_test(size=(120, 40)) as pilot:
                    await settle(pilot, lambda: app.refreshes, "board load")
                    await pilot.press("3")
                    app.current.move_to(next(k for k in app.current._order
                                             if app.current._by_key[k].session == NAME
                                             and not app.current._by_key[k].section))
                    for key in ("enter", "t", "ctrl+t"):
                        await pilot.press(key)
                        self.assertIn(f"claude attach {JOB}", app.status_text)
            asyncio.run(go())
        finally:
            fixture.close()


if __name__ == "__main__":
    unittest.main()
