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


ROOT = Path(__file__).resolve().parents[1]
SID = "example-session"
NOW = datetime.fromisoformat("2026-12-10T12:00:00+00:00").timestamp()


def entry(role, content, **metadata):
    return {"type": role, "message": {"role": role, "content": content}, **metadata}


def text(value):
    return {"type": "text", "text": value}


def tool(command):
    return {"type": "tool_use", "id": "tool-example", "name": "Bash", "input": {"command": command}}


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

    def cli(self, *args, event=None):
        return subprocess.run([sys.executable, "-P", "-m", "fleetwatch", *args],
                              cwd=self.root, input=json.dumps(event), capture_output=True, text=True, timeout=5)

    def register(self, pid, sid=SID, name="Example Widget"):
        path = self.root / "sessions" / f"{pid}.json"
        path.write_text(json.dumps({"pid": pid, "name": name, "sessionId": sid}), encoding="utf-8")

    def status(self, name="example-widget", **fields):
        doc = {"session": "Example Widget", "sessionId": SID, "updated": "2026-12-10T11:49:00Z", **fields}
        (self.root / "status" / f"{name}.json").write_text(json.dumps(doc), encoding="utf-8")


class StatusQuestion(HookCase):
    def stop(self, **fields):
        return self.invoke("status-question", dict(self.stop_event, **fields))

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
            stamp, sid, basename = line.split("\t")
            self.assertIsNotNone(datetime.fromisoformat(stamp).tzinfo)
            self.assertEqual((sid, basename), (SID, "example-widget"))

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
                        "cd /work/example-widget && fleetwatch persona  commit"):
            with self.subTest(command=command):
                self.record(entry("user", "Review the draft."),
                            entry("assistant", [tool(command)]),
                            entry("user", [{"type": "tool_result", "tool_use_id": "tool-example"},
                                           text("Tool result note.")]),
                            entry("user", "Metadata text.", isMeta=True),
                            entry("assistant", [text("Should I publish it?")]))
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

    def test_5000_entries_in_one_turn_finish_under_one_second(self):
        # The first prompt forces the scan over the whole turn, including an entry
        # bigger than the read chunk and a final line without a newline.
        progress = entry("progress", {"text": "Reviewing a fictional draft."})
        long_progress = entry("progress", {"text": "Résumé " * 12000})
        self.record(entry("user", "Review the draft."), *([progress] * 4997), long_progress,
                    entry("assistant", [text("Should I publish the résumé?")]), trailing_newline=False)
        start = time.perf_counter()
        result = self.cli("hook", "status-question", event=self.stop_event)
        elapsed = time.perf_counter() - start
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(json.loads(result.stdout)["decision"], "block")
        self.assertLess(elapsed, 1.0, f"5,000 entries took {elapsed:.3f} seconds")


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
        for cadence, suffix in ((11, ""), (10.5, " (expected every 10.5 min; overdue)")):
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

    def test_event_id_cannot_select_a_different_session(self):
        self.status("another-session", sessionId="another-session")
        self.assertIsNone(self.prompt(session_id="another-session"))
        self.assertFalse(self.state.exists())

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
    def test_list_is_a_copyable_settings_snippet_with_the_two_events(self):
        result = self.cli("hook", "--list")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(json.loads(result.stdout), {
            "hooks": {
                "Stop": [{"hooks": [{"type": "command", "command": "fleetwatch hook status-question",
                                     "timeout": 10}]}],
                "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "fleetwatch hook turn-context",
                                                 "timeout": 10}]}],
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
