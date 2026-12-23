"""A parked interactive session and its live background job share a board row."""
import asyncio
import json
import os
import tempfile
import unittest
import io
import time
from unittest import mock

import test_app  # noqa: F401  (isolates configuration before fleetwatch loads)
import standin
from waiting import settle
from fleetwatch import app as fapp, config, data, holds, iterm, jump, procbind, prune, resume, send, views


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
        self.start = mock.patch.object(procbind, "start_time",
                                       side_effect=lambda pid: 1_700_000_000 if pid == self.interactive_pid else None)
        self.start.start()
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

    def reg(self, sid, pid, kind, status, name=NAME, **extra):
        row = {"name": name, "sessionId": sid, "pid": pid, "kind": kind,
               "cwd": "/tmp/example-project", "status": status,
               "statusUpdatedAt": standin.ms(-60), "updatedAt": standin.ms(-60)}
        if kind == "interactive":
            row["procStart"] = "Tue Nov 14 22:13:20 2023"
        row.update(extra)
        with open(os.path.join(self.paths["sessions"], sid + ".json"), "w") as fh:
            json.dump(row, fh)

    def records(self):
        return data.build_records(self.paths, standin.NOW, [], ppids={})

    def snapshot(self):
        records = self.records()
        sections, stale = data.classify(records, standin.NOW, 86400, False)
        return fapp.Snapshot(sections, stale, standin.NOW, [], 21,
                             {"ttys": {self.interactive_pid: TTY, self.background_pid: "/dev/ttys077"},
                              "iterm": {TTY}, "err": None}, held=resume.held_map(records))

    def transcript(self):
        folder = os.path.join(self.paths["projects"], "-example-project")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, INTERACTIVE + ".jsonl")
        with open(path, "w") as fh:
            for row in ({"type": "user", "sessionId": INTERACTIVE, "cwd": self.tmp.name,
                         "entrypoint": "cli"},
                        {"type": "custom-title", "sessionId": INTERACTIVE, "customTitle": NAME}):
                fh.write(json.dumps(row, separators=(",", ":")) + "\n")
        old = time.time() - 3600
        os.utime(path, (old, old))

    def close(self):
        self.start.stop()
        self.tmp.cleanup()


class ParkedSessionTests(unittest.TestCase):
    def test_sdk_job_with_interactive_terminal_stays_on_board_and_in_finder(self):
        fixture = ParkedFixture()
        self.addCleanup(fixture.close)
        fixture.reg(BACKGROUND, fixture.background_pid, "bg", "busy", jobId=JOB, entrypoint="sdk-cli")
        for has_status in (True, False):
            with self.subTest(status=has_status):
                if not has_status:
                    os.remove(os.path.join(fixture.paths["status"], "bg.json"))
                snap = fixture.snapshot()
                self.assertEqual([x["r"]["terminal_pid"] for x in snap.view["rows"]], [fixture.interactive_pid])
                self.assertEqual([e["sid"] for e in fapp.find_entries(snap)], [BACKGROUND])
                self.assertEqual(snap.target(NAME, sid=BACKGROUND)[0], TTY)

    def test_unnamed_job_does_not_hide_its_named_terminal(self):
        fixture = ParkedFixture(background=False)
        self.addCleanup(fixture.close)
        fixture.reg(BACKGROUND, fixture.background_pid, "bg", "busy", name=None, jobId=JOB)
        self.assertEqual([r["sessionId"] for r in fixture.records()], [INTERACTIVE])

    def test_prune_keeps_terminal_status_even_under_a_previous_name(self):
        fixture = ParkedFixture()
        self.addCleanup(fixture.close)
        fixture.transcript()
        with open(os.path.join(fixture.paths["status"], "interactive.json"), "w") as fh:
            json.dump({"session": "Earlier name", "sessionId": INTERACTIVE, "updated": standin.iso(-864000)}, fh)
        plan = prune.make_plan(fixture.paths, standin.NOW, fixture.records(), config.default_prune(), True)
        self.assertEqual(plan.left["live"], 2)
        self.assertFalse(plan.candidates)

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

    def test_interactive_prompt_refuses_send(self):
        fixture = ParkedFixture()
        try:
            fixture.reg(INTERACTIVE, fixture.interactive_pid, "interactive", "waiting", parkedJobId=JOB)
            rec = fixture.records()[0]
            with mock.patch.object(send, "terminal_problem", return_value=None), \
                    mock.patch.object(iterm, "type_into_tty") as typed:
                ok, reason = send.deliver(NAME, rec["pid"], BACKGROUND, TTY, "Please review", fixture.paths,
                                          terminal_pid=rec["terminal_pid"], job_id=JOB)
            self.assertFalse(ok)
            self.assertIn("at a prompt", reason)
            typed.assert_not_called()
        finally:
            fixture.close()

    def test_interactive_status_questions_and_holds_share_merged_row(self):
        fixture = ParkedFixture()
        try:
            with open(os.path.join(fixture.paths["status"], "interactive.json"), "w") as fh:
                json.dump({"session": NAME, "sessionId": INTERACTIVE, "updated": standin.iso(-60),
                           "questions": ["Archive the draft?"], "remind": ["Review the draft"]}, fh)
            snap = fixture.snapshot()
            self.assertEqual(len(snap.view["rows"]), 1)
            self.assertIn("Archive the draft?", [q[0] for q in snap.view["rows"][0]["qs"]])
            item = snap.view["timeline"]["buckets"]["no_date"][0]
            for address in (item["owners"][0][1], snap.view["rows"][0]["q_tell"][-1]):
                tty, reason, writer = snap.send_target(*address)
                self.assertEqual((tty, reason), (TTY, None))
                self.assertEqual((writer["sessionId"], writer["pid"], writer["state"]),
                                 (INTERACTIVE, fixture.interactive_pid, "idle"))
            self.assertIn("Review the draft", [i["what"] for i in snap.view["timeline"]["buckets"]["no_date"]])
            item = next(i for i in data.session_upcoming(
                {"remind": ["Review the draft"]}, NAME, []) if i["what"] == "Review the draft")
            key = data.item_key(INTERACTIVE, item)
            memory = holds.Holds({key: {"done": True}})
            snap.derive(memory)
            self.assertIn(key, snap.view["item_keys"])
            self.assertFalse(memory.prune(snap.view["item_keys"], standin.NOW))
            self.assertIn(key, memory.items)
        finally:
            fixture.close()

    def test_terminal_item_send_uses_writer_and_refuses_a_reassigned_pid(self):
        fixture = ParkedFixture()
        self.addCleanup(fixture.close)
        fixture.reg(INTERACTIVE[:9] + "9999-4999-8999-999999999999", standin.DEAD_PID, "interactive", "idle")
        with open(os.path.join(fixture.paths["status"], "interactive.json"), "w") as fh:
            json.dump({"session": NAME, "sessionId": INTERACTIVE, "updated": standin.iso(-60),
                       "questions": ["Archive the draft?"]}, fh)

        async def go():
            app = fapp.FleetwatchApp(fixture.snapshot, interval=3600, paths=fixture.paths)
            async with app.run_test(size=(80, 24)) as pilot:
                await settle(pilot, lambda: app.refreshes, "board load")
                await pilot.press("e")
                app.current.move_to(next(k for k, n in app.current._by_key.items()
                                         if n.question and "Archive the draft?" in n.head.plain))
                await pilot.press("t")
                box = app.screen
                self.assertEqual(box.where, "ttys088 · 11111111-1")
                self.assertEqual(box.deliver("Review"), (True, ""))
                typed.assert_called_once_with(TTY, "Review")
                os.remove(os.path.join(fixture.paths["sessions"], INTERACTIVE + ".json"))
                fixture.reg("another-session", fixture.interactive_pid, "interactive", "idle", parkedJobId=JOB)
                self.assertFalse(box.deliver("Retry")[0])
                typed.assert_called_once()

        with mock.patch.object(send, "terminal_problem", return_value=None), \
                mock.patch.object(iterm, "type_into_tty", return_value=(True, "")) as typed, \
                mock.patch.object(iterm, "submit_tty", return_value=(True, "")):
            asyncio.run(go())

    def test_helper_of_interactive_pid_rolls_into_merged_row(self):
        fixture = ParkedFixture()
        try:
            helper = "33333333-3333-4333-8333-333333333333"
            fixture.reg(helper, os.getpid(), "interactive", "waiting", name="wt-helper-alex")
            recs = data.build_records(fixture.paths, standin.NOW, [],
                                      ppids={os.getpid(): fixture.interactive_pid})
            parent = next(r for r in recs if r["sessionId"] == BACKGROUND)
            child = next(r for r in recs if r["sessionId"] == helper)
            self.assertIs(child["parent"], parent)
            self.assertIn(child, parent["children"])
        finally:
            fixture.close()

    def test_stale_or_reused_interactive_pid_does_not_link(self):
        fixture = ParkedFixture()
        try:
            fixture.reg(INTERACTIVE, standin.DEAD_PID, "interactive", "idle", parkedJobId=JOB)
            self.assertEqual({r["sessionId"] for r in fixture.records()}, {INTERACTIVE, BACKGROUND})
            fixture.reg(INTERACTIVE, fixture.interactive_pid, "interactive", "idle", parkedJobId=JOB,
                        procStart="Tue Nov 14 22:14:00 2023")
            self.assertEqual({r["sessionId"] for r in fixture.records()}, {INTERACTIVE, BACKGROUND})
            fixture.reg(INTERACTIVE, fixture.interactive_pid, "interactive", "idle", parkedJobId=JOB,
                        procStart=None)
            self.assertEqual({r["sessionId"] for r in fixture.records()}, {INTERACTIVE, BACKGROUND})
            fixture.reg(INTERACTIVE, fixture.interactive_pid, "interactive", "idle")
            with open(os.path.join(fixture.paths["sessions"], "0-stale.json"), "w") as fh:
                json.dump({"name": NAME, "sessionId": INTERACTIVE, "pid": standin.DEAD_PID,
                           "kind": "interactive", "parkedJobId": JOB,
                           "procStart": "Tue Nov 14 22:13:20 2023"}, fh)
            self.assertEqual({r["sessionId"] for r in fixture.records()}, {INTERACTIVE, BACKGROUND})
        finally:
            fixture.close()

    def test_unsafe_attach_id_uses_generic_hint(self):
        fixture = ParkedFixture(interactive=False)
        try:
            fixture.reg(BACKGROUND, fixture.background_pid, "bg", "busy")
            with open(os.path.join(fixture.tmp.name, "agents.json"), "w") as fh:
                json.dump([{"name": NAME, "sessionId": BACKGROUND, "kind": "background",
                            "id": "bad id; command", "state": "busy"}], fh)
            self.assertEqual(fixture.snapshot().target(NAME, sid=BACKGROUND)[1],
                             f"{NAME} is a background session; open it with `claude attach`")
            with open(os.path.join(fixture.tmp.name, "agents.json"), "w") as fh:
                json.dump([{"name": NAME, "sessionId": BACKGROUND, "kind": "background",
                            "id": "a" * 33, "state": "busy"}], fh)
            self.assertEqual(fixture.snapshot().target(NAME, sid=BACKGROUND)[1],
                             f"{NAME} is a background session; open it with `claude attach`")
            with open(os.path.join(fixture.tmp.name, "agents.json"), "w") as fh:
                json.dump([], fh)
            self.assertEqual(fixture.snapshot().target(NAME, sid=BACKGROUND)[1],
                             f"{NAME} is a background session; open it with `claude attach`")
        finally:
            fixture.close()

    def test_resume_tab_gate_and_cli_refuse_interactive_session(self):
        fixture = ParkedFixture()
        try:
            fixture.transcript()
            loaded = resume.load(fixture.paths)
            records = fixture.records()
            self.assertIs(resume.held_map(records)[INTERACTIVE], records[0])
            entries = resume.offered(resume.mark_held(loaded.entries(), resume.held_map(records)))
            self.assertNotIn(INTERACTIVE, [e["sid"] for e in entries])
            async def check_tab():
                app = fapp.FleetwatchApp(fixture.snapshot, interval=3600, paths=fixture.paths)
                async with app.run_test(size=(120, 40)) as pilot:
                    await settle(pilot, lambda: app.resume_data is not None, "Resume scan")
                    await pilot.press("4")
                    await settle(pilot, lambda: app.active == views.RESUME_TAB, "Resume tab")
                    self.assertNotIn(INTERACTIVE, app.resume_rows)
                    self.assertNotIn(NAME, app.lists[views.RESUME_TAB].visible_text())
            asyncio.run(check_tab())
            entry = next(e for e in loaded.entries() if e["sid"] == INTERACTIVE)
            with self.assertRaises(resume.Blocked) as caught:
                resume._refuse_if_held(entry, fixture.paths)
            self.assertEqual(caught.exception.kind, "live")
            self.assertIn("still running", str(caught.exception))
            with mock.patch.object(iterm, "jump_context", return_value=fixture.snapshot().jump), \
                    mock.patch.object(iterm, "jump_to_tty", return_value=(True, "")) as raised:
                for answer in ("n", "y"):
                    self.assertEqual(resume._offer_jump(caught.exception, io.StringIO(), lambda _: answer), 3)
                raised.assert_called_once_with(TTY)
            out = io.StringIO()
            with mock.patch.object(data, "default_paths", return_value=fixture.paths), \
                    mock.patch.object(resume, "exec_here") as launch, mock.patch("sys.stdout", out):
                code = resume.main([INTERACTIVE, "--here"])
            self.assertEqual(code, 3)
            self.assertIn("still running", out.getvalue())
            launch.assert_not_called()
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
