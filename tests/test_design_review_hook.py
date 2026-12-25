"""The design-review hook against real git repositories, with GitHub's and the model's answers stubbed."""
import json
import os
import shutil
import subprocess
import unittest
from unittest import mock

from fleetwatch import dependencies, design_review, design_review_hook, settings, watches
from tests import shared_executables
from tests.test_hooks import HookCase

NOTE = {"kind": "copied logic", "file": "report.py", "where": "title", "problem": "It repeats\nlabel().",
        "instead": "Call label().", "when": "now"}
URL = "https://github.com/example-org/widget/pull/8"


def git(folder, *args):
    return subprocess.run(["git", "-C", str(folder), "-c", "user.name=alex", "-c", "user.email=alex@example.com", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def commit(folder, name, text):
    (folder / name).parent.mkdir(exist_ok=True)
    (folder / name).write_text(text)
    git(folder, "add", ".")
    git(folder, "commit", "-qm", name)
    return git(folder, "rev-parse", "HEAD")


class DesignReviewHook(HookCase):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "widget"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        self.base = commit(self.repo, "a.py", "a = 1\n")
        self.tree = self.root / "tree"
        git(self.repo, "worktree", "add", "-q", "-b", "report", str(self.tree))
        self.first = commit(self.tree, "report.py", "b = 2\n")
        self.head = commit(self.tree, "lib/second.py", "c = 3\n")
        self.ask = self.enterContext(mock.patch.object(design_review, "ask", return_value=([NOTE], {})))
        self.get = self.enterContext(mock.patch.object(watches.Gh, "get"))
        self.pull()
        self.configure(self.repo)

    def pull(self, head=None, base=None, ref="main"):
        self.get.return_value = {"head": {"sha": head or self.head}, "base": {"sha": base or self.base, "ref": ref}}

    def configure(self, *repos, extra=""):
        self.config.write_text("[design_review]\nrepos = %s\n%s" % (json.dumps([str(r) for r in repos]), extra))

    def event(self, **pr):
        return {"tool_name": "Bash", "tool_input": {"command": "gh pr create --fill"}, "session_id": "s-1",
                "cwd": str(self.root), "tool_response": {
                    "stdout": URL, "gitOperation": {"pr": dict({"number": 8, "url": URL, "action": "created"}, **pr)}}}

    def answer(self, **pr):
        return design_review_hook.answer(self.event(**pr))

    def log(self):
        path = self.state / "design-review.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def sent(self):
        """The folder the model reads and the changes it is given."""
        return self.ask.call_args.args[0], self.ask.call_args.args[1]

    def test_a_new_pull_request_in_a_listed_repository_returns_the_notes(self):
        text = self.answer()
        self.assertIn("design review of example-org/widget#8, by the opus model", text)
        self.assertIn("1. [copied logic] report.py, title: It repeats label(). Instead: Call label().", text)
        self.get.assert_called_once_with("repos/example-org/widget/pulls/8")
        folder, material = self.sent()
        self.assertTrue(os.path.samefile(folder, self.tree))
        self.assertIn("+b = 2", material)
        self.assertIn("+c = 3", material)
        self.assertEqual((self.log()[0]["head"], self.log()[0]["notes"]), (self.head, [NOTE]))

    def test_a_stacked_pull_request_is_read_against_its_own_base(self):
        self.pull(base=self.first, ref="report-1")
        self.answer()
        self.assertNotIn("report.py", self.sent()[1])
        self.assertIn("+c = 3", self.sent()[1])

    def test_a_base_commit_not_fetched_yet_falls_back_to_the_known_remote_branch(self):
        self.pull(base="0" * 40)
        self.assertIsNone(self.answer())
        self.assertIn("main has not been fetched", self.log()[0]["error"])
        git(self.repo, "update-ref", "refs/remotes/origin/main", self.base)
        self.assertIsNotNone(self.answer())

    def test_a_listed_subfolder_still_reads_the_whole_change(self):
        self.configure(self.tree / "lib")
        self.answer()
        self.assertTrue(os.path.samefile(self.sent()[0], self.tree))
        self.assertIn("+b = 2", self.sent()[1])

    def test_a_file_named_like_a_git_pattern_is_only_itself(self):
        self.pull(head=commit(self.tree, ":(exclude)foo", "d = 4\n"), base=self.head)
        self.answer()
        self.assertEqual(self.sent()[1].count("diff --git"), 1)

    def test_only_a_pull_request_that_was_created_is_reviewed(self):
        for event in (self.event(action="edited"), self.event(url=None), self.event(url="https://example.com/x/pull/1"),
                      dict(self.event(), tool_response={"stdout": URL}), dict(self.event(), tool_response="text"), {}):
            with self.subTest(event=event.get("tool_response")):
                self.assertIsNone(design_review_hook.answer(event))
        self.get.assert_not_called()
        self.ask.assert_not_called()
        self.assertEqual(self.log(), [])

    def test_off_until_the_repository_is_listed(self):
        other = self.root / "other"
        other.mkdir()
        git(other, "init", "-q", "-b", "main")
        self.configure(other)
        self.assertIsNone(self.answer())
        self.config.unlink()
        self.get.reset_mock()
        self.assertIsNone(self.answer())
        self.get.assert_not_called()
        self.ask.assert_not_called()
        self.assertEqual(self.log(), [])

    def test_a_listed_repository_that_is_gone_does_not_hide_the_others(self):
        self.configure(self.root / "gone", self.repo)
        self.assertIsNotNone(self.answer())

    def test_what_could_not_be_reviewed_is_logged_and_silent(self):
        self.pull(head=self.first)
        self.assertIsNone(self.answer())
        self.pull()
        self.ask.side_effect = design_review.ReviewError("the model gave no usable answer: TimeoutExpired")
        self.assertIsNone(self.answer())
        self.get.side_effect = watches.GhError("gh not logged in")
        self.assertIsNone(self.answer())
        for entry, reason in zip(self.log(), ("no worktree", "TimeoutExpired", "not logged in"), strict=True):
            self.assertIn(reason, entry["error"])

    def test_nothing_to_raise_is_silent_and_logged(self):
        self.ask.return_value = ([dict(NOTE, when="later")], {})
        self.assertIsNone(self.answer())
        self.assertEqual(len(self.log()[0]["later"]), 1)

    def test_a_long_note_stays_under_claude_codes_limit(self):
        long = dict.fromkeys(("kind", "file", "where", "problem", "instead"), "word " * 1000)
        self.assertLess(len(design_review_hook.message([long] * 3, "example-org/widget#8", "opus")), 10000)

    def test_the_command_exits_2_only_with_notes(self):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        shared_executables.link(bin_dir, "claude", "design-review-fake-claude",
                                '#!/bin/sh\ncat > /dev/null\nprintf %s "$FAKE_ANSWER"\n')
        shared_executables.link(bin_dir, "gh", "design-review-fake-gh", '#!/bin/sh\nprintf %s "$FAKE_PULL"\n')
        for notes, code in (([NOTE], 2), ([], 0)):
            with mock.patch.dict("os.environ", PATH="%s:/usr/bin:/bin" % bin_dir, FLEETWATCH_GH_CMD="gh",
                                 FAKE_PULL=json.dumps(self.get.return_value),
                                 FAKE_ANSWER=json.dumps({"structured_output": {"notes": notes}})):
                result = self.cli("hook", "design-review", event=self.event(), timeout=30)
            self.assertEqual((result.returncode, result.stderr, bool(result.stdout)), (code, "", bool(notes)))

    def test_settings(self):
        self.configure("~/code/widget", extra='model = "sonnet"')
        self.assertEqual(settings.design_review(),
                         {"model": "sonnet", "repos": [os.path.expanduser("~/code/widget")]})
        for body in ('design_review = 1', '[design_review]\nmodel = "-x"', '[design_review]\nrepos = ["."]',
                     '[design_review]\nrepos = [""]', '[design_review]\nrepos = "/a"', '[design_review]\nrepos = [1]'):
            with self.subTest(body=body):
                self.config.write_text(body, encoding="utf-8")
                with self.assertRaises(settings.SettingsError):
                    settings.design_review()

    def test_doctor(self):
        def rows():
            found = dependencies.agent_hook_checks(None, cwd=self.root)
            return {r.check: r for r in found if "design" in r.check}

        claude = self.root / "home/.claude"
        claude.mkdir()
        (claude / "settings.json").write_text(json.dumps({"enabledPlugins": {dependencies.CLAUDE_PLUGIN_ID: True}}))
        which = self.enterContext(mock.patch.object(dependencies.shutil, "which", return_value="/bin/x"))
        self.assertEqual({r.status for r in rows().values()}, {dependencies.OK})
        self.assertEqual(len(rows()), 2)
        which.side_effect = lambda program: None if program == "gh" else "/bin/x"
        self.assertIn("gh is not on PATH", rows()["design review"].detail)
        which.side_effect = None
        shutil.rmtree(self.repo)
        self.assertIn("no such folder", rows()["design review"].detail)
        self.config.write_text('[design_review]\nmodel = 3', encoding="utf-8")
        self.assertEqual(rows()["design review"].status, dependencies.WARN)
        self.config.unlink()
        self.assertEqual(rows(), {})
        (claude / "settings.json").write_text('{"disableAllHooks": true}')
        self.assertEqual(rows(), {})


if __name__ == "__main__":
    unittest.main()
