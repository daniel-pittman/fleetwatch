"""Journey J11: turning a hook off and on, doctor's word for it, and a Stop event that races the
transcript (L4-09, L4-11, L4-12).

The user wires both hooks in Claude Code's settings, turns the Stop hook off in settings.toml and
trusts `doctor`, which must say "turned off". With the hook back on, a turn that ended on a question
after the session wrote its status must not be nagged, even when Claude Code sends the Stop event
before the transcript holds the status command, and a status write run as `python -m fleetwatch` or
`uvx fleetwatch` counts as a write.
"""
from datetime import datetime, timedelta, timezone
import json
import unittest

from tests.fixtures.messy import harness

NAME, SID = "Widget Release", harness.BBBB
QUESTION = "The release notes are drafted. Should I publish them to example.com now?"


def stamp(seconds_ago):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat().replace("+00:00", "Z")


class HooksJourney(unittest.TestCase):
    def setUp(self):
        self.h = harness.Home(self)
        (self.h.home / ".claude" / "settings.json").write_text(json.dumps({"hooks": {
            "Stop": [{"hooks": [{"type": "command", "command": "fleetwatch hook status-question"}]}],
            "UserPromptSubmit": [{"hooks": [{"type": "command",
                                             "command": "fleetwatch hook turn-context"}]}]}}))

    def settings(self, status_question):
        (self.h.config / "settings.toml").write_text(
            'timezone = "UTC"\n\n[hooks]\nstatus_question = %s\n' % ("true" if status_question else "false"))

    def doctor_row(self):
        result = self.h.cli("doctor")
        rows = [line for line in result.stdout.splitlines() if "status-question" in line]
        self.assertEqual(len(rows), 1, result.stdout + result.stderr)
        return rows[0]

    def transcript(self, tool_command=None):
        """One turn: the prompt, optionally a Bash call and its result, and the reply ending on a question."""
        lines = [{"type": "user", "timestamp": stamp(120), "sessionId": SID,
                  "message": {"role": "user", "content": "Draft the release notes for widget 2.0"}}]
        if tool_command is not None:
            lines += [{"type": "assistant", "timestamp": stamp(90), "sessionId": SID,
                       "message": {"role": "assistant", "content": [
                           {"type": "tool_use", "id": "toolu_01", "name": "Bash",
                            "input": {"command": tool_command}}]}},
                      {"type": "user", "timestamp": stamp(89), "sessionId": SID,
                       "message": {"role": "user", "content": [
                           {"type": "tool_result", "tool_use_id": "toolu_01", "content": "ok"}]}}]
        lines.append({"type": "assistant", "timestamp": stamp(60), "sessionId": SID,
                      "message": {"role": "assistant", "content": [{"type": "text", "text": QUESTION}]}})
        return self.h.transcript(SID, lines)

    def stop(self, transcript):
        event = {"session_id": SID, "transcript_path": str(transcript), "cwd": "/Users/alex/widget",
                 "hook_event_name": "Stop", "stop_hook_active": False, "last_assistant_message": QUESTION}
        result = self.h.as_session(NAME, SID, "hook", "status-question", payload=event)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_off_doctor_on(self):
        self.settings(status_question=False)
        row = self.doctor_row()
        self.assertIn("turned off", row)
        self.assertNotIn("wired", row)
        # Off means off: no reminder even for a turn with no status write.
        self.assertEqual(self.stop(self.transcript()), "")

        self.settings(status_question=True)
        row = self.doctor_row()
        self.assertIn("wired", row)
        self.assertNotIn("turned off", row)

    def test_a_status_write_the_transcript_does_not_show_yet(self):
        self.settings(status_question=True)
        # Control: the hook is live and reminds a turn that wrote nothing.
        self.assertIn('"decision": "block"', self.stop(self.transcript()))

        # The session wrote its status during the turn; the transcript does not show it yet.
        added = self.h.as_session(NAME, SID, "status", "question", "add", "Publish the release notes?")
        self.assertEqual(added.returncode, 0, added.stderr)
        self.assertEqual(self.stop(self.transcript()), "", "a status written this turn must not be nagged")

    def test_status_writes_through_a_python_or_uvx_wrapper_count(self):
        self.settings(status_question=True)
        for command in ('python -m fleetwatch status question add "Publish the notes?"',
                        'python3 -m fleetwatch status question add "Publish the notes?"',
                        'uvx fleetwatch status question add "Publish the notes?"',
                        'fleetwatch status question add "Publish the notes?"'):
            with self.subTest(command=command):
                self.assertEqual(self.stop(self.transcript(command)), "")


if __name__ == "__main__":
    unittest.main()
