"""`fleetwatch bulletin`: add a lesson under today's date and area, list what is pending, record a pointer.

Every test works on a temp copy of a synthetic bulletin; nothing here reads or writes a real one."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from fleetwatch import bulletin  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent

SAMPLE = """# Team lessons: one dated line per lesson

Read the newest section when a pointer arrives.

**To add a lesson:** write the rule into its doc, then add one line here.

## 2031-05-02

**Everyone**
- **Alpha.** First lesson of the day. (Session A)
- **Beta.** Second lesson. (Session B)

**Release work**
- **Gamma.** Tag before you build. (Session C)

## 2031-05-01

**Everyone**
- **Delta.** An older lesson. (Session A)

- **Epsilon.** A lesson after a stray blank line. (Session D)

**Chat tools**
- **Zeta.** Post a headline first. (Session E)
"""

TODAY = date(2031, 5, 2)
TOMORROW = date(2031, 5, 3)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.file = self.root / "lessons.md"
        self.file.write_text(SAMPLE, encoding="utf-8")
        self.state = self.root / "config"

    def run_cmd(self, *argv, today=TODAY):
        out, err = io.StringIO(), io.StringIO()
        code = bulletin.run(["--file", str(self.file)] + list(argv), out, err,
                            today=today, state_dir=str(self.state))
        return code, out.getvalue(), err.getvalue()

    def text(self):
        return self.file.read_text(encoding="utf-8")


class AddKeepsTheFormat(Base):
    def test_adds_after_the_last_line_of_an_existing_area_today(self):
        code, out, _ = self.run_cmd("add", "--area", "Everyone", "**Eta.** A new one.", "--by", "Session F")
        self.assertEqual(code, 0)
        want = SAMPLE.replace("- **Beta.** Second lesson. (Session B)\n",
                              "- **Beta.** Second lesson. (Session B)\n- **Eta.** A new one. (Session F)\n")
        self.assertEqual(self.text(), want)
        self.assertIn("2031-05-02", out)
        self.assertIn("Everyone", out)

    def test_area_matches_without_case_and_keeps_the_files_spelling(self):
        self.run_cmd("add", "--area", "release WORK", "Theta.", "--by", "S")
        self.assertIn("**Release work**\n- **Gamma.** Tag before you build. (Session C)\n- Theta. (S)\n\n## 2031-05-01",
                      self.text())
        self.assertNotIn("**release WORK**", self.text())

    def test_new_area_goes_at_the_end_of_todays_section(self):
        self.run_cmd("add", "--area", "Indexes", "Iota.", "--by", "S")
        self.assertIn("- **Gamma.** Tag before you build. (Session C)\n\n**Indexes**\n- Iota. (S)\n\n## 2031-05-01",
                      self.text())

    def test_new_everyone_area_goes_first(self):
        self.file.write_text(SAMPLE.replace("**Everyone**\n- **Alpha.** First lesson of the day. (Session A)\n"
                                            "- **Beta.** Second lesson. (Session B)\n\n", ""), encoding="utf-8")
        self.run_cmd("add", "--area", "everyone", "Kappa.", "--by", "S")
        self.assertIn("## 2031-05-02\n\n**Everyone**\n- Kappa. (S)\n\n**Release work**\n", self.text())

    def test_a_new_day_gets_its_section_above_the_newest_one(self):
        self.run_cmd("add", "--area", "Everyone", "Lambda.", "--by", "S", today=TOMORROW)
        self.assertIn("add one line here.\n\n## 2031-05-03\n\n**Everyone**\n- Lambda. (S)\n\n## 2031-05-02\n",
                      self.text())

    def test_a_new_day_reuses_an_older_areas_spelling(self):
        self.run_cmd("add", "--area", "chat TOOLS", "Mu.", "--by", "S", today=TOMORROW)
        self.assertIn("## 2031-05-03\n\n**Chat tools**\n- Mu. (S)\n", self.text())

    def test_stray_blank_line_inside_an_area_is_kept_and_the_line_goes_last(self):
        self.file.write_text(SAMPLE.replace("## 2031-05-02", "## 2031-04-30"), encoding="utf-8")
        self.run_cmd("add", "--area", "Everyone", "Nu.", "--by", "S", today=date(2031, 5, 1))
        self.assertIn("- **Delta.** An older lesson. (Session A)\n\n- **Epsilon.** A lesson after a stray blank "
                      "line. (Session D)\n- Nu. (S)\n\n**Chat tools**", self.text())

    def test_the_same_line_twice_is_written_once(self):
        self.run_cmd("add", "--area", "Everyone", "Xi.", "--by", "S")
        before = self.text()
        code, out, _ = self.run_cmd("add", "--area", "Everyone", "Xi.", "--by", "S")
        self.assertEqual(code, 0)
        self.assertEqual(self.text(), before)
        self.assertIn("already", out)

    def test_a_leading_bullet_and_an_existing_by_are_not_doubled(self):
        self.run_cmd("add", "--area", "Everyone", "- Omicron. (S)", "--by", "S")
        self.assertIn("\n- Omicron. (S)\n", self.text())
        self.assertNotIn("- - Omicron", self.text())
        self.assertNotIn("(S) (S)", self.text())

    def test_refuses_a_multi_line_or_empty_lesson_and_writes_nothing(self):
        for lesson in ("one\ntwo", "   ", ""):
            code, _, err = self.run_cmd("add", "--area", "Everyone", lesson, "--by", "S")
            self.assertEqual(code, 2, lesson)
            self.assertIn("lesson", err)
        for area in ("", "a*b", "x\ny"):
            code, _, err = self.run_cmd("add", "--area", area, "Pi.", "--by", "S")
            self.assertEqual(code, 2, area)
        self.assertEqual(self.text(), SAMPLE)

    def test_add_creates_a_missing_bulletin_and_its_folder(self):
        missing = self.root / "nested" / "bulletin.md"
        out, err = io.StringIO(), io.StringIO()
        code = bulletin.run(["--file", str(missing), "add", "--area", "Everyone", "Rho.", "--by", "S"],
                            out, err, today=TODAY, state_dir=str(self.state))
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(missing.read_text(encoding="utf-8"),
                         "# Lessons bulletin\n\n## 2031-05-02\n\n**Everyone**\n- Rho. (S)\n")

    def test_pending_and_sent_on_a_missing_file_print_message_and_exit_quiet(self):
        self.file.unlink()
        for verb in ("pending", "sent"):
            code, out, err = self.run_cmd(verb)
            self.assertEqual(code, 0, (verb, err))
            self.assertIn("no bulletin yet at %s" % self.file, out)
        self.assertFalse(self.state.exists())

    def test_keeps_the_files_mode(self):
        os.chmod(self.file, 0o600)
        self.run_cmd("add", "--area", "Everyone", "Sigma.", "--by", "S")
        self.assertEqual(os.stat(self.file).st_mode & 0o777, 0o600)


class PendingAndSent(Base):
    def lines(self, out):
        return [x for x in out.splitlines() if x.startswith("- ")]

    def test_with_no_pointer_yet_pending_shows_the_newest_section(self):
        code, out, err = self.run_cmd("pending")
        self.assertEqual(code, 10)
        self.assertEqual(self.lines(out), ["- **Alpha.** First lesson of the day. (Session A)",
                                           "- **Beta.** Second lesson. (Session B)",
                                           "- **Gamma.** Tag before you build. (Session C)"])
        self.assertIn("## 2031-05-02", out)
        self.assertIn("**Release work**", out)
        self.assertIn("no pointer recorded yet", err)

    def test_sent_then_pending_is_quiet_then_shows_only_the_new_line(self):
        self.run_cmd("pending")
        code, out, _ = self.run_cmd("sent")
        self.assertEqual(code, 0)
        self.assertIn("3 lessons", out)
        code, out, _ = self.run_cmd("pending")
        self.assertEqual(code, 0)
        self.assertEqual(self.lines(out), [])
        self.assertIn("no new lessons", out)
        self.run_cmd("add", "--area", "Chat tools", "Tau.", "--by", "S")
        code, out, _ = self.run_cmd("pending")
        self.assertEqual(code, 10)
        self.assertEqual(self.lines(out), ["- Tau. (S)"])
        self.assertIn("**Chat tools**", out)

    def test_a_hand_added_line_is_pending_too(self):
        self.run_cmd("pending")
        self.run_cmd("sent")
        self.file.write_text(self.text().replace("(Session C)\n", "(Session C)\n- Upsilon, by hand. (H)\n"),
                             encoding="utf-8")
        code, out, _ = self.run_cmd("pending")
        self.assertEqual(code, 10)
        self.assertEqual(self.lines(out), ["- Upsilon, by hand. (H)"])

    def test_a_line_added_after_pending_stays_pending_after_sent(self):
        self.run_cmd("pending")
        self.run_cmd("add", "--area", "Everyone", "Phi.", "--by", "S")
        self.run_cmd("sent")
        code, out, _ = self.run_cmd("pending")
        self.assertEqual(code, 10)
        self.assertEqual(self.lines(out), ["- Phi. (S)"])

    def test_sent_without_a_pending_listing_is_refused(self):
        code, _, err = self.run_cmd("sent")
        self.assertEqual(code, 2)
        self.assertIn("bulletin pending", err)
        self.run_cmd("pending")
        self.assertEqual(self.run_cmd("sent")[0], 0)
        self.assertEqual(self.run_cmd("sent")[0], 2)    # one pointer per listing

    def test_pending_json(self):
        self.run_cmd("pending")
        self.run_cmd("sent")
        self.run_cmd("add", "--area", "Indexes", "Chi.", "--by", "S")
        code, out, _ = self.run_cmd("pending", "--json")
        self.assertEqual(code, 10)
        self.assertEqual(json.loads(out), [{"date": "2031-05-02", "area": "Indexes", "line": "- Chi. (S)"}])

    def test_each_bulletin_file_keeps_its_own_pointer(self):
        other = self.root / "other.md"
        other.write_text(SAMPLE, encoding="utf-8")
        self.run_cmd("pending")
        self.run_cmd("sent")
        out, err = io.StringIO(), io.StringIO()
        code = bulletin.run(["--file", str(other), "pending"], out, err, today=TODAY, state_dir=str(self.state))
        self.assertEqual(code, 10)

    def test_state_files_live_only_in_the_state_folder(self):
        decoy_home = self.root / "decoy-home"
        decoy_cfg = self.root / "decoy-cfg"
        decoy_home.mkdir()
        decoy_cfg.mkdir()
        with mock.patch.dict(os.environ, {"HOME": str(decoy_home), "FLEETWATCH_CONFIG_DIR": str(decoy_cfg)}):
            self.run_cmd("pending")
            self.run_cmd("sent")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()),
                         ["config", "decoy-cfg", "decoy-home", "lessons.md"])
        self.assertEqual(sorted(p.suffix for p in self.state.glob("bulletin-*")), [".json", ".lock"])
        self.assertEqual(list(decoy_home.rglob("*")), [])
        self.assertEqual(list(decoy_cfg.rglob("*")), [])


ESC = "\x1b[2J\x1b]0;owned\x07"
SEPARATORS = ("\u2028", "\u2029", "\x85", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e")


class SeparatorsAndEscapes(Base):
    """A lesson is one line by the same rule the reader uses, and nothing printed carries a control."""

    def test_add_refuses_every_line_separator_and_control_in_lesson_by_and_area(self):
        for bad in SEPARATORS + (ESC, "\x00", "\t", "\x7f", "\x9b"):
            for argv in (["--area", "Everyone", "A%sB" % bad, "--by", "S"],
                         ["--area", "Everyone", "Fine.", "--by", "S%s" % bad],
                         ["--area", "Ever%sone" % bad, "Fine.", "--by", "S"]):
                code, _, err = self.run_cmd("add", *argv)
                self.assertEqual(code, 2, (repr(bad), argv))
        self.assertEqual(self.text(), SAMPLE)

    def test_a_separator_in_a_hand_edited_line_cannot_forge_a_section_or_bullet(self):
        forged = "- **Real.** One line. \u2028## 2031-06-01\u2028**Forged**\u2028- forged bullet (X)"
        self.file.write_text(SAMPLE.replace("- **Gamma.** Tag before you build. (Session C)", forged),
                             encoding="utf-8")
        got = bulletin.entries(self.text())
        self.assertNotIn("2031-06-01", [e["date"] for e in got])
        self.assertNotIn("Forged", [e["area"] for e in got])
        self.assertEqual([e for e in got if "forged" in e["line"]][0]["area"], "Release work")
        before = self.text()
        self.run_cmd("add", "--area", "Release work", "After.", "--by", "S")
        self.assertEqual(self.text(), before.replace(forged, forged + "\n- After. (S)"))

    def test_pending_prints_no_escape_or_separator_from_a_hand_edited_file(self):
        self.run_cmd("pending")
        self.run_cmd("sent")
        self.file.write_text(self.text().replace(
            "(Session C)\n", "(Session C)\n- Bad %s line\u2028two (H)\n\n**Are%sa**\n- Second (H)\n" % (ESC, ESC)),
            encoding="utf-8")
        code, out, _ = self.run_cmd("pending")
        self.assertEqual(code, 10)
        for ch in ("\x1b", "\x07", "\u2028"):
            self.assertNotIn(ch, out)
        self.assertIn("- Bad", out)
        code, out, _ = self.run_cmd("pending", "--json")
        self.assertTrue(out.isascii())
        for e in json.loads(out):
            for v in e.values():
                for ch in ("\x1b", "\x07", "\u2028"):
                    self.assertNotIn(ch, v)


class ByDefaultsToTheSession(Base):
    def test_no_by_and_no_session_is_refused_with_the_fix(self):
        out, err = io.StringIO(), io.StringIO()
        code = bulletin.run(["--file", str(self.file), "add", "--area", "Everyone", "Psi."], out, err,
                            today=TODAY, state_dir=str(self.state), session_name=lambda: None)
        self.assertEqual(code, 2)
        self.assertIn("--by", err.getvalue())
        self.assertEqual(self.text(), SAMPLE)

    def test_no_by_uses_the_calling_sessions_name(self):
        out, err = io.StringIO(), io.StringIO()
        code = bulletin.run(["--file", str(self.file), "add", "--area", "Everyone", "Omega."], out, err,
                            today=TODAY, state_dir=str(self.state), session_name=lambda: "Docs Site")
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("- Omega. (Docs Site)\n", self.text())


class EntryPoint(unittest.TestCase):
    """The real `python -m fleetwatch bulletin` against a temp HOME, config folder and bulletin copy."""

    def test_add_pending_sent_through_the_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            f = root / "lessons.md"
            f.write_text(SAMPLE, encoding="utf-8")
            decoy_home = root / "decoy-home"
            decoy_data = root / "decoy-data"
            decoy_state = root / "decoy-state"
            for d in (decoy_home, decoy_data, decoy_state):
                d.mkdir()
            env = dict(os.environ, HOME=str(decoy_home), FLEETWATCH_CONFIG_DIR=str(root / "cfg"),
                       FLEETWATCH_NO_MIGRATE="1", PYTHONPATH=str(ROOT),
                       XDG_DATA_HOME=str(decoy_data), XDG_STATE_HOME=str(decoy_state))
            env.pop("FLEETWATCH_BULLETIN", None)

            def cli(*argv):
                p = subprocess.run([sys.executable, "-m", "fleetwatch", "bulletin", "--file", str(f)] + list(argv),
                                   capture_output=True, text=True, env=env, cwd=str(root), timeout=60)
                return p.returncode, p.stdout, p.stderr

            self.assertEqual(cli("pending")[0], 10)
            self.assertEqual(cli("sent")[0], 0)
            code, out, err = cli("add", "--area", "Everyone", "Via the CLI.", "--by", "CLI Test")
            self.assertEqual(code, 0, err)
            code, out, _ = cli("pending")
            self.assertEqual(code, 10)
            self.assertIn("- Via the CLI. (CLI Test)", out)
            self.assertEqual(sorted(p.suffix for p in (root / "cfg").glob("bulletin-*")), [".json", ".lock"])
            self.assertEqual(list(decoy_home.rglob("*")), [])
            self.assertEqual(list(decoy_data.rglob("*")), [])
            self.assertEqual(list(decoy_state.rglob("*")), [])

    def test_env_names_the_default_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            f = root / "lessons.md"
            f.write_text(SAMPLE, encoding="utf-8")
            env = dict(os.environ, HOME=str(root / "home"), FLEETWATCH_CONFIG_DIR=str(root / "cfg"),
                       FLEETWATCH_NO_MIGRATE="1", PYTHONPATH=str(ROOT), FLEETWATCH_BULLETIN=str(f))
            p = subprocess.run([sys.executable, "-m", "fleetwatch", "bulletin", "pending"],
                               capture_output=True, text=True, env=env, cwd=str(root), timeout=60)
            self.assertEqual(p.returncode, 10, p.stderr)
            self.assertIn("**Alpha.**", p.stdout)


    def test_a_bare_relative_name_works_by_flag_and_by_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            f = root / "lessons.md"
            f.write_text(SAMPLE, encoding="utf-8")
            decoy_home = root / "decoy-home"
            decoy_home.mkdir()
            base = dict(os.environ, HOME=str(decoy_home), FLEETWATCH_CONFIG_DIR=str(root / "cfg"),
                        FLEETWATCH_NO_MIGRATE="1", PYTHONPATH=str(ROOT))
            base.pop("FLEETWATCH_BULLETIN", None)
            for flag, env in ((["--file", "lessons.md"], base), ([], dict(base, FLEETWATCH_BULLETIN="lessons.md"))):
                lesson = "Relative %s." % ("flag" if flag else "env")
                p = subprocess.run([sys.executable, "-m", "fleetwatch", "bulletin"] + flag
                                   + ["add", "--area", "Everyone", lesson, "--by", "T"],
                                   capture_output=True, text=True, env=env, cwd=str(root), timeout=60)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertIn("- %s (T)" % lesson, f.read_text(encoding="utf-8"))
                p = subprocess.run([sys.executable, "-m", "fleetwatch", "bulletin"] + flag + ["pending"],
                                   capture_output=True, text=True, env=env, cwd=str(root), timeout=60)
                self.assertEqual(p.returncode, 10, p.stderr)
            self.assertEqual(sorted(p.suffix for p in (root / "cfg").glob("bulletin-*")), [".json", ".lock"])
            self.assertEqual(list(decoy_home.rglob("*")), [])


    def test_pointer_and_lock_follow_the_config_folder_never_the_real_one(self):
        """With only HOME moved, and with FLEETWATCH_CONFIG_DIR set, the pointer record and lock land
        in that folder and leave a decoy home and config folder untouched."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            f = root / "lessons.md"
            f.write_text(SAMPLE, encoding="utf-8")
            home_only = root / "home-only"
            decoy_home = root / "decoy-home"
            home_only.mkdir()
            decoy_home.mkdir()
            base = dict(os.environ, HOME=str(home_only), FLEETWATCH_NO_MIGRATE="1", PYTHONPATH=str(ROOT))
            for k in ("FLEETWATCH_BULLETIN", "FLEETWATCH_CONFIG_DIR", "XDG_CONFIG_HOME"):
                base.pop(k, None)
            cases = (
                (base, home_only / ".config" / "fleetwatch", decoy_home),
                (dict(base, HOME=str(decoy_home), FLEETWATCH_CONFIG_DIR=str(root / "cfg")), root / "cfg", decoy_home),
            )
            for env, folder, untouched in cases:
                for verb in (["add", "--area", "Everyone", "Kept local.", "--by", "T"], ["pending"], ["sent"]):
                    p = subprocess.run([sys.executable, "-m", "fleetwatch", "bulletin", "--file", str(f)] + verb,
                                       capture_output=True, text=True, env=env, cwd=str(root), timeout=60)
                    self.assertIn(p.returncode, (0, 10), p.stderr)
                names = sorted(p.suffix for p in folder.glob("bulletin-*"))
                self.assertEqual(names, [".json", ".lock"], folder)
                self.assertEqual(list(untouched.rglob("*")), [])

    def test_twelve_processes_adding_at_once_keep_every_line_and_parse(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            f = root / "bulletin.md"
            decoy_home = root / "decoy-home"
            decoy_home.mkdir()
            env = dict(os.environ, HOME=str(decoy_home), FLEETWATCH_CONFIG_DIR=str(root / "cfg"),
                       XDG_DATA_HOME=str(root / "data"), XDG_STATE_HOME=str(root / "state"),
                       FLEETWATCH_NO_MIGRATE="1", PYTHONPATH=str(ROOT))
            env.pop("FLEETWATCH_BULLETIN", None)
            procs = [
                subprocess.Popen(
                    [sys.executable, "-P", "-m", "fleetwatch", "bulletin", "--file", str(f),
                     "add", "--area", "Chat", "Concurrent lesson %02d." % i, "--by", "Worker %02d" % i],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, cwd=str(root),
                )
                for i in range(12)
            ]
            for i, p in enumerate(procs):
                out, err = p.communicate(timeout=60)
                self.assertEqual(p.returncode, 0, (i, out, err))
            text = f.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("# Lessons bulletin\n"))
            parsed = bulletin.entries(text)
            got = {e["line"] for e in parsed}
            want = {"- Concurrent lesson %02d. (Worker %02d)" % (i, i) for i in range(12)}
            self.assertEqual(got, want)
            self.assertEqual(len(parsed), 12)
            self.assertEqual(list(decoy_home.rglob("*")), [])


class SymlinkBulletin(Base):
    def test_linked_bulletin_stays_a_link_and_keeps_pointer_history(self):
        target = self.root / "real" / "lessons.md"
        target.parent.mkdir()
        target.write_text(SAMPLE, encoding="utf-8")
        link = self.root / "link.md"
        os.symlink(target, link)

        def call(*argv):
            out, err = io.StringIO(), io.StringIO()
            code = bulletin.run(["--file", str(link)] + list(argv), out, err,
                                today=TODAY, state_dir=str(self.state))
            return code, out.getvalue(), err.getvalue()

        self.assertEqual(call("pending")[0], 10)
        self.assertEqual(call("sent")[0], 0)
        code, _, err = call("add", "--area", "Reviews", "Via symlink.", "--by", "S")
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.islink(link))
        self.assertEqual(os.path.realpath(link), os.path.realpath(target))
        self.assertIn("- Via symlink. (S)", target.read_text(encoding="utf-8"))
        # Pointer history keyed on the real path survived the add: only the new line is pending.
        code, out, err = call("pending")
        self.assertEqual(code, 10, err)
        self.assertNotIn("no pointer recorded yet", err)
        self.assertEqual([x for x in out.splitlines() if x.startswith("- ")], ["- Via symlink. (S)"])
        self.assertEqual(call("sent")[0], 0)
        code, out, _ = call("pending")
        self.assertEqual(code, 0)
        self.assertIn("no new lessons", out)


class FilePrecedence(unittest.TestCase):
    """Four-step file resolution: --file > FLEETWATCH_BULLETIN > [bulletin] file > <data dir>/bulletin.md."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.cfg = self.root / "cfg"
        self.xdg_data = self.root / "xdg-data"
        for d in (self.home, self.cfg, self.xdg_data):
            d.mkdir()
        self.env = {
            "HOME": str(self.home),
            "FLEETWATCH_CONFIG_DIR": str(self.cfg),
            "XDG_DATA_HOME": str(self.xdg_data),
        }

    def _write_settings(self, text):
        (self.cfg / "settings.toml").write_text(text, encoding="utf-8")

    def _same(self, a, b):
        self.assertEqual(os.path.realpath(a), os.path.realpath(b))

    def test_default_file_constant_and_old_path_are_gone(self):
        self.assertFalse(hasattr(bulletin, "DEFAULT_FILE"))
        help_text = bulletin.build_parser().format_help()
        self.assertIn("bulletin.md", help_text)
        self.assertIn("[bulletin]", help_text)
        self.assertNotIn(".claude", help_text)

    def test_step4_default_uses_settings_data_dir(self):
        with mock.patch.dict(os.environ, self.env, clear=False):
            os.environ.pop("FLEETWATCH_BULLETIN", None)
            self._same(bulletin.default_file(), self.xdg_data / "fleetwatch" / "bulletin.md")

    def test_step4_paths_data_dir_overrides_xdg_data_home(self):
        self._write_settings('[paths]\ndata_dir = "~/custom-data"\n')
        with mock.patch.dict(os.environ, self.env, clear=False):
            os.environ.pop("FLEETWATCH_BULLETIN", None)
            self._same(bulletin.default_file(), self.home / "custom-data" / "bulletin.md")

    def test_step3_bulletin_file_beats_paths_data_dir_and_expands_tilde(self):
        self._write_settings('[paths]\ndata_dir = "~/custom-data"\n[bulletin]\nfile = "~/notes/team.md"\n')
        with mock.patch.dict(os.environ, self.env, clear=False):
            os.environ.pop("FLEETWATCH_BULLETIN", None)
            self._same(bulletin.default_file(), self.home / "notes" / "team.md")

    def test_step3_relative_bulletin_file_is_relative_to_config_folder(self):
        self._write_settings('[bulletin]\nfile = "sub/team-bulletin.md"\n')
        with mock.patch.dict(os.environ, self.env, clear=False):
            os.environ.pop("FLEETWATCH_BULLETIN", None)
            self._same(bulletin.default_file(), self.cfg / "sub" / "team-bulletin.md")

    def test_step2_env_beats_settings_bulletin_file(self):
        self._write_settings('[bulletin]\nfile = "from-settings.md"\n')
        env_path = self.root / "from-env.md"
        with mock.patch.dict(os.environ, dict(self.env, FLEETWATCH_BULLETIN=str(env_path)), clear=False):
            self._same(bulletin.default_file(), env_path)

    def test_step1_flag_beats_env_and_settings(self):
        self._write_settings('[bulletin]\nfile = "from-settings.md"\n')
        env_file = self.root / "from-env.md"
        flag_file = self.root / "from-flag.md"
        env_file.write_text(SAMPLE, encoding="utf-8")
        flag_file.write_text(SAMPLE, encoding="utf-8")
        with mock.patch.dict(os.environ, dict(self.env, FLEETWATCH_BULLETIN=str(env_file)), clear=False):
            out, err = io.StringIO(), io.StringIO()
            code = bulletin.run(["--file", str(flag_file), "add", "--area", "Chat", "Flag wins.", "--by", "S"],
                                out, err, today=TODAY, state_dir=str(self.cfg))
            self.assertEqual(code, 0, err.getvalue())
        self.assertIn("- Flag wins. (S)", flag_file.read_text(encoding="utf-8"))
        self.assertNotIn("Flag wins.", env_file.read_text(encoding="utf-8"))

    def test_broken_settings_file_falls_through_to_default(self):
        self._write_settings("[bulletin\nfile = 'broken\n")
        with mock.patch.dict(os.environ, self.env, clear=False):
            os.environ.pop("FLEETWATCH_BULLETIN", None)
            self._same(bulletin.default_file(), self.xdg_data / "fleetwatch" / "bulletin.md")

    def test_add_with_no_file_anywhere_creates_default_bulletin_in_data_dir(self):
        with mock.patch.dict(os.environ, self.env, clear=False):
            os.environ.pop("FLEETWATCH_BULLETIN", None)
            out, err = io.StringIO(), io.StringIO()
            code = bulletin.run(["add", "--area", "Chat", "First lesson.", "--by", "S"],
                                out, err, today=TODAY, state_dir=str(self.cfg))
            self.assertEqual(code, 0, err.getvalue())
        expected = self.xdg_data / "fleetwatch" / "bulletin.md"
        self.assertTrue(expected.is_file())
        self.assertEqual(expected.read_text(encoding="utf-8"),
                         "# Lessons bulletin\n\n## 2031-05-02\n\n**Chat**\n- First lesson. (S)\n")
        self.assertEqual(list(self.home.rglob("*")), [])


class NewReader(Base):
    """`fleetwatch bulletin new [--peek] [--json]`: per-reader tracking and scope filtering."""

    def setUp(self):
        super().setUp()
        self.sessions = self.root / "sessions"
        self.status = self.root / "status"
        self.sessions.mkdir()
        self.status.mkdir()
        self.paths = {"sessions": str(self.sessions), "status": str(self.status)}
        self.ppids = {4200: 4100, 4100: 1}

    def _register(self, pid, name, sid):
        (self.sessions / ("%d.json" % pid)).write_text(
            json.dumps({"pid": pid, "name": name, "sessionId": sid}), encoding="utf-8")

    def _write_status(self, filename, doc):
        (self.status / filename).write_text(json.dumps(doc), encoding="utf-8")

    def run_new(self, *argv, start_pid=4200, file_path=None):
        out, err = io.StringIO(), io.StringIO()
        target = self.file if file_path is None else file_path
        code = bulletin.run(["--file", str(target), "new"] + list(argv), out, err,
                            today=TODAY, state_dir=str(self.state),
                            paths=self.paths, ppids=self.ppids, start_pid=start_pid)
        return code, out.getvalue(), err.getvalue()

    def _bullets(self, out):
        return [x for x in out.splitlines() if x.startswith("- ")]

    def test_outside_a_session_exits_2(self):
        code, _, err = self.run_new()
        self.assertEqual(code, 2)
        self.assertIn("run it from inside a session", err)

    def test_missing_bulletin_prints_message_and_exits_0(self):
        self._register(4100, "Docs Site", "sid-1")
        self.file.unlink()
        code, out, err = self.run_new()
        self.assertEqual(code, 0, err)
        self.assertIn("no bulletin yet at %s" % self.file, out)
        self.assertFalse(self.state.exists())

    def test_first_run_shows_newest_section_records_all_and_second_run_is_quiet(self):
        self._register(4100, "Docs Site", "sid-1")
        code, out, err = self.run_new()
        self.assertEqual(code, 10, err)
        self.assertIn("newest dated section", err)
        self.assertEqual(self._bullets(out), [
            "- **Alpha.** First lesson of the day. (Session A)",
            "- **Beta.** Second lesson. (Session B)",
            "- **Gamma.** Tag before you build. (Session C)",
        ])
        self.assertEqual(out.strip().splitlines()[-1], "3 lessons shown, 0 left out by scope")
        read_files = list(self.state.glob("bulletin-*.read/docs-site.json"))
        self.assertEqual(len(read_files), 1)
        record = json.loads(read_files[0].read_text(encoding="utf-8"))
        self.assertEqual(len(record["seen"]), 6)

        code, out, err = self.run_new()
        self.assertEqual(code, 0, err)
        self.assertEqual(self._bullets(out), [])
        self.assertEqual(out.strip().splitlines()[-1], "0 lessons shown, 0 left out by scope")

    def test_line_added_between_runs_appears_once(self):
        self._register(4100, "Docs Site", "sid-1")
        self.assertEqual(self.run_new()[0], 10)
        self.assertEqual(self.run_cmd("add", "--area", "Reviews", "Check the diff.", "--by", "S")[0], 0)
        code, out, err = self.run_new()
        self.assertEqual(code, 10, err)
        self.assertEqual(self._bullets(out), ["- Check the diff. (S)"])
        self.assertIn("**Reviews**", out)
        self.assertEqual(out.strip().splitlines()[-1], "1 lesson shown, 0 left out by scope")
        code, out, _ = self.run_new()
        self.assertEqual(code, 0)
        self.assertEqual(self._bullets(out), [])

    def test_scope_hides_turned_off_area_and_still_records_it(self):
        self.file.write_text(
            "# Lessons bulletin\n\n## 2031-05-02\n\n**Everyone**\n- Keep status fresh. (A)\n\n"
            "**Chat**\n- Post headlines first. (B)\n\n**Reviews**\n- Check tests. (C)\n",
            encoding="utf-8",
        )
        self._register(4100, "registry-name", "sid-chat")
        self._write_status("billing-api.json", {
            "session": "Billing API", "sessionId": "sid-chat",
            "updated": "2031-05-02T10:00:00-06:00",
            "scope": {"Chat": False, "reviews": True},
        })
        code, out, err = self.run_new()
        self.assertEqual(code, 10, err)
        self.assertEqual(self._bullets(out), ["- Keep status fresh. (A)", "- Check tests. (C)"])
        self.assertNotIn("Post headlines first", out)
        self.assertEqual(out.strip().splitlines()[-1], "2 lessons shown, 1 left out by scope")
        # Record is keyed on the status file's session name, not the registry name.
        self.assertEqual(len(list(self.state.glob("bulletin-*.read/billing-api.json"))), 1)

        # Turning Chat back on does not replay the hidden line because it was recorded as seen.
        self._write_status("billing-api.json", {
            "session": "Billing API", "sessionId": "sid-chat",
            "updated": "2031-05-02T10:05:00-06:00",
            "scope": {"chat": True},
        })
        code, out, _ = self.run_new()
        self.assertEqual(code, 0)
        self.assertEqual(self._bullets(out), [])
        self.assertEqual(out.strip().splitlines()[-1], "0 lessons shown, 0 left out by scope")

        # When only a hidden area has a new lesson, exit 0 and still record it.
        self._write_status("billing-api.json", {
            "session": "Billing API", "sessionId": "sid-chat",
            "updated": "2031-05-02T10:10:00-06:00",
            "scope": {"chat": False},
        })
        self.assertEqual(self.run_cmd("add", "--area", "Chat", "Thread details.", "--by", "B")[0], 0)
        code, out, _ = self.run_new()
        self.assertEqual(code, 0)
        self.assertEqual(self._bullets(out), [])
        self.assertEqual(out.strip().splitlines()[-1], "0 lessons shown, 1 left out by scope")

    def test_new_uses_reader_name_and_scope_from_the_newest_status(self):
        self._register(4100, "Docs Site", "sid-docs")
        self._write_status("alpha.json", {"session": "Alpha", "sessionId": "sid-docs",
                                          "updated": "2031-05-02T09:00:00Z"})
        self._write_status("zebra.json", {"session": "Zebra", "sessionId": "sid-docs",
                                          "updated": "2031-05-02T10:00:00Z", "scope": {"release work": False}})
        code, out, err = self.run_new("--peek", "--json")
        self.assertEqual(code, 10, err)
        self.assertEqual([lesson["area"] for lesson in json.loads(out)], ["Everyone", "Everyone"])
        self.assertIn("Zebra", err)

    def test_scope_carries_to_a_new_session_id_before_its_first_status_write(self):
        """A /clear keeps the name but starts a new session id; the stopped file's scope still applies."""
        self.file.write_text(
            "# Lessons bulletin\n\n## 2031-05-02\n\n**Everyone**\n- Keep status fresh. (A)\n\n"
            "**Chat**\n- Post headlines first. (B)\n", encoding="utf-8")
        self._register(4100, "Billing", "sid-s1")
        self._write_status("billing.json", {"session": "Billing", "sessionId": "sid-s1",
                                             "updated": "2031-05-02T10:00:00-06:00", "scope": {"chat": False}})
        self.assertEqual(self.run_new()[0], 10)
        self.assertEqual(self.run_cmd("add", "--area", "Chat", "Second chat lesson.", "--by", "B")[0], 0)
        self._register(4100, "Billing", "sid-s2")
        code, out, err = self.run_new()
        self.assertEqual(code, 0, err)
        self.assertEqual(self._bullets(out), [])
        self.assertEqual(out.strip().splitlines()[-1], "0 lessons shown, 1 left out by scope")

    def test_scope_of_another_live_session_under_the_name_is_not_used(self):
        self.file.write_text(
            "# Lessons bulletin\n\n## 2031-05-02\n\n**Chat**\n- Post headlines first. (B)\n", encoding="utf-8")
        self._register(4100, "Billing", "sid-s2")
        self._register(os.getpid(), "Billing elsewhere", "sid-s1")
        self._write_status("billing.json", {"session": "Billing", "sessionId": "sid-s1",
                                             "updated": "2031-05-02T10:00:00-06:00", "scope": {"chat": False}})
        code, out, err = self.run_new()
        self.assertEqual(code, 10, err)
        self.assertEqual(self._bullets(out), ["- Post headlines first. (B)"])

    def test_everyone_and_no_area_are_never_hidden(self):
        self.file.write_text(
            "# Lessons bulletin\n\n## 2031-05-02\n\n- Bare lesson with no area. (A)\n\n"
            "**Everyone**\n- For everyone. (B)\n\n**Chat**\n- Chat only. (C)\n",
            encoding="utf-8",
        )
        self._register(4100, "Docs Site", "sid-ev")
        self._write_status("docs-site.json", {
            "session": "Docs Site", "sessionId": "sid-ev",
            "updated": "2031-05-02T10:00:00-06:00",
            "scope": {"everyone": False, "chat": False, "": False},
        })
        code, out, err = self.run_new()
        self.assertEqual(code, 10, err)
        self.assertEqual(self._bullets(out), ["- Bare lesson with no area. (A)", "- For everyone. (B)"])
        self.assertEqual(out.strip().splitlines()[-1], "2 lessons shown, 1 left out by scope")

    def test_same_reader_name_under_new_session_id_keeps_its_record(self):
        self._register(4100, "old-reg", "sid-old")
        self._write_status("release-notes.json", {
            "session": "Release Notes", "sessionId": "sid-old",
            "updated": "2031-05-02T10:00:00-06:00",
        })
        self.assertEqual(self.run_new()[0], 10)

        # New session id with the same reader name (even with no status file yet) keeps the record.
        self._register(4100, "Release Notes", "sid-new")
        code, out, err = self.run_new()
        self.assertEqual(code, 0, err)
        self.assertEqual(self._bullets(out), [])
        self.assertNotIn("no read record yet", err)

    def test_peek_records_nothing(self):
        self._register(4100, "Docs Site", "sid-peek")
        code, out, err = self.run_new("--peek")
        self.assertEqual(code, 10, err)
        self.assertIn("newest dated section", err)
        self.assertEqual(len(self._bullets(out)), 3)
        self.assertEqual(list(self.state.glob("bulletin-*.read")), [])

        # Without --peek, it still sees the newest section and now records it.
        code, out, err = self.run_new()
        self.assertEqual(code, 10, err)
        self.assertEqual(len(self._bullets(out)), 3)
        self.assertEqual(len(list(self.state.glob("bulletin-*.read/docs-site.json"))), 1)

        # Adding a lesson then peeking leaves it unseen for the next real run.
        self.assertEqual(self.run_cmd("add", "--area", "Reviews", "Peeked once.", "--by", "S")[0], 0)
        code, out, _ = self.run_new("--peek")
        self.assertEqual(code, 10)
        self.assertEqual(self._bullets(out), ["- Peeked once. (S)"])
        code, out, _ = self.run_new()
        self.assertEqual(code, 10)
        self.assertEqual(self._bullets(out), ["- Peeked once. (S)"])
        self.assertEqual(self.run_new()[0], 0)

    def test_new_json_respects_scope(self):
        self.file.write_text(
            "# Lessons bulletin\n\n## 2031-05-02\n\n**Everyone**\n- Keep it short. (A)\n\n"
            "**Chat**\n- Hidden line. (B)\n",
            encoding="utf-8",
        )
        self._register(4100, "Docs Site", "sid-json")
        self._write_status("docs-site.json", {
            "session": "Docs Site", "sessionId": "sid-json",
            "updated": "2031-05-02T10:00:00-06:00",
            "scope": {"chat": False},
        })
        code, out, err = self.run_new("--json")
        self.assertEqual(code, 10, err)
        self.assertEqual(json.loads(out), [{"date": "2031-05-02", "area": "Everyone", "line": "- Keep it short. (A)"}])
        code, out, _ = self.run_new("--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), [])


if __name__ == "__main__":
    unittest.main()
