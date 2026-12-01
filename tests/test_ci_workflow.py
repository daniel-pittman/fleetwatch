"""CI workflow checks: macOS LibreOffice cask install retries once on a checksum mismatch."""
import json
import os
import re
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


def load_macos_converters_step():
    doc = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    steps = doc["jobs"]["test"]["steps"]
    (step,) = [s for s in steps if s.get("name") == MACOS_CONVERTERS_STEP]
    return step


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
        cache_dir = root / "cache"
        bin_dir.mkdir()
        cache_dir.mkdir()
        cached_dmg = cache_dir / "deadbeef--LibreOffice_26.8.3_MacOS_aarch64.dmg"
        other_dmg = cache_dir / "other--unrelated.dmg"
        cached_dmg.write_bytes(b"corrupt download")
        other_dmg.write_bytes(b"keep me")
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
            with calls_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(args) + "\\n")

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
            (1, "Error: Cask libreoffice (26.8.3) reports different checksum"),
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

    def test_second_checksum_failure_fails_the_step_and_runs_at_most_once(self):
        proc, calls, cached_dmg, other_dmg = self._run_step([
            (1, "Error: Cask libreoffice (26.8.3) reports different checksum"),
            (1, "Error: Cask libreoffice (26.8.3) reports different checksum"),
            (0, ""),
        ])
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(cached_dmg.exists())
        self.assertTrue(other_dmg.exists())
        cask_calls = [c for c in calls if c[:1] == ["install"] and "--cask" in c]
        self.assertEqual(len(cask_calls), 2)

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


if __name__ == "__main__":
    unittest.main()
