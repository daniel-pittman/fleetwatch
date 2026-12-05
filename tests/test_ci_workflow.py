"""CI workflow checks: the macOS LibreOffice cask install retries once on a checksum mismatch,
then runs the leg without LibreOffice; the PATH check and the doc-format check honor that."""
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

import yaml

CI_WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml"
MACOS_CONVERTERS_STEP = "Install the document converters (macOS)"
BASH = shutil.which("bash")
PATH_CHECK_STEP = "Check the document converters are on PATH"
# Homebrew's own wording (ChecksumMismatchError in Library/Homebrew/exceptions.rb).
CHECKSUM_MSG = ("Error: SHA-256 mismatch\nExpected: deadbeef\n  Actual: cafebabe\n"
                "    File: /Users/alex/Library/Caches/Homebrew/downloads/x--LibreOffice.dmg")
FORBIDDEN_FLAGS = (
    "--no-quarantine",
    "--no-verify",
    "--skip-checksum",
    "--ignore-checksum",
    "--no-checksum",
    "--require-sha",
    "HOMEBREW_NO_VERIFY",
    "HOMEBREW_CASK_OPTS",
)


def load_step(name):
    doc = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    steps = doc["jobs"]["test"]["steps"]
    (step,) = [s for s in steps if s.get("name") == name]
    return step


def load_macos_converters_step():
    return load_step(MACOS_CONVERTERS_STEP)


class MacosCaskRetryTests(unittest.TestCase):
    def _run_step(self, cask_outcomes):
        """Run the workflow step script against a stand-in `brew` on PATH.

        `cask_outcomes` is a list of (exit_code, stderr_text) pairs for successive
        `brew install --cask libreoffice` calls.
        """
        step = load_macos_converters_step()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        bin_dir = root / "bin"
        cache_root = root / "cache"
        cache_dir = cache_root / "downloads"
        github_env = root / "github_env"
        bin_dir.mkdir()
        cache_dir.mkdir(parents=True)
        github_env.touch()
        cached_dmg = cache_dir / "deadbeef--LibreOffice_26.8.3_MacOS_aarch64.dmg"
        stale_dmg = cache_dir / "cafef00d--LibreOffice_26.8.2_MacOS_aarch64.dmg"
        other_dmg = cache_dir / "other--unrelated.dmg"
        decoy_dir = cache_dir / "dir--LibreOffice_decoy"
        outside_dmg = cache_root / "outside--LibreOffice_26.8.1.dmg"
        decoy_dir.mkdir()
        empty_decoy_dir = cache_dir / "empty--LibreOffice_decoy"
        empty_decoy_dir.mkdir()
        inner = decoy_dir / "inner.txt"
        for f, data in ((cached_dmg, b"corrupt download"), (stale_dmg, b"stale download"),
                        (other_dmg, b"keep me"), (inner, b"keep me too"),
                        (outside_dmg, b"outside the downloads folder")):
            f.write_bytes(data)
        self.survivors = [other_dmg, decoy_dir, empty_decoy_dir, inner, outside_dmg]
        self.stale_dmg = stale_dmg
        self.github_env = github_env
        calls_file = root / "calls.jsonl"
        state_file = root / "outcomes.json"
        state_file.write_text(json.dumps(list(cask_outcomes)), encoding="utf-8")

        fake_brew = bin_dir / "brew"
        fake_brew.write_text(textwrap.dedent(f"""\
            #!{sys.executable}
            import json, sys
            from pathlib import Path

            args = sys.argv[1:]
            calls_file = Path({str(calls_file)!r})
            state_file = Path({str(state_file)!r})
            cached_dmg = {str(cached_dmg)!r}
            cache_root = {str(cache_root)!r}
            with calls_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(args) + "\\n")

            if args == ["--cache"]:
                print(cache_root)
                sys.exit(0)
            if args == ["--cache", "--cask", "libreoffice"]:
                print(cached_dmg)
                sys.exit(0)
            if args[:2] == ["install", "pandoc"]:
                sys.exit(0)
            if len(args) >= 3 and args[0] == "install" and "--cask" in args and "libreoffice" in args:
                outcomes = json.loads(state_file.read_text(encoding="utf-8"))
                if not outcomes:
                    sys.stderr.write("unexpected extra retry\\n")
                    sys.exit(99)
                code, msg = outcomes.pop(0)
                state_file.write_text(json.dumps(outcomes), encoding="utf-8")
                if msg:
                    sys.stderr.write(msg + "\\n")
                sys.exit(code)
            sys.stderr.write(f"unexpected brew args: {{args!r}}\\n")
            sys.exit(2)
        """), encoding="utf-8")
        fake_brew.chmod(fake_brew.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        env = dict(os.environ)
        env.update({k: str(v) for k, v in (step.get("env") or {}).items()})
        env["GITHUB_ENV"] = str(github_env)
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
        proc = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
            env=env,
            capture_output=True,
            text=True,
        )
        calls = (
            [json.loads(ln) for ln in calls_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if calls_file.exists()
            else []
        )
        return proc, calls, cached_dmg, other_dmg

    def test_never_uses_no_quarantine_or_checksum_skip_options(self):
        step = load_macos_converters_step()
        run = step["run"]
        env_text = json.dumps(step.get("env") or {})
        combined = f"{run}\n{env_text}"
        for flag in FORBIDDEN_FLAGS:
            self.assertNotIn(flag, combined)
        self.assertIsNone(re.search(r"--(?:no|skip|ignore)-[\w-]*checksum", combined, re.IGNORECASE))
        self.assertIn("brew --cache --cask libreoffice", run)

    def test_checksum_mismatch_deletes_only_cached_file_and_retries_once(self):
        proc, calls, cached_dmg, other_dmg = self._run_step([
            (1, CHECKSUM_MSG),
            (0, ""),
        ])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(cached_dmg.exists())
        self.assertTrue(other_dmg.exists())
        cask_calls = [c for c in calls if c[:1] == ["install"] and "--cask" in c]
        self.assertEqual(cask_calls, [
            ["install", "--cask", "libreoffice"],
            ["install", "--cask", "libreoffice"],
        ])
        self.assertIn(["--cache", "--cask", "libreoffice"], calls)

    def test_sha256_mismatch_wording_deletes_only_cached_file_and_retries_once(self):
        proc, calls, cached_dmg, other_dmg = self._run_step([
            (1, "Error: SHA256 mismatch\nExpected: deadbeef\nActual: cafebabe"),
            (0, ""),
        ])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(cached_dmg.exists())
        self.assertTrue(other_dmg.exists())
        cask_calls = [c for c in calls if c[:1] == ["install"] and "--cask" in c]
        self.assertEqual(cask_calls, [
            ["install", "--cask", "libreoffice"],
            ["install", "--cask", "libreoffice"],
        ])
        self.assertIn(["--cache", "--cask", "libreoffice"], calls)

    def test_hyphenated_sha_256_mismatch_wording_retries_once(self):
        # Homebrew 4.x prints "SHA-256 mismatch" for a cached download that fails verification.
        proc, calls, cached_dmg, other_dmg = self._run_step([
            (1, "Error: libreoffice: SHA-256 mismatch\nExpected: deadbeef\n  Actual: cafebabe"),
            (0, ""),
        ])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(cached_dmg.exists())
        self.assertTrue(other_dmg.exists())
        cask_calls = [c for c in calls if c[:1] == ["install"] and "--cask" in c]
        self.assertEqual(len(cask_calls), 2)

    def test_download_queue_checksum_wording_retries_once(self):
        # Verbatim from a macOS CI leg; Homebrew's download queue prints it
        # (Library/Homebrew/download_queue.rb, align_checksum_mismatch_message).
        line = ("Error: Cask libreoffice (26.8.3) reports different checksum: "
                "de943203795e5057785f65515063e2db5eb60b0bb6d8e2534fec59e5cc5fb988")
        proc, calls, cached_dmg, other_dmg = self._run_step([(1, line), (0, "")])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(cached_dmg.exists())
        self.assertTrue(other_dmg.exists())
        cask_calls = [c for c in calls if c[:1] == ["install"] and "--cask" in c]
        self.assertEqual(len(cask_calls), 2)

    def test_older_cask_checksum_wording_retries_once(self):
        proc, calls, cached_dmg, other_dmg = self._run_step([
            (1, "Error: Checksum for Cask 'libreoffice' does not match."),
            (0, ""),
        ])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(cached_dmg.exists())
        cask_calls = [c for c in calls if c[:1] == ["install"] and "--cask" in c]
        self.assertEqual(len(cask_calls), 2)

    def test_a_failure_that_only_mentions_a_checksum_does_not_retry(self):
        for msg in ("==> Verifying checksum for libreoffice\nError: Failed to download resource 'libreoffice'",
                    "Error: curl: (22) The requested URL returned error: 404 (checksum file)",
                    "Warning: No checksum defined for cask 'libreoffice', skipping verification\nError: boom"):
            with self.subTest(msg=msg):
                proc, calls, cached_dmg, other_dmg = self._run_step([(1, msg), (0, "")])
                self.assertNotEqual(proc.returncode, 0)
                self.assertTrue(cached_dmg.exists())
                cask_calls = [c for c in calls if c[:1] == ["install"] and "--cask" in c]
                self.assertEqual(len(cask_calls), 1)

    def test_checksum_retry_clears_every_libreoffice_download_in_the_cache(self):
        proc, calls, cached_dmg, other_dmg = self._run_step([(1, CHECKSUM_MSG), (0, "")])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(cached_dmg.exists())
        self.assertFalse(self.stale_dmg.exists())
        for survivor in self.survivors:
            self.assertTrue(survivor.exists(), survivor)
        self.assertIn(["--cache"], calls)

    def test_second_checksum_failure_skips_libreoffice_and_passes_with_a_warning(self):
        proc, calls, cached_dmg, other_dmg = self._run_step([(1, CHECKSUM_MSG), (1, CHECKSUM_MSG), (0, "")])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("::warning::", proc.stdout)
        warning = [ln for ln in proc.stdout.splitlines() if ln.startswith("::warning::")]
        self.assertEqual(len(warning), 1, proc.stdout)
        self.assertIn("checksum twice", warning[0])
        self.assertIn("without LibreOffice", warning[0])
        self.assertEqual(self.github_env.read_text(encoding="utf-8").splitlines(),
                         ["FLEETWATCH_DOC_TOOLS_ABSENT=soffice"])
        self.assertFalse(cached_dmg.exists())
        self.assertFalse(self.stale_dmg.exists())
        for survivor in self.survivors:
            self.assertTrue(survivor.exists(), survivor)
        cask_calls = [c for c in calls if c[:1] == ["install"] and "--cask" in c]
        self.assertEqual(cask_calls, [
            ["install", "--cask", "libreoffice"],
            ["install", "--cask", "libreoffice"],
        ])

    def test_second_failure_that_is_not_a_checksum_failure_fails_the_step(self):
        proc, calls, cached_dmg, other_dmg = self._run_step([
            (1, CHECKSUM_MSG),
            (1, "Error: Failed to download resource 'libreoffice'"),
            (0, ""),
        ])
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("::warning::", proc.stdout)
        self.assertEqual(self.github_env.read_text(encoding="utf-8"), "")
        cask_calls = [c for c in calls if c[:1] == ["install"] and "--cask" in c]
        self.assertEqual(len(cask_calls), 2)

    def test_success_and_other_failures_never_mark_libreoffice_absent(self):
        for outcomes in ([(0, "")], [(1, CHECKSUM_MSG), (0, "")], [(1, "Error: boom")]):
            with self.subTest(outcomes=outcomes):
                self._run_step(outcomes)
                self.assertEqual(self.github_env.read_text(encoding="utf-8"), "")

    def test_non_checksum_failure_fails_without_deleting_cache_or_retrying(self):
        proc, calls, cached_dmg, other_dmg = self._run_step([
            (1, "Error: Failed to download resource 'libreoffice'"),
            (0, ""),
        ])
        self.assertNotEqual(proc.returncode, 0)
        self.assertTrue(cached_dmg.exists())
        self.assertTrue(other_dmg.exists())
        cask_calls = [c for c in calls if c[:1] == ["install"] and "--cask" in c]
        self.assertEqual(len(cask_calls), 1)
        self.assertNotIn(["--cache", "--cask", "libreoffice"], calls)

    def test_first_try_success_does_not_retry_or_delete_cache(self):
        proc, calls, cached_dmg, other_dmg = self._run_step([(0, "")])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(cached_dmg.exists())
        self.assertTrue(other_dmg.exists())
        cask_calls = [c for c in calls if c[:1] == ["install"] and "--cask" in c]
        self.assertEqual(len(cask_calls), 1)


class PathCheckTests(unittest.TestCase):
    PROGRAMS = ("pandoc", "soffice", "tesseract", "pdftotext", "pdftoppm")

    def _run(self, present, absent_var=None):
        step = load_step(PATH_CHECK_STEP)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        bin_dir = Path(tmp.name)
        for tool in present:
            exe = bin_dir / tool
            exe.write_text("#!/bin/sh\n", encoding="utf-8")
            exe.chmod(0o755)
        env = {"PATH": str(bin_dir)}
        if absent_var is not None:
            env["FLEETWATCH_DOC_TOOLS_ABSENT"] = absent_var
        return subprocess.run(
            [BASH, "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
            env=env, capture_output=True, text=True,
        )

    def _all_but(self, *names):
        return [t for t in self.PROGRAMS if t not in names]

    def test_every_program_present_passes(self):
        proc = self._run(self.PROGRAMS)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("skipped", proc.stdout)

    def test_a_missing_program_fails_when_nothing_is_marked_absent(self):
        proc = self._run(self._all_but("soffice"))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("missing: soffice", proc.stdout)

    def test_a_program_named_absent_is_skipped_and_reported(self):
        proc = self._run(self._all_but("soffice"), absent_var="soffice")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("skipped: soffice", proc.stdout)

    def test_absent_list_accepts_spaces_and_commas(self):
        proc = self._run(self._all_but("soffice", "pandoc"), absent_var="soffice, pandoc")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        proc = self._run(self._all_but("soffice", "pandoc"), absent_var="soffice,pandoc")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_only_the_named_programs_are_skipped(self):
        proc = self._run(self._all_but("soffice", "tesseract"), absent_var="soffice")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("missing: tesseract", proc.stdout)
        self.assertNotIn("missing: soffice", proc.stdout)

    def test_a_name_that_only_contains_a_program_name_does_not_excuse_it(self):
        proc = self._run(self._all_but("pdftotext"), absent_var="pdftotext2")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("missing: pdftotext", proc.stdout)


def load_workflow():
    return yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))


LEAK_SCRIPT = CI_WORKFLOW.parent.parent.parent / "scripts" / "leak_check.py"


class LeakJobTests(unittest.TestCase):
    """The leak check runs as its own job that the gate requires, on the public rules only."""

    def job(self):
        jobs = load_workflow()["jobs"]
        self.assertIn("leaks", jobs)
        return jobs["leaks"]

    def step(self, name):
        (step,) = [s for s in self.job()["steps"] if s.get("name") == name]
        return step

    def test_the_gate_needs_the_leak_job_and_checks_its_result(self):
        gate = load_workflow()["jobs"]["gate"]
        self.assertIn("leaks", gate["needs"])
        (check,) = gate["steps"]
        self.assertEqual(check["env"]["LEAKS"], "${{ needs.leaks.result }}")
        self.assertIn('[ "$LEAKS" = "success" ]', check["run"])

    def test_checkout_takes_the_full_history_without_credentials(self):
        (checkout,) = [s for s in self.job()["steps"] if "actions/checkout@" in s.get("uses", "")]
        self.assertEqual(checkout["with"]["fetch-depth"], 0)
        self.assertIs(checkout["with"]["persist-credentials"], False)

    def test_no_secret_or_private_term_list_reaches_the_job(self):
        text = yaml.safe_dump(self.job())
        self.assertNotIn("secrets.", text)
        self.assertNotIn("FLEETWATCH_LEAK_TERMS", text)
        self.assertIn("Public rules only", self.step("Scan the tracked files")["run"])

    def test_messages_and_addresses_scan_the_pull_requests_commits(self):
        step = self.step("Scan the pull request's commits")
        self.assertEqual(step["if"], "github.event_name == 'pull_request'")
        self.assertEqual(step["env"], {"BASE_SHA": "${{ github.event.pull_request.base.sha }}",
                                       "HEAD_SHA": "${{ github.event.pull_request.head.sha }}"})
        self.assertIn('--messages "$BASE_SHA..$HEAD_SHA"', step["run"])
        self.assertIn('--authors "$BASE_SHA..$HEAD_SHA"', step["run"])
        # A squash merge lands only the net diff, which the tree scan covers; the per-commit
        # added-lines scan runs in scripts/pre-push, before the commits are public.
        self.assertNotIn("--history", step["run"])

    @unittest.skipUnless(BASH and shutil.which("git"), "needs bash and git")
    def test_a_hit_added_then_removed_passes_ci_and_fails_the_pre_push_hook(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = Path(tmp.name) / "repo"
        (repo / "scripts").mkdir(parents=True)
        for name in ("leak_check.py", "pre-push"):
            shutil.copy(LEAK_SCRIPT.parent / name, repo / "scripts" / name)
        env = dict(os.environ, HOME=tmp.name, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIT_AUTHOR_NAME="Dev", GIT_COMMITTER_NAME="Dev",
                   GIT_AUTHOR_EMAIL="dev" + "@" + "example.com", GIT_COMMITTER_EMAIL="dev" + "@" + "example.com")
        for variable in ("FLEETWATCH_LEAK_TERMS", "FLEETWATCH_LEAK_EXTRA_TERMS"):
            env.pop(variable, None)

        def git(*args, extra=None):
            return subprocess.run(["git", "-C", str(repo)] + list(args), check=True, env=dict(env, **(extra or {})),
                                  capture_output=True, text=True).stdout.strip()

        def commit(text, message="update notes", extra=None):
            (repo / "notes.txt").write_text(text, encoding="utf-8")
            git("add", "-A")
            git("commit", "-q", "-m", message, extra=extra)
            return git("rev-parse", "HEAD")

        def run(name, base, head):
            step = self.step(name)
            return subprocess.run([BASH, "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
                                  cwd=repo, env=dict(env, BASE_SHA=base, HEAD_SHA=head),
                                  capture_output=True, text=True)

        def pre_push(base, head):
            return subprocess.run([BASH, str(repo / "scripts" / "pre-push"), "origin", "url"], cwd=repo, env=env,
                                  input="refs/heads/main %s refs/heads/main %s\n" % (head, base),
                                  capture_output=True, text=True)

        git("init", "-q", "-b", "main")
        base = commit("clean\n")
        commit("see /" + "Users/" + "realperson/plan.md\n")
        head = commit("clean again\n")

        tree = run("Scan the tracked files", base, head)
        self.assertEqual(tree.returncode, 0, tree.stdout + tree.stderr)
        self.assertIn("Public rules only", tree.stdout)
        prs = run("Scan the pull request's commits", base, head)
        self.assertEqual(prs.returncode, 0, prs.stdout + prs.stderr)
        hook = pre_push(base, head)
        self.assertNotEqual(hook.returncode, 0, hook.stdout + hook.stderr)
        self.assertIn("notes.txt:1: home path", hook.stdout)

        # The pull request step still fails on a commit message hit and on an author address.
        msg = commit("x\n", message="notes from /" + "Users/" + "realperson")
        prs = run("Scan the pull request's commits", head, msg)
        self.assertNotEqual(prs.returncode, 0)
        self.assertIn("home path", prs.stdout)
        author = commit("y\n", extra={"GIT_AUTHOR_EMAIL": "pat" + "@" + "university.edu"})
        prs = run("Scan the pull request's commits", msg, author)
        self.assertNotEqual(prs.returncode, 0)
        self.assertIn("author email", prs.stdout)


class DocToolsCommentTests(unittest.TestCase):
    def test_comment_above_the_install_steps_names_the_absent_exception(self):
        text = CI_WORKFLOW.read_text(encoding="utf-8")
        comment = text.split("Install the document converters (Linux)")[0]
        self.assertIn("FLEETWATCH_REQUIRE_DOC_TOOLS", comment)
        self.assertIn("FLEETWATCH_DOC_TOOLS_ABSENT", comment)


if __name__ == "__main__":
    unittest.main()
