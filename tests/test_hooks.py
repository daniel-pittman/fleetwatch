"""Agent hook events and Claude Code JSONL records in isolated session folders."""
import io
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from fleetwatch import data, hooks
from tests import shared_executables


ROOT = Path(__file__).resolve().parents[1]
SID = "example-session"
NOW = datetime.fromisoformat("2026-12-10T12:00:00+00:00").timestamp()


def entry(role, content, **metadata):
    return {"type": role, "message": {"role": role, "content": content}, **metadata}


def text(value):
    return {"type": "text", "text": value}


def tool(command, id_="tool-example", **fields):
    return {"type": "tool_use", "id": id_, "name": "Bash", "input": {"command": command, **fields}}


class HookCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        folders = dict(HOME="home", FLEETWATCH_CONFIG_DIR="config", XDG_STATE_HOME="state",
                       XDG_DATA_HOME="data", FLEETWATCH_SESSIONS_DIR="sessions", FLEETWATCH_STATUS_DIR="status")
        values = {key: str(self.root / name) for key, name in folders.items()}
        for path in values.values():
            Path(path).mkdir()
        self.enterContext(mock.patch.dict(os.environ, dict(
            values, PYTHONPATH=str(ROOT), FLEETWATCH_NO_MIGRATE="1")))
        os.environ.pop("FLEETWATCH_PS_CMD", None)
        self.enterContext(mock.patch.object(data, "LOCAL_TZ", timezone.utc))
        self.config = self.root / "config/settings.toml"
        self.state = self.root / "state/fleetwatch/hooks"
        self.transcript = self.root / "example.jsonl"
        self.stop_event = {"hook_event_name": "Stop", "transcript_path": str(self.transcript),
                           "stop_hook_active": False, "session_id": SID, "cwd": "/work/example-widget/"}
        self.prompt_event = {"hook_event_name": "UserPromptSubmit", "transcript_path": str(self.transcript),
                             "session_id": SID, "cwd": "/work/example-widget", "prompt": "Review the draft."}

    def record(self, *entries, trailing_newline=True):
        lines = "\n".join(json.dumps(item, ensure_ascii=False) for item in entries)
        self.transcript.write_text(lines + ("\n" if trailing_newline else ""), encoding="utf-8")

    def invoke(self, name, event):
        out = io.StringIO()
        payload = event if isinstance(event, str) else json.dumps(event)
        self.assertEqual(hooks.run([name], io.StringIO(payload), out), 0)
        return json.loads(out.getvalue()) if out.getvalue() else None

    def cli(self, *args, event=None, timeout=5):
        return subprocess.run([sys.executable, "-P", "-m", "fleetwatch", *args],
                              cwd=self.root, input=json.dumps(event), capture_output=True, text=True, timeout=timeout)

    def register(self, pid, sid=SID, name="Example Widget", **fields):
        path = self.root / "sessions" / f"{pid}.json"
        path.write_text(json.dumps({"pid": pid, "name": name, "sessionId": sid, **fields}), encoding="utf-8")

    def local_holds(self, holds):
        (self.root / "config/state.json").write_text(json.dumps({"version": 2, "holds": holds}), encoding="utf-8")

    def status(self, name="example-widget", **fields):
        doc = {"session": "Example Widget", "sessionId": SID, "updated": "2026-12-10T11:49:00Z", **fields}
        (self.root / "status" / f"{name}.json").write_text(json.dumps(doc), encoding="utf-8")


class StatusQuestion(HookCase):
    def setUp(self):
        super().setUp()
        self.log = self.state / "status-question.log"

    def stop(self, **fields):
        return self.invoke("status-question", dict(self.stop_event, **fields))

    def forget_last_stop(self):
        """Put the session back before its first Stop, when no earlier board is known."""
        for path in (self.state / "asks").glob("*"):
            path.unlink()

    def test_fallback_handles_multiple_text_blocks_and_logs_only_metadata(self):
        self.record(entry("user", "Review the draft."),
                    entry("assistant", [text("I reviewed the draft."), text("Should I publish it?"), text("🤖 Review Bot")]))
        answer = self.stop()
        self.assertEqual(answer["decision"], "block")
        self.assertIn('fleetwatch status question add "<a few words>"', answer["reason"])
        self.assertIn("rhetorical or for another session", answer["reason"])
        self.assertEqual(len(answer["reason"].splitlines()), 1)
        self.assertEqual(self.stop()["decision"], "block")
        lines = (self.state / "status-question.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        for line in lines:
            stamp, sid, basename, trigger = line.split("\t")
            self.assertIsNotNone(datetime.fromisoformat(stamp).tzinfo)
            self.assertEqual((sid, basename, trigger), (SID, "example-widget", "question-mark"))

    def test_event_final_text_takes_precedence_even_when_empty(self):
        self.record(entry("user", "Review the draft."), entry("assistant", [text("Should I publish it?")]))
        self.assertIsNone(self.stop(last_assistant_message="The review is complete."))
        self.assertIsNone(self.stop(last_assistant_message=""))
        self.record(entry("user", "Review the draft."), entry("assistant", [text("The review is complete.")]))
        self.assertEqual(self.stop(last_assistant_message="Should I publish it?")["decision"], "block")

    def test_only_the_last_assistant_entry_supplies_fallback_text(self):
        self.record(entry("user", "Review the draft."),
                    entry("assistant", [text("Should I publish it?")]),
                    entry("assistant", [tool("ls")]))
        self.assertIsNone(self.stop())

    def test_last_nonempty_paragraph_ignores_robot_footer_and_markdown_closers(self):
        self.record(entry("user", "Review the draft."))
        endings = ("**Should I publish it?**", '“Should I publish it?”',
                   "(`Should I publish it?`)", '"_Should I publish it?_"')
        for ending in endings:
            with self.subTest(ending=ending):
                final = f"I reviewed the draft.\r\n\r\n{ending}\r\n \r\n\r\n🤖 Review Bot\r\n"
                self.assertEqual(self.stop(last_assistant_message=final)["decision"], "block")

    def test_configured_footer_pattern_matches_at_the_start(self):
        self.config.write_text("[hooks]\nfooter_pattern = '^Review [0-9]+:'\n", encoding="utf-8")
        self.record(entry("user", "Review the draft."))
        self.assertEqual(self.stop(last_assistant_message="Publish it?\n\nReview 3: automated note")["decision"], "block")
        self.assertIsNone(self.stop(last_assistant_message="Publish it?\n\nA Review 3: automated note"))
        self.assertIsNone(self.stop(last_assistant_message="I reviewed it.\n\n🤖 Publish it?"))
        self.assertIsNone(self.stop(last_assistant_message="Publish it?\n\nThe review is complete."))

    def test_each_status_command_in_a_tool_input_suppresses_the_block(self):
        for command in ("fleetwatch status question add 'Publish it?'", "fleetwatch write-status",
                        "cd /work/example-widget && fleetwatch persona  commit",
                        "fleetwatch status --status-dir /work/status question add 'Publish it?'",
                        "fleetwatch status question add -- --help",
                        "fleetwatch write-status -- --dry-run",
                        "fleetwatch status scope bulletin off",
                        "fleetwatch status scope bulletin on",
                        "python -m fleetwatch status question add 'Publish it?'",
                        "python3 -P -m fleetwatch write-status",
                        "/usr/bin/python3.12 -u -W ignore -m fleetwatch status working-on 'Drafting'",
                        "python3 -mfleetwatch persona commit",
                        "uvx fleetwatch status question add 'Publish it?'",
                        "uvx --from fleetwatch==1.14.0 fleetwatch write-status",
                        "uvx --python 3.12 -- fleetwatch@latest status working-on 'Drafting'",
                        "printf '%s' '{}' | /opt/example/bin/fleetwatch write-status"):
            with self.subTest(command=command):
                self.record(entry("user", "Review the draft."),
                            entry("assistant", [tool(command)]),
                            entry("user", [{"type": "tool_result", "tool_use_id": "tool-example"},
                                           text("Tool result note.")]),
                            entry("user", "Metadata text.", isMeta=True),
                            entry("assistant", [text("Should I publish it?")]))
                self.assertIsNone(self.stop())
                self.forget_last_stop()
        self.assertFalse(self.log.exists())

    def test_read_only_commands_and_command_mentions_do_not_count(self):
        for command in ("fleetwatch status show", "fleetwatch status --status-dir /work/status show --json",
                        "fleetwatch status scope", "fleetwatch status --status-dir /work/status scope",
                        "fleetwatch status scope bulletin",
                        "fleetwatch status --help", "fleetwatch status question add --help",
                        "fleetwatch write-status --print-path", "fleetwatch write-status --dry-run",
                        "fleetwatch write-status --help", "fleetwatch persona commit --help",
                        "python3 -m fleetwatch status show",
                        "python3 -m fleetwatch status scope",
                        "python3 -c 'fleetwatch write-status'",
                        "uvx fleetwatch status show",
                        "uvx fleetwatch status scope",
                        "bash -c 'fleetwatch write-status'",
                        "echo 'fleetwatch status question add Publish?'"):
            with self.subTest(command=command):
                self.record(entry("user", "Review the draft."),
                            entry("assistant", [tool(command)]),
                            entry("user", [{"type": "tool_result", "tool_use_id": "tool-example"}]),
                            entry("assistant", [text("Should I publish it?")]))
                self.assertEqual((self.stop() or {}).get("decision"), "block")
        self.record(entry("user", "Review the draft."),
                    entry("assistant", [tool("ls", description="Use fleetwatch status question add later."),
                                        text("Should I publish it?")]))
        self.assertEqual((self.stop() or {}).get("decision"), "block")

    def test_stop_stays_silent_when_status_updated_after_turn_began_despite_transcript_lag(self):
        # Transcript lags: the user prompt is on disk, the assistant reply came via the event,
        # and the turn's status write is not in the transcript yet, but the status file updated.
        self.record(entry("user", "Review the draft.", timestamp="2026-12-10T12:00:05.412Z"))
        self.status(updated="2026-12-10T12:00:05Z")
        self.assertIsNone(self.stop(last_assistant_message="Should I publish it?"))
        self.forget_last_stop()

        self.status(updated="2026-12-10T12:00:08Z")
        self.assertIsNone(self.stop(last_assistant_message="Should I publish it?"))
        self.assertFalse(self.log.exists())
        self.forget_last_stop()

        # A status written before the turn began does not suppress the reminder.
        self.status(updated="2026-12-10T12:00:04Z")
        self.assertEqual(self.stop(last_assistant_message="Should I publish it?")["decision"], "block")

        # Another session's fresh status file does not suppress this session's reminder.
        self.status("other-session", sessionId="other-session", updated="2026-12-10T12:00:09Z")
        self.assertEqual(self.stop(last_assistant_message="Should I publish it?")["decision"], "block")

    def test_status_question_log_prunes_oldest_entries_when_over_limit(self):
        self.record(entry("user", "Review the draft."), entry("assistant", [text("Should I publish it?")]))
        with mock.patch.object(hooks, "LOG_MAX_BYTES", 80), mock.patch.object(hooks, "LOG_KEEP_LINES", 2):
            for idx in range(5):
                self.assertEqual(self.stop(cwd=f"/work/widget-{idx}")["decision"], "block")
        lines = (self.state / "status-question.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual([line.split("\t")[2] for line in lines], ["widget-3", "widget-4"])

    def test_tool_errors_are_matched_to_their_own_calls(self):
        read = tool("fleetwatch status show", "tool-read")
        write = tool("fleetwatch status question add 'Publish it?'")
        for failed, decision in (("tool-example", "block"), ("tool-read", None)):
            with self.subTest(failed=failed):
                results = [{"type": "tool_result", "tool_use_id": call["id"], "is_error": call["id"] == failed}
                           for call in (read, write)]
                self.record(entry("user", "Review the draft."),
                            entry("assistant", [read, write]),
                            entry("user", results),
                            entry("assistant", [text("Should I publish it?")]))
                self.assertEqual((self.stop() or {}).get("decision"), decision)

    def test_helper_sessions_do_not_get_a_stop_reminder(self):
        self.record(entry("user", "Review the draft."), entry("assistant", [text("Should I publish it?")]))
        with mock.patch.object(hooks.os, "getppid", return_value=4000):
            for name, entrypoint in (("wt-example", "cli"), ("Draft review", "sdk-cli"), ("Draft review", "sdk-py")):
                with self.subTest(name=name, entrypoint=entrypoint):
                    self.register(4000, name=name, entrypoint=entrypoint)
                    self.assertIsNone(self.stop())
        self.assertFalse(self.state.exists())

    def test_string_and_list_human_prompts_exclude_earlier_tool_calls(self):
        for prompt in ("Review the draft.", [text("Review the draft."), {"type": "image"}]):
            with self.subTest(prompt=prompt):
                self.record(entry("user", "Find the draft."),
                            entry("assistant", [tool("fleetwatch write-status")]),
                            entry("user", prompt),
                            entry("assistant", [text("Should I publish it?")]))
                self.assertEqual(self.stop()["decision"], "block")

    def test_only_tool_use_input_with_a_matching_command_counts(self):
        self.record(entry("user", "Review the draft."),
                    entry("assistant", [text("I could run fleetwatch status."),
                                        tool("fleetwatch hook status-question"),
                                        tool("fleetwatch status-report")]),
                    entry("assistant", [text("Should I publish it?")]))
        self.assertEqual(self.stop()["decision"], "block")

    def test_corrupt_history_before_the_latest_human_prompt_is_not_parsed(self):
        self.record(entry("user", "Review the draft."), entry("assistant", [text("Should I publish it?")]))
        self.transcript.write_bytes(b"{\n" + self.transcript.read_bytes())
        self.assertEqual(self.stop()["decision"], "block")

    def test_followup_stop_is_silent_and_never_logs_twice(self):
        self.record(entry("user", "Review the draft."), entry("assistant", [text("Should I publish it?")]))
        self.assertEqual(self.stop()["decision"], "block")
        self.assertIsNone(self.stop(stop_hook_active=True))
        self.assertEqual(len((self.state / "status-question.log").read_bytes().splitlines()), 1)

    def test_disabled_hook_does_not_read_transcript_or_write_state(self):
        self.config.write_text("[hooks]\nstatus_question = false\n", encoding="utf-8")
        with mock.patch.object(Path, "is_file", side_effect=AssertionError) as accessed:
            self.assertIsNone(self.stop(last_assistant_message="Should I publish it?"))
        accessed.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_malformed_input_and_unreadable_transcript_fail_open(self):
        for payload in ("{", "null", "[]"):
            with self.subTest(payload=payload):
                self.assertIsNone(self.invoke("status-question", payload))
        self.assertIsNone(self.stop(last_assistant_message="Should I publish it?"))
        self.transcript.write_bytes(b"{\n")
        self.assertIsNone(self.stop(last_assistant_message="Should I publish it?"))
        self.assertFalse(self.state.exists())

    def test_transcript_read_and_log_write_errors_leave_hook_silent(self):
        self.record(entry("user", "Review the draft."), entry("assistant", [text("Should I publish it?")]))
        with mock.patch.object(Path, "open", side_effect=PermissionError):
            self.assertIsNone(self.stop())
        self.state.parent.mkdir(parents=True)
        self.state.write_text("A file in place of the hooks folder.", encoding="utf-8")
        self.assertIsNone(self.stop())

    def test_bad_settings_fail_open(self):
        self.record(entry("user", "Review the draft."), entry("assistant", [text("Should I publish it?")]))
        for config in ("[hooks", "[hooks]\nstatus_question = 1", "[hooks]\nfooter_pattern = '('"):
            with self.subTest(config=config):
                self.config.write_text(config, encoding="utf-8")
                self.assertIsNone(self.stop())
        self.assertFalse(self.state.exists())

    def test_a_routine_status_write_does_not_count_after_the_first_stop(self):
        def turn(command, final="Should I publish the draft to example.com today?"):
            self.record(entry("user", "Review the draft."), entry("assistant", [tool(command)]),
                        entry("assistant", [text(final)]))
            return (self.stop() or {}).get("decision")

        old = {"id": "q1", "q": "Which venue?"}
        self.status(questions=[old])
        self.assertIsNone(turn("ls", "The review is complete."))
        for command in ("fleetwatch write-status", "fleetwatch persona commit", "sh /work/loop.sh",
                        "fleetwatch status working-on 'Drafting'", "fleetwatch status question answer q1"):
            with self.subTest(command=command):
                # A new venue each time, so no turn repeats an earlier ask.
                self.assertEqual(turn(command, f"Should I send the notes about {command[-14:]} to the new venue "
                                               "list now?"), "block")
        for change in ({"questions": [old, {"id": "q2", "q": "Publish the draft?"}]},
                       {"questions": [dict(old, q="Which venue, and publish the draft?")]},
                       {"questions": [old], "upcoming": [{"id": "t1", "what": "Sign in", "due": "2026-12-11"}]},
                       {"questions": [old], "upcoming": [{"id": "t1", "what": "Sign in", "due": "2026-12-12"}]}):
            with self.subTest(change=change):
                self.status(**change)
                self.assertIsNone(turn("sh /work/loop.sh"))
        # A snooze or an answered question adds nothing.
        self.status(upcoming=[{"id": "t1", "what": "Sign in", "due": "2026-12-12", "snoozed_until": "2026-12-20"}])
        self.assertEqual(turn("sh /work/loop.sh", "Could you choose between the blue and the green cover?"), "block")

    def test_an_unreadable_status_does_not_make_old_items_look_new(self):
        self.record(entry("user", "Review the draft."))
        self.status(questions=[{"id": "q1", "q": "Which venue?"}])
        self.assertIsNone(self.stop(last_assistant_message="Done."))
        for broken in ({"side_effect": OSError}, {"return_value": None}):
            with mock.patch.object(data, "session_status_file", **broken):
                self.assertIsNone(self.stop(last_assistant_message="Done."))
        self.assertEqual(self.stop(last_assistant_message="Should I publish it?")["decision"], "block")

    def test_a_timed_session_is_reminded_once_per_ask(self):
        self.record(entry("user", "Check for news."))
        ask = "Quiet at %s: nothing new. Should I stay paused until you approve the December plan?"
        for hours, shown, decision in ((0, "12:00 PM", "block"), (0.5, "12:29 PM", None), (6, "**18:01**", None),
                                       (6.1, "18:06:30:", None), (6.2, "6:12pm", None), (6.3, "18:18Z", None),
                                       (11.9, "11:50 pm", None), (13, "1:00 AM", None), (25, "1:00 PM", "block")):
            with self.subTest(hours=hours), mock.patch.object(hooks.time, "time", return_value=NOW + hours * 3600):
                self.assertEqual((self.stop(last_assistant_message=ask % shown) or {}).get("decision"), decision)

    def test_one_changed_word_is_a_new_ask(self):
        self.record(entry("user", "Check for news."))
        for pattern, words in (
                ("Should I %s the old customer records in the archive database for another year?", ("keep", "delete")),
                ("Everything passed, so should I deploy this build to %s for all customers now?", ("staging", "production")),
                ("Should I merge widget change %s into the release branch now?", ("41", "42")),
                ("Should I move option %s of the plan to the next release?", ("A", "B")),
                ("Should I book the design review for %s tomorrow in the large room?", ("10:30 AM", "11:30 AM")),
                ("Can I switch the example service over to 127.0.0.1:%s now?", ("1200", "1201"))):
            for word in words:
                with self.subTest(pattern=pattern, word=word), \
                        mock.patch.object(hooks.time, "time", return_value=NOW):
                    self.assertEqual(self.stop(last_assistant_message=pattern % word)["decision"], "block")

    def test_an_unrelated_item_or_an_answer_does_not_hide_a_later_ask(self):
        self.record(entry("user", "Check for news."))
        ask = "Should I stay paused until you approve the December plan?"
        self.assertIsNone(self.stop(last_assistant_message="Done."))
        self.status(questions=[{"id": "q1", "q": "Which venue?"}])
        self.assertIsNone(self.stop(last_assistant_message=ask))                       # something was recorded
        self.assertEqual(self.stop(last_assistant_message=ask)["decision"], "block")   # but the ask may not have been
        self.assertIsNone(self.stop(last_assistant_message=ask))
        self.status(questions=[])
        self.assertEqual(self.stop(last_assistant_message=ask)["decision"], "block")   # answered, then asked again

    def timed_turn(self, final, status, wrote=True, cadence_min=30, **fields):
        self.status(**status, **({"cadence_min": cadence_min} if cadence_min is not None else {}))
        calls = [entry("assistant", [tool("fleetwatch write-status")])] if wrote else []
        self.record(entry("user", "Check for news."), *calls)
        return (self.stop(last_assistant_message=final, **fields) or {}).get("decision")

    def test_a_timed_session_with_its_ask_on_the_board_is_not_reminded_every_time(self):
        ask = "%d reviews are open, next check at %d:10. Should I stay paused until you approve the plan?"
        plan = {"questions": [{"id": "q1", "q": "December plan?"}]}
        self.assertIsNone(self.timed_turn("Done.", {}))
        self.assertEqual(self.timed_turn(ask % (1, 1), {}), "block")
        self.assertIsNone(self.timed_turn("Added it.", plan, stop_hook_active=True))
        for firing in range(2, 8):
            with self.subTest(firing=firing):
                self.assertIsNone(self.timed_turn(ask % (firing, firing), plan))
        self.assertIsNone(self.timed_turn("Go ahead?", plan))
        # Without a status write, or once the board changes, the ask is checked again.
        self.assertEqual(self.timed_turn(ask % (9, 9), plan, wrote=False), "block")
        self.assertEqual(self.timed_turn(ask % (10, 10), {}), "block")

    def test_a_session_without_a_timer_is_reminded_of_every_new_ask(self):
        venue, deploy = {"id": "q1", "q": "Which venue?"}, {"id": "q2", "q": "Deploy?"}
        for cadence in (None, 0, True, "30"):
            with self.subTest(cadence=cadence):
                self.forget_last_stop()
                turn = lambda final, items, **fields: self.timed_turn(  # noqa: E731
                    final, {"questions": items}, cadence_min=cadence, **fields)
                self.assertIsNone(turn("Done.", [venue]))
                self.assertEqual(turn("Should I deploy this build to production now?", [venue]), "block")
                self.assertIsNone(turn("Added it.", [venue, deploy], stop_hook_active=True))
                self.assertEqual(turn("Should I delete the old records this afternoon?", [venue, deploy]), "block")
                self.assertIsNone(turn("Checked it.", [venue, deploy], stop_hook_active=True))
                self.assertEqual(turn("Should I also archive the old reports today?", [venue, deploy]), "block")

    def test_a_timed_session_is_checked_again_when_its_board_changes(self):
        venue, plan = {"id": "q1", "q": "Which venue?"}, {"id": "q2", "q": "December plan?"}
        self.assertIsNone(self.timed_turn("Done.", {"questions": [venue]}))
        self.assertEqual(self.timed_turn("Should I send the notes to the team?", {"questions": [venue]}), "block")
        edited = dict(venue, q="Which venue, and send the notes?")
        self.assertIsNone(self.timed_turn("Edited it.", {"questions": [edited]}, stop_hook_active=True))
        self.assertIsNone(self.timed_turn("Send the notes, 2 waiting?", {"questions": [edited]}))
        self.assertIsNone(self.timed_turn("Added one.", {"questions": [edited, plan]}))
        self.assertEqual(self.timed_turn("Send the notes, 3 waiting?", {"questions": [edited, plan]}), "block")

    def test_an_empty_board_never_settles_an_ask(self):
        self.assertIsNone(self.timed_turn("Done.", {}))
        for number in (1, 2, 3):
            with self.subTest(number=number):
                self.assertEqual(self.timed_turn(f"Should I merge widget change {number} into the branch?", {}), "block")
                self.assertIsNone(self.timed_turn("Done.", {}, stop_hook_active=True))

    def test_a_follow_up_from_another_hook_settles_nothing(self):
        venue = {"questions": [{"id": "q1", "q": "Which venue?"}]}
        self.assertIsNone(self.timed_turn("Done.", venue))
        self.assertIsNone(self.timed_turn("Done.", venue, stop_hook_active=True))
        self.assertEqual(self.timed_turn("Should I publish the draft to example.com today?", venue), "block")

    def test_a_command_that_changed_nothing_does_not_count(self):
        self.record(entry("user", "Review the draft."),
                    entry("assistant", [tool("fleetwatch status question edit q1 --text 'Which venue?'")]))
        self.status(questions=[{"id": "q1", "q": "Which venue?"}])
        self.assertIsNone(self.stop(last_assistant_message="Done."))
        self.assertEqual(self.stop(last_assistant_message="Should I publish it?")["decision"], "block")

    def test_saved_state_holds_no_reply_or_board_text(self):
        self.record(entry("user", "Review the draft."))
        self.status(questions=[{"id": "q1", "q": "Zanzibar venue?"}])
        self.stop(last_assistant_message="Should I send the Kilimanjaro draft to the whole team today?")
        saved = "".join(p.read_text(encoding="utf-8") for p in self.state.rglob("*") if p.is_file())
        self.assertIn("items", saved)
        for word in ("zanzibar", "kilimanjaro", "venue", "team"):
            self.assertNotIn(word, saved.casefold())

    def test_damaged_saved_state_starts_over(self):
        self.record(entry("user", "Review the draft."))
        self.stop(last_assistant_message="Done.")
        saved = next((self.state / "asks").iterdir())
        for content in ("{", "[]", '{"items": 1, "asks": {}}', '{"items": [], "asks": [1]}',
                        '{"items": [], "asks": {"a": "b"}}', "[" * 100000):
            with self.subTest(content=content):
                saved.write_text(content, encoding="utf-8")
                self.assertEqual(self.stop(last_assistant_message="Should I publish it?")["decision"], "block")

    def test_adding_to_the_board_does_not_repeat_a_reminder(self):
        ask = "The draft budget for the widget launch is saved. Do you want me to send it to Alex today?"
        venue, budget, badges = ({"id": i, "q": q} for i, q in (
            ("a", "Pick a venue?"), ("b", "Send the budget to Alex?"), ("c", "Order badges?")))
        event = dict(self.stop_event, last_assistant_message=ask)
        self.record(entry("user", "Check for news."))
        self.status(questions=[venue])
        self.assertEqual(self.invoke("status-question", event)["decision"], "block")
        self.status(questions=[venue, budget])
        self.assertIsNone(self.invoke("status-question", dict(event, stop_hook_active=True)))
        self.assertIsNone(self.invoke("status-question", event))
        self.status(questions=[venue, budget, badges])
        for _ in range(2):
            self.assertIsNone(self.invoke("status-question", event))

    def test_long_internal_whitespace_finishes_under_one_second(self):
        self.record(entry("user", "Review the draft."))
        event = dict(self.stop_event, last_assistant_message="The draft is ready." + " " * 90000 + " Publish it?")
        start = time.perf_counter()
        answer = self.invoke("status-question", event)
        elapsed = time.perf_counter() - start
        self.assertEqual(answer["decision"], "block")
        self.assertLess(elapsed, 1.0, f"90k spaces took {elapsed:.3f} seconds")

    def test_5000_entries_in_one_turn_finish_under_one_second(self):
        # The first prompt forces the scan over the whole turn, including an entry
        # bigger than the read chunk and a final line without a newline.
        progress = entry("progress", {"text": "Reviewing a fictional draft."})
        long_progress = entry("progress", {"text": "Résumé " * 12000})
        self.record(entry("user", "Review the draft."), *([progress] * 4997), long_progress,
                    entry("assistant", [text("Should I publish the résumé?")]), trailing_newline=False)
        start = time.perf_counter()
        answer = self.invoke("status-question", self.stop_event)
        elapsed = time.perf_counter() - start
        self.assertEqual(answer["decision"], "block")
        self.assertLess(elapsed, 1.0, f"5,000 entries took {elapsed:.3f} seconds")


JUDGE = """#!/bin/sh
printf '%s\\n' "$@" > "$JUDGE_FOLDER/args"
case "$*" in *"open items already"*) kind=board- ;; *) kind= ;; esac
cat > "$JUDGE_FOLDER/${kind}input"
printf '%s\\n' "$@" > "$JUDGE_FOLDER/${kind}args"
echo call >> "$JUDGE_FOLDER/${kind}calls"
cat "$JUDGE_FOLDER/${kind}answer"
"""


class AskJudge(HookCase):
    """[hooks] ask_judge: a Claude model decides about replies with no closing question mark."""

    SIGN_IN = ("I can't confirm it, because the store console is signed out. When you have a minute, please sign in there.",
               "When you have a minute, please sign in so I can confirm it.",
               "The console is still signed out, so I can't see the review status until you sign in there.",
               "All I need is for you to sign in on the open tab. I'll check it from there. If they have it, I'll ask "
               "about the older build.")

    def setUp(self):
        super().setUp()
        self.judge = self.root / "judge"
        self.judge.mkdir()
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        shared_executables.link(bin_dir, "claude", "ask-judge", JUDGE)
        self.enterContext(mock.patch.dict(os.environ, {
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"], "JUDGE_FOLDER": str(self.judge)}))
        self.config.write_text('[hooks]\nask_judge = "haiku"\n', encoding="utf-8")
        self.answer("sign in to the console; true")
        self.answer("sign in to the console; 0", "board-")
        self.record(entry("user", "Check for news."))

    def answer(self, value, kind=""):
        (self.judge / (kind + "answer")).write_text(value, encoding="utf-8")

    def calls(self, kind=""):
        path = self.judge / (kind + "calls")
        return len(path.read_text().splitlines()) if path.exists() else 0

    def stop(self, final, **fields):
        return (self.invoke("status-question", dict(self.stop_event, last_assistant_message=final, **fields))
                or {}).get("decision")

    def test_requests_without_a_question_mark_are_caught(self):
        for final in self.SIGN_IN:
            with self.subTest(final=final):
                self.assertEqual(self.stop(final), "block")
        self.assertEqual(self.calls(), 4)
        args = (self.judge / "args").read_text().splitlines()
        self.assertEqual(args[args.index("--model") + 1], "haiku")
        self.assertIn("--no-session-persistence", args)
        options = json.loads(args[args.index("--settings") + 1])
        # A short retention here would let Claude Code's cleanup delete the user's transcripts.
        self.assertGreaterEqual(options["cleanupPeriodDays"], 36500)
        self.assertTrue(options["disableAllHooks"])
        self.assertEqual(args[args.index("--setting-sources") + 1], "")

    def test_a_hanging_judge_is_stopped(self):
        with mock.patch.object(hooks.subprocess, "run", side_effect=subprocess.TimeoutExpired("claude", 7)) as run, \
                mock.patch.object(hooks, "_calling_record", return_value=None):
            self.assertIsNone(self.stop(self.SIGN_IN[0]))
        self.assertLessEqual(run.call_args.kwargs["timeout"], hooks.JUDGE_TIMEOUT_S)
        self.assertGreater(run.call_args.kwargs["timeout"], hooks.JUDGE_TIMEOUT_S - 1)

    def test_a_report_stays_silent(self):
        for answer in ("nothing; false\n", "false", "", "I cannot tell.", "untrue", "sign in; true\nWait, no.", "2"):
            with self.subTest(answer=answer):
                self.answer(answer)
                self.assertIsNone(self.stop("Nothing needs you right now."))
        self.assertFalse((self.state / "status-question.log").exists())

    def test_off_by_default_and_off_when_empty_or_invalid(self):
        for config in ("", '[hooks]\nask_judge = ""\n', "[hooks]\nask_judge = 1\n", '[hooks]\nask_judge = "--help"\n'):
            with self.subTest(config=config):
                self.config.write_text(config, encoding="utf-8")
                self.assertIsNone(self.stop(self.SIGN_IN[0]))
                self.assertEqual(self.stop("Should I publish it?"), "block")
        self.assertEqual(self.calls(), 0)

    def test_no_call_when_the_answer_is_already_known(self):
        self.assertEqual(self.stop("Should I publish it?"), "block")          # ends in a question mark
        self.assertIsNone(self.stop(self.SIGN_IN[0], stop_hook_active=True))  # already reminded this turn
        self.assertIsNone(self.stop(""))
        self.status(upcoming=[{"id": "t1", "what": "Sign in", "due": "2026-12-11"}])
        self.assertIsNone(self.stop(self.SIGN_IN[0]))                         # recorded this turn
        with mock.patch.object(hooks.os, "getppid", return_value=4000):
            self.register(4000, entrypoint="sdk-cli")
            self.assertIsNone(self.stop(self.SIGN_IN[2]))                     # a headless run has nobody to ask
        self.assertEqual(self.calls(), 0)

    def test_the_judge_sees_only_the_end_of_the_reply(self):
        self.stop("A private first paragraph.\n\nTwo things wait on you:\n\n- the venue\n- the cover\n\n🤖 Review Bot")
        self.assertEqual((self.judge / "input").read_text(),
                         "Paragraph:\nTwo things wait on you:\n- the venue\n- the cover")
        self.stop("A private paragraph.\n\n- the venue is booked\n- please pick a cover")
        self.assertEqual((self.judge / "input").read_text(),
                         "Paragraph:\n- the venue is booked\n- please pick a cover")
        self.stop("x" * 5000 + " please choose.")
        self.assertEqual(len((self.judge / "input").read_text()), len("Paragraph:\n") + hooks.JUDGE_MAX_CHARS)

    def test_a_slow_judge_does_not_undo_a_newer_board(self):
        self.status()
        self.assertIsNone(self.stop("Done.", stop_hook_active=True))

        def slow(paragraph, model, deadline):
            self.status(questions=[{"id": "q1", "q": "Which venue?"}])
            self.assertIsNone(self.stop("Done.", stop_hook_active=True))   # a later Stop finishes first
            return True

        with mock.patch.object(hooks, "_judge", side_effect=slow):
            self.assertEqual(self.stop(self.SIGN_IN[0]), "block")
        self.assertEqual(self.stop("Should I publish it?"), "block")

    def test_a_restarted_answer_is_read_from_its_last_line(self):
        self.answer("The user must act, so true.\n\nWait, one line only:\nsign in to the console; true")
        self.assertEqual(self.stop(self.SIGN_IN[0]), "block")
        self.answer("sign in; true\n\nWait, this is optional:\nnothing; false")
        self.assertIsNone(self.stop(self.SIGN_IN[1]))

    def test_a_failed_judge_leaves_the_question_mark_check(self):
        failures = (FileNotFoundError(), subprocess.TimeoutExpired("claude", 1),
                    subprocess.CompletedProcess([], 1, "sign in; true", ""))
        for failure in failures:
            effect = {"return_value": failure} if isinstance(failure, subprocess.CompletedProcess) \
                else {"side_effect": failure}
            with self.subTest(failure=failure), mock.patch.object(hooks, "_calling_record", return_value=None), \
                    mock.patch.object(hooks.subprocess, "run", **effect):
                self.assertIsNone(self.stop(self.SIGN_IN[0]))
                self.assertEqual(self.stop("Should I publish it?"), "block")

    def board(self, *questions, upcoming=()):
        """A board recorded in an earlier turn, already seen at that turn's Stop."""
        self.status(questions=[{"id": "q%d" % n, "q": q} for n, q in enumerate(questions, 1)], upcoming=list(upcoming))
        self.assertIsNone(self.stop("Done.", stop_hook_active=True))

    def test_an_ask_already_on_the_board_is_silent(self):
        self.board("Which venue?", upcoming=[{"id": "t1", "what": "Sign in to the store console", "due": "2026-12-11"}])
        self.answer("sign in to the console; 2", "board-")
        for final in (self.SIGN_IN[0], "The console is still signed out. Can you sign in there today?"):
            with self.subTest(final=final):
                self.assertIsNone(self.stop(final))
        self.assertEqual((self.judge / "board-input").read_text(),
                         "Items:\n1. Which venue?\n2. Sign in to the store console\n\nMessage:\n"
                         "The console is still signed out. Can you sign in there today?")
        self.assertFalse((self.state / "status-question.log").exists())

    def test_a_new_ask_beside_unrelated_items_is_caught(self):
        self.board("Which venue?")
        self.assertEqual(self.stop(self.SIGN_IN[0]), "block")
        self.assertEqual(self.stop("Should I publish it?"), "block")
        triggers = [line.split("\t")[3] for line in (self.state / "status-question.log").read_text().splitlines()]
        self.assertEqual(triggers, ["judge", "question-mark"])

    def test_an_unclear_board_answer_still_reminds(self):
        self.board("Which venue?")
        for answer in ("", "venue; none", "sign in; 7", "sign in; -1", "sign in; true", "sign in; 1\n\nWait, no.",
                       "Item 1 covers it.",
                       "do it by 10:01"):
            with self.subTest(answer=answer):
                self.answer(answer, "board-")
                self.assertEqual(self.stop("Should I publish it?"), "block")

    def test_a_covered_ask_is_checked_again_once_its_item_is_answered(self):
        self.board("Sign in to the store console?")
        self.answer("sign in; 1", "board-")
        self.assertIsNone(self.stop(self.SIGN_IN[1]))
        self.assertIsNone(self.stop(self.SIGN_IN[1]))
        self.assertEqual(self.calls("board-"), 1)   # the same words cost nothing while the item is open
        self.board("Which venue?")
        self.answer("sign in; 0", "board-")
        self.assertEqual(self.stop(self.SIGN_IN[1]), "block")

    def test_a_slow_board_check_does_not_silence_a_newer_board(self):
        slow = """#!/bin/sh
case "$*" in
  *"open items already"*)
    if [ -f "$JUDGE_FOLDER/hold" ]; then
      touch "$JUDGE_FOLDER/board-started"
      while [ ! -f "$JUDGE_FOLDER/release" ]; do sleep 0.02; done
    fi
    cat "$JUDGE_FOLDER/board-answer"
    ;;
  *)
    cat "$JUDGE_FOLDER/answer"
    ;;
esac
"""
        slow_bin = self.root / "slow-bin"
        slow_bin.mkdir()
        shared_executables.link(slow_bin, "claude", "slow-ask-judge", slow)
        self.board("Sign in to the store console?")
        self.answer("sign in; 1", "board-")
        (self.judge / "hold").touch()
        event = dict(self.stop_event, last_assistant_message=self.SIGN_IN[1])
        env = dict(os.environ, PATH=str(slow_bin) + os.pathsep + os.environ["PATH"])
        with subprocess.Popen([sys.executable, "-P", "-m", "fleetwatch", "hook", "status-question"],
                              cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, env=env) as first:
            try:
                first.stdin.write(json.dumps(event))
                first.stdin.close()
                deadline = time.monotonic() + 5
                while not (self.judge / "board-started").exists():
                    self.assertLess(time.monotonic(), deadline, "first Stop never reached the board check")
                    time.sleep(0.02)
                # Answer the open item and finish a second Stop before the first model call returns.
                (self.judge / "hold").unlink()
                self.status(questions=[])
                self.assertIsNone(self.stop("Done.", stop_hook_active=True))
                (self.judge / "release").touch()
                out = first.stdout.read()
                err = first.stderr.read()
                self.assertEqual((first.wait(timeout=5), out, err), (0, "", ""))
            finally:
                if first.poll() is None:
                    first.kill()
                    first.wait(timeout=5)
        self.answer("sign in; 0", "board-")
        self.assertEqual(self.stop(self.SIGN_IN[1]), "block")

    def test_plain_string_board_questions_are_checked_and_tracked(self):
        self.status(questions=["Sign in to the store console?"])
        self.assertIsNone(self.stop("Done.", stop_hook_active=True))
        self.answer("sign in; 1", "board-")
        self.assertIsNone(self.stop(self.SIGN_IN[1]))
        self.assertEqual(self.calls("board-"), 1)
        self.assertIn("1. Sign in to the store console?", (self.judge / "board-input").read_text())
        self.assertIsNone(self.stop(self.SIGN_IN[1]))
        self.assertEqual(self.calls("board-"), 1)
        self.status(questions=[])
        self.answer("sign in; 0", "board-")
        self.assertEqual(self.stop(self.SIGN_IN[1]), "block")

    def test_trailing_words_after_a_verdict_are_rejected(self):
        for answer in ("true, unless you already did", "sign in; true or false"):
            with self.subTest(judge_answer=answer):
                self.answer(answer)
                self.assertIsNone(self.stop("Nothing needs you right now."))
        self.board("Which venue?")
        for answer in ("1. Which venue?", "sign in; 1 or maybe 0"):
            with self.subTest(board_answer=answer):
                self.answer(answer, "board-")
                self.assertEqual(self.stop("Should I publish it?"), "block")

    def test_finished_and_empty_items_are_not_offered_to_the_board_check(self):
        self.board("", upcoming=[{"id": "t1", "what": "Sign in", "done_at": "2026-12-10T09:00:00Z"},
                                 {"id": "t2", "what": "Pay the bill", "done": True}, {"id": "t3", "what": 7}, 5])
        self.answer("sign in; 1", "board-")
        self.assertEqual(self.stop(self.SIGN_IN[0]), "block")
        self.assertEqual(self.calls("board-"), 0)

    def test_a_covered_ask_is_checked_again_once_its_to_do_is_marked_done(self):
        todo = {"id": "t1", "what": "Sign in to the store console"}
        self.board("Which venue?", upcoming=[todo])
        self.answer("sign in; 2", "board-")
        self.assertIsNone(self.stop(self.SIGN_IN[1]))
        self.status(questions=[{"id": "q1", "q": "Which venue?"}],
                    upcoming=[{**todo, "done_at": "2026-12-10T09:00:00Z"}])
        self.answer("sign in; 0", "board-")
        self.assertEqual(self.stop(self.SIGN_IN[1]), "block")

    def test_a_to_do_the_dashboard_skips_is_not_offered_to_the_board_check(self):
        self.board(upcoming=[{"id": "t1", "what": "Sign in", "due": "tomorrow"}, "Sign in"])
        self.answer("sign in; 1", "board-")
        self.assertEqual(self.stop(self.SIGN_IN[0]), "block")
        self.assertEqual(self.calls("board-"), 0)

    def test_a_to_do_marked_done_local_only_is_not_offered_to_the_board_check(self):
        for todo, key in (({"id": "t1", "what": "Sign in"}, "name:Example Widget:t1"),
                          ({"what": "Sign in"}, data.item_key(SID, data.parse_upcoming_item({"what": "Sign in"})))):
            with self.subTest(key=key):
                self.local_holds({key: {"done": True}})
                self.board("", upcoming=[todo])
                self.answer("sign in; 1", "board-")
                self.assertEqual(self.stop(self.SIGN_IN[0]), "block")
                self.assertEqual(self.calls("board-"), 0)
                self.status(upcoming=[])
                self.stop("Done.")

    def test_a_snoozed_to_do_is_still_offered_to_the_board_check(self):
        self.local_holds({"name:Example Widget:t1": {"until": 4102444800}})
        self.board("", upcoming=[{"id": "t1", "what": "Sign in"}])
        self.answer("sign in; 1", "board-")
        self.assertIsNone(self.stop(self.SIGN_IN[0]))
        self.assertEqual(self.calls("board-"), 1)

    def test_a_covered_ask_does_not_settle_a_session_on_a_timer(self):
        self.status(cadence_min=30, questions=[{"id": "q1", "q": "Sign in to the store console?"}])
        self.assertIsNone(self.stop("Done.", stop_hook_active=True))
        self.answer("sign in; 1", "board-")
        self.assertIsNone(self.stop(self.SIGN_IN[1]))
        self.record(entry("user", "Check for news."), entry("assistant", [tool("fleetwatch write-status")]))
        self.assertIsNone(self.stop("Done.", stop_hook_active=True))
        self.answer("publish it; 0", "board-")
        self.assertEqual(self.stop("Should I publish it?"), "block")

    def test_both_calls_share_one_time_limit(self):
        self.board("Which venue?")
        limits = []

        def run(command, **kwargs):
            limits.append(kwargs["timeout"])
            clock[0] += 3
            return subprocess.CompletedProcess(command, 0, "sign in; true" if len(limits) == 1 else "sign in; 0", "")

        clock = [1000.0]
        with mock.patch.object(hooks.subprocess, "run", side_effect=run), \
                mock.patch.object(hooks.time, "monotonic", side_effect=lambda: clock[0]):
            self.assertEqual(self.stop(self.SIGN_IN[0]), "block")
        self.assertEqual(limits, [hooks.JUDGE_TIMEOUT_S, hooks.JUDGE_TIMEOUT_S - 3])

    def test_the_board_check_sends_one_line_per_item_on_stdin_only(self):
        self.board("Which venue?\n2. Sign in to the store console")
        self.assertEqual(self.stop("Bluebird " * 300 + "ready. Should I publish it?"), "block")
        sent = (self.judge / "board-input").read_text()
        listed, message = sent.split("\n\nMessage:\n")
        self.assertEqual(listed, "Items:\n1. Which venue? 2. Sign in to the store console")
        self.assertEqual(len(message), hooks.JUDGE_MAX_CHARS)
        args = (self.judge / "board-args").read_text()
        self.assertNotIn("Which venue", args)
        self.assertNotIn("Bluebird", args)

    def test_a_long_board_is_cut_to_size(self):
        self.board(*("Item %d " % n + "x" * 500 for n in range(hooks.BOARD_MAX_ITEMS + 5)))
        self.stop("Should I publish it?")
        lines = (self.judge / "board-input").read_text().split("\n\nMessage:")[0].splitlines()[1:]
        self.assertEqual(len(lines), hooks.BOARD_MAX_ITEMS)
        self.assertIn("Item %d " % (hooks.BOARD_MAX_ITEMS + 4), lines[-1])
        self.assertLessEqual(max(map(len, lines)), hooks.BOARD_ITEM_CHARS + 4)

    def test_no_board_check_without_a_judge_model(self):
        self.config.write_text("", encoding="utf-8")
        self.board("Which venue?")
        self.assertEqual(self.stop("Should I publish it?"), "block")
        self.assertEqual(self.calls("board-"), 0)

    def test_a_judge_that_used_up_the_time_leaves_the_reminder(self):
        self.board("Sign in to the store console?")
        self.answer("sign in; 1", "board-")
        with mock.patch.object(hooks, "JUDGE_TIMEOUT_S", 0):
            self.assertEqual(self.stop("Can you sign in there today?"), "block")
        self.assertEqual(self.calls("board-"), 0)

    def test_the_judge_finishes_inside_the_wired_timeout(self):
        out = io.StringIO()
        hooks.run(["--list"], io.StringIO(), out)
        wired = json.loads(out.getvalue())["hooks"]["Stop"][0]["hooks"][0]["timeout"]
        self.assertLessEqual(hooks.JUDGE_TIMEOUT_S, wired - 3)


class TurnContext(HookCase):
    def setUp(self):
        super().setUp()
        self.register(4000)
        self.enterContext(mock.patch.object(hooks.os, "getppid", return_value=3000))
        self.enterContext(mock.patch.object(data, "kernel_ppid", side_effect={3000: 4000, 4000: 1}.get))
        self.enterContext(mock.patch.object(hooks.time, "time", return_value=NOW))

    def prompt(self, **fields):
        response = self.invoke("turn-context", dict(self.prompt_event, **fields))
        if response is None:
            return None
        output = response["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "UserPromptSubmit")
        self.assertEqual(len(output["additionalContext"].splitlines()), 1)
        return output["additionalContext"]

    def test_no_status_notice_once_per_registered_session(self):
        self.assertEqual(self.prompt(),
                         'fleetwatch: this session has no status yet. Write one with fleetwatch status working-on '
                         '"..."; questions for the user go in with fleetwatch status question add.')
        self.assertIsNone(self.prompt())
        self.register(4000, "another-session")
        self.assertIn("this session has no status yet", self.prompt(session_id="another-session"))
        self.assertIsNone(self.prompt(session_id="another-session"))

    def test_status_appearing_after_the_notice_is_reported(self):
        self.assertIn("this session has no status yet", self.prompt())
        self.status()
        self.assertEqual(self.prompt(), "fleetwatch: status written 11 min ago")

    def test_reminder_uses_one_cadence_and_requires_strictly_older(self):
        for cadence, suffix in ((11, ""), (10.5, " (expected every 10.5 min; overdue)"),
                                (0, ""), (-5, ""), (True, ""), ("10", "")):
            with self.subTest(cadence=cadence):
                self.status(cadence_min=cadence)
                self.assertEqual(self.prompt(), "fleetwatch: status written 11 min ago" + suffix)

    def test_full_context_counts_questions_and_only_shows_oldest_overdue_text(self):
        oldest = "Proofread\nthe illustrated chapter and verify the captions for every diagram"
        self.status(cadence_min=10, questions=["Pick a date?", {"id": "q1", "q": "Use the new cover?"}],
                    upcoming=[{"what": "Send the revised draft", "due": "2026-12-10T11:00:00Z"},
                              {"what": oldest, "due": "2026-12-08"},
                              {"what": "Send tomorrow", "due": "2026-12-11"},
                              {"what": "Review due today", "due": "2026-12-10"},
                              {"what": "Review at noon", "due": "2026-12-10T12:00:00Z"},
                              {"what": "An undated item"},
                              {"what": "A done flag item", "due": "2026-12-01", "done": True},
                              {"what": "A completed item", "due": "2026-12-01", "done_at": "2026-12-02"},
                              {"what": "A snoozed item", "due": "2026-12-01", "snoozed_until": "2026-12-11"}])
        self.assertEqual(self.prompt(),
                         "fleetwatch: status written 11 min ago (expected every 10 min; overdue) · "
                         "2 open questions on the board: answer one in the same turn the user replies "
                         '(fleetwatch status question answer ID) · 2 to-dos overdue, the oldest: "%s"'
                         % oldest.replace("\n", " ")[:60])

    def test_singular_counts_and_renamed_file_follow_id(self):
        self.status("previous-name", questions=["A question?"], upcoming=[{"what": "Publish", "due": "2026-12-08"}])
        self.status(sessionId="unrelated-session", questions=["Do not show me?"], cadence_min=1)
        self.assertEqual(self.prompt(),
                         "fleetwatch: status written 11 min ago · "
                         "1 open question on the board: answer one in the same turn the user replies "
                         '(fleetwatch status question answer ID) · 1 to-do overdue, the oldest: "Publish"')

    def test_overdue_leaves_out_local_only_done_and_snoozed_to_dos(self):
        self.local_holds({"name:Example Widget:t1": {"done": True},
                          "name:Example Widget:t2": {"until": 4102444800}})
        self.status(upcoming=[{"id": "t1", "what": "Finished", "due": "2026-12-01"},
                              {"id": "t2", "what": "Snoozed", "due": "2026-12-02"}])
        self.assertEqual(self.prompt(), "fleetwatch: status written 11 min ago")

    def test_two_files_for_one_session_read_the_one_the_dashboard_shows(self):
        # The older file sorts first by name, or carries the session's current name.
        for older, newer in (("a-previous", "b-previous"), ("example-widget", "previous-name")):
            with self.subTest(older=older):
                for path in (self.root / "status").glob("*.json"):
                    path.unlink()
                self.status(older, updated="2026-12-10T09:00:00Z", questions=["Old?", "Older?"])
                self.status(newer, questions=["New?"])
                shown = data.read_status_files(str(self.root / "status"), [])
                self.assertEqual([doc["questions"] for doc in shown], [["New?"]])
                self.assertIn("status written 11 min ago · 1 open question", self.prompt())

    def test_event_id_cannot_select_a_different_session(self):
        self.status("another-session", sessionId="another-session")
        self.assertIsNone(self.prompt(session_id="another-session"))
        self.assertFalse(self.state.exists())

    def test_prompt_requires_an_explicit_nonempty_session_id(self):
        self.status(upcoming=[{"what": "Publish", "due": "2026-12-08"}])
        event = self.prompt_event.copy()
        del event["session_id"]
        self.assertIsNone(self.invoke("turn-context", event))
        self.assertIsNone(self.prompt(session_id=""))
        self.assertFalse(self.state.exists())

    def test_helper_sessions_do_not_get_prompt_context(self):
        for name, entrypoint in (("wt-example", "cli"), ("Draft review", "sdk-cli"), ("Draft review", "sdk-py")):
            with self.subTest(name=name, entrypoint=entrypoint):
                self.register(4000, name=name, entrypoint=entrypoint)
                self.assertIsNone(self.prompt())
                self.assertFalse(self.state.exists())

    def test_malformed_upcoming_entries_do_not_hide_other_context(self):
        valid = {"what": "Publish", "due": "2026-12-08"}
        first = "fleetwatch: status written 11 min ago"
        overdue = ' · 1 to-do overdue, the oldest: "Publish"'
        for upcoming, expected in (([42, valid], first + overdue),
                                   ([{"due": "2026-12-08"}, valid], first + overdue),
                                   ([{"what": "Typo", "due": "soon"}, valid], first + overdue),
                                   ({"what": "Publish", "due": "2026-12-08"}, first),
                                   (42, first),
                                   ("not a list", first),
                                   (True, first)):
            with self.subTest(upcoming=upcoming):
                self.status(upcoming=upcoming)
                self.assertEqual(self.prompt(), expected)

    def test_turn_context_prunes_expired_and_excess_markers(self):
        markers = self.state / "turn-context"
        markers.mkdir(parents=True)
        expired = markers / "expired-marker"
        expired.touch()
        os.utime(expired, (NOW - hooks.MARKER_MAX_AGE_S - 60, NOW - hooks.MARKER_MAX_AGE_S - 60))
        older = markers / "older-marker"
        older.touch()
        os.utime(older, (NOW - 120, NOW - 120))
        newer = markers / "newer-marker"
        newer.touch()
        os.utime(newer, (NOW - 30, NOW - 30))
        with mock.patch.object(hooks, "MARKER_MAX_COUNT", 2):
            self.assertIn("this session has no status yet", self.prompt())
        self.assertFalse(expired.exists())
        self.assertFalse(older.exists())
        self.assertTrue(newer.exists())
        self.assertEqual(len(list(markers.iterdir())), 2)

    def test_missing_ancestry_malformed_status_and_disabled_hook_are_silent(self):
        with mock.patch.object(hooks.os, "getppid", return_value=1):
            self.assertIsNone(self.prompt())
        (self.root / "status/example-widget.json").write_bytes(b"{")
        self.assertIsNone(self.prompt())
        self.config.write_text("[hooks]\nturn_context = false\n", encoding="utf-8")
        with mock.patch.object(data, "kernel_ppid", side_effect=AssertionError) as accessed:
            self.assertIsNone(self.prompt())
        accessed.assert_not_called()
        self.assertFalse(self.state.exists())


class Command(HookCase):
    def test_missing_or_unknown_hook_is_silent(self):
        for args in ((), ("unknown-hook",)):
            with self.subTest(args=args):
                result = self.cli("hook", *args)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_hook_help_and_other_cli_argument_errors_keep_their_behavior(self):
        result = self.cli("hook", "--help")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertIn("usage: fleetwatch hook", result.stdout)
        self.assertEqual(self.cli("--unknown-option").returncode, 2)

    def test_list_is_a_copyable_settings_snippet_with_every_event(self):
        result = self.cli("hook", "--list")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(json.loads(result.stdout), {
            "hooks": {
                "Stop": [{"hooks": [{"type": "command", "command": "fleetwatch hook status-question",
                                     "timeout": 10}]}],
                "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "fleetwatch hook turn-context",
                                                 "timeout": 10}]}],
                "PostToolUse": [{"matcher": "Bash", "hooks": [
                    {"type": "command", "command": "fleetwatch hook design-review", "timeout": 330,
                     "if": "Bash(gh pr create*)", "asyncRewake": True}]}],
            },
        })
        self.assertFalse(self.state.exists())

    def test_prompt_finds_real_process_parent_and_remembers_previous_process(self):
        self.register(os.getpid())
        first = self.cli("hook", "turn-context", event=self.prompt_event)
        self.assertEqual((first.returncode, first.stderr), (0, ""))
        self.assertIn("this session has no status yet", json.loads(first.stdout)["hookSpecificOutput"]["additionalContext"])
        second = self.cli("hook", "turn-context", event=self.prompt_event)
        self.assertEqual((second.returncode, second.stdout, second.stderr), (0, "", ""))

    def test_hook_dispatch_does_not_run_startup_migration(self):
        from fleetwatch import __main__ as cli
        with mock.patch.object(cli.migrate, "migrate_defaults") as migrate, mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(cli.main(["hook", "--list"]), 0)
        migrate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
