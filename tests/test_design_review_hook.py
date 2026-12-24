"""The design-review hook against real git repositories, with the model's answer stubbed."""
import json
import shutil
import subprocess
import unittest
from unittest import mock

from fleetwatch import dependencies, design_review, design_review_hook, settings
from tests import shared_executables
from tests.test_hooks import HookCase

NOTE = {"kind": "copied logic", "file": "report.py", "where": "title", "problem": "It repeats\nlabel().",
        "instead": "Call label().", "when": "now"}


def git(folder, *args):
    subprocess.run(["git", "-C", str(folder), "-c", "user.name=alex", "-c", "user.email=alex@example.com", *args],
                   check=True, capture_output=True)


class DesignReviewHook(HookCase):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "widget"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "a.py").write_text("a = 1\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "base")
        self.tree = self.root / "tree"
        git(self.repo, "worktree", "add", "-q", "-b", "report", str(self.tree))
        (self.tree / "report.py").write_text("b = 2\n")
        git(self.tree, "add", ".")
        git(self.tree, "commit", "-qm", "report")
        self.ask = self.enterContext(mock.patch.object(design_review, "ask", return_value=([NOTE], {})))
        self.configure()

    def configure(self, extra="", repo=None, base="main"):
        self.config.write_text('[design_review]\n%s\n[design_review.repos]\n"%s" = "%s"\n'
                               % (extra, repo or self.repo, base), encoding="utf-8")

    def answer(self, command, cwd=None):
        return design_review_hook.answer({"tool_name": "Bash", "tool_input": {"command": command}, "session_id": "s-1",
                                          "cwd": str(cwd or self.tree)})

    def log(self):
        path = self.state / "design-review.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_a_new_pull_request_in_a_listed_repository_returns_the_notes(self):
        text = self.answer("gh pr create --title x --body y")
        self.assertIn("design review of report, by the opus model", text)
        self.assertIn("1. [copied logic] report.py, title: It repeats label(). Instead: Call label().", text)
        self.assertIn("report.py", self.ask.call_args.args[1])
        self.assertEqual((self.log()[0]["branch"], self.log()[0]["notes"]), ("report", [NOTE]))

    def test_the_checkout_is_found_from_the_command(self):
        for command, cwd in (("cd %s && git push && gh pr create --fill" % self.tree, self.root),
                             ("cd tree && gh pr create", self.root),
                             ("cd tree && gh pr create", self.tree),
                             ('cd "$TREE" && gh pr create', self.tree),
                             ("X=1 gh pr create --head report", self.repo),
                             ("gh pr create --head=alex:report", self.repo),
                             ("gh pr create -H report", self.repo)):
            with self.subTest(command=command, cwd=cwd.name):
                self.assertIn("design review of report", self.answer(command, cwd) or "")

    def test_other_commands_do_not_ask_the_model(self):
        for command in ("gh pr view 3", "gh pr create --help", "gh pr create --dry-run", "echo 'gh pr create'",
                        "git commit -m 'gh pr create'", "true"):
            with self.subTest(command=command):
                self.assertIsNone(self.answer(command))
        self.ask.assert_not_called()
        self.assertEqual(self.log(), [])

    def test_off_until_the_repository_is_listed(self):
        other = self.root / "other"
        other.mkdir()
        git(other, "init", "-q", "-b", "main")
        self.configure(repo=other)
        self.assertIsNone(self.answer("gh pr create"))
        self.config.unlink()
        self.assertIsNone(self.answer("gh pr create"))
        self.ask.assert_not_called()

    def test_a_listed_repository_that_is_gone_does_not_hide_the_others(self):
        self.config.write_text('[design_review.repos]\n"%s" = "main"\n"%s" = "main"\n'
                               % (self.root / "gone", self.repo), encoding="utf-8")
        self.assertIsNotNone(self.answer("gh pr create"))

    def test_the_pushed_base_is_used_before_a_local_branch_of_the_same_name(self):
        git(self.repo, "update-ref", "refs/remotes/origin/main", "report")
        self.assertIsNone(self.answer("gh pr create"))
        self.assertEqual(self.log()[0]["files"], 0)

    def test_what_could_not_be_reviewed_is_logged_and_silent(self):
        self.assertIsNone(self.answer("gh pr create --head missing"))
        self.configure(base="gone")
        self.assertIsNone(self.answer("gh pr create"))
        self.configure()
        self.ask.side_effect = design_review.ReviewError("the model gave no usable answer: TimeoutExpired")
        self.assertIsNone(self.answer("gh pr create"))
        errors = [entry["error"] for entry in self.log()]
        self.assertEqual(len(errors), 3)
        self.assertIn("no worktree has the branch missing", errors[0])
        self.assertIn("no base branch gone", errors[1])
        self.assertIn("TimeoutExpired", errors[2])

    def test_nothing_to_raise_is_silent_and_logged(self):
        self.ask.return_value = ([dict(NOTE, when="later")], {})
        self.assertIsNone(self.answer("gh pr create"))
        self.assertEqual(len(self.log()[0]["later"]), 1)

    def test_model_and_command_settings(self):
        self.configure('model = "sonnet"\npr_command = "glab mr create"')
        self.assertIsNone(self.answer("gh pr create"))
        self.assertIn("by the sonnet model", self.answer("glab mr create --source-branch report", self.repo))
        self.assertEqual(self.ask.call_args.args[2], "sonnet")
        listed = json.loads(self.cli("hook", "--list").stdout)["hooks"]["PostToolUse"][0]
        self.assertEqual(listed["hooks"][0]["if"], "Bash(glab mr create*)")

    def test_a_long_note_stays_under_claude_codes_limit(self):
        long = dict.fromkeys(("kind", "file", "where", "problem", "instead"), "word " * 1000)
        self.assertLess(len(design_review_hook.message([long] * 3, "report", "opus")), 10000)

    def test_the_command_exits_2_only_with_notes(self):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        shared_executables.link(bin_dir, "claude", "design-review-fake-claude",
                                '#!/bin/sh\ncat > /dev/null\nprintf %s "$FAKE_ANSWER"\n')
        event = {"tool_input": {"command": "gh pr create"}, "cwd": str(self.tree)}
        for notes, code in (([NOTE], 2), ([], 0)):
            with mock.patch.dict("os.environ", PATH="%s:/usr/bin:/bin" % bin_dir,
                                 FAKE_ANSWER=json.dumps({"structured_output": {"notes": notes}})):
                result = self.cli("hook", "design-review", event=event, timeout=30)
            self.assertEqual((result.returncode, result.stderr, bool(result.stdout)), (code, "", bool(notes)))

    def test_invalid_settings_are_refused(self):
        for body in ('design_review = 1', '[design_review]\nmodel = "-x"', '[design_review]\npr_command = ""',
                     '[design_review]\nrepos = ["a"]', '[design_review.repos]\na = 1', '[design_review.repos]\na = "-x"'):
            with self.subTest(body=body):
                self.config.write_text(body, encoding="utf-8")
                with self.assertRaises(settings.SettingsError):
                    settings.design_review()

    def test_doctor_row(self):
        which = self.enterContext(mock.patch.object(dependencies.shutil, "which", return_value="/bin/claude"))
        on, row = dependencies._design_review_check()
        self.assertEqual((on, row.status), (True, dependencies.OK))
        which.return_value = None
        self.assertEqual(dependencies._design_review_check()[1].status, dependencies.WARN)
        which.return_value = "/bin/claude"
        shutil.rmtree(self.repo)
        self.assertIn("no such folder", dependencies._design_review_check()[1].detail)
        self.config.write_text('[design_review]\nmodel = 3', encoding="utf-8")
        self.assertEqual(dependencies._design_review_check()[1].status, dependencies.WARN)
        self.config.unlink()
        self.assertEqual(dependencies._design_review_check(), (False, None))


if __name__ == "__main__":
    unittest.main()
