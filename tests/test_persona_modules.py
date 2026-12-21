"""Persona module contract tests using executable files in a private temp tree."""
import errno
import io
import fcntl
import grp
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fleetwatch import persona
from tests import shared_executables


class PersonaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(os.path.realpath(self.tmp.name))
        self.config = self.root / "config"
        self.state = self.root / "state"
        self.config.mkdir(mode=0o700)
        (self.config / "persona").mkdir(mode=0o700)
        source = (Path(__file__).parent / "persona_fixtures" / "scenario.py").read_text()
        self.module = shared_executables.script("persona/scenario.py",
                        source.replace("#!/usr/bin/env python3", "#!" + sys.executable, 1))
        self.addCleanup(self.restore_module_mode)
        self.scenario = self.root / "scenario.json"
        self.set_case(lines=[{"id": "item", "key": "a", "summary": "hello"}])
        self.write_config()
        self.env = patch.dict(os.environ, {"FLEETWATCH_CONFIG_DIR": str(self.config),
                                          "XDG_STATE_HOME": str(self.state),
                                          "XDG_DATA_HOME": str(self.root / "data"),
                                          "FLEETWATCH_SESSIONS_DIR": str(self.root / "sessions"),
                                          "FLEETWATCH_STATUS_DIR": str(self.root / "status"),
                                          "HOME": str(self.root / "home")})
        self.env.start()
        self.addCleanup(self.env.stop)

    def restore_module_mode(self):
        if self.module.exists() and stat.S_IMODE(self.module.stat().st_mode) != 0o700:
            shared_executables.set_mode(self.module, 0o700)

    def second_module(self):
        return shared_executables.script("persona/second.py", self.module.read_text())

    def set_case(self, **case):
        self.scenario.write_text(json.dumps(case))

    def write_config(self, top="", module_extra="", second=None, path=None):
        target = path or self.module
        text = f'{top}\n[[module]]\nid = "one"\npath = "{target}"\nargs = ["{self.scenario}"]\n{module_extra}\n'
        if second:
            text += f'\n[[module]]\nid = "two"\npath = "{second}"\nargs = ["{self.scenario}"]\n'
        file = self.config / "persona" / "daily.toml"
        file.write_text(text)
        file.chmod(0o600)
        return file

    def call(self, *args, engine=persona):
        out, err = io.StringIO(), io.StringIO()
        code = engine.main(list(args), out, err)
        return code, out.getvalue(), err.getvalue()

    def test_check_commit_quiet_and_pending(self):
        self.assertEqual((10, "NEW one item hello\n"), self.call("check", "daily")[:2])
        self.assertEqual(10, self.call("check", "daily")[0])
        self.assertEqual(0, self.call("commit", "daily")[0])
        code, output, _ = self.call("check", "daily")
        self.assertEqual(0, code)
        self.assertIn("QUIET daily", output)
        self.assertEqual(0, self.call("commit", "daily")[0])
        self.assertEqual(2, self.call("commit", "daily")[0])

    @property
    def check_record(self):
        return self.state / "fleetwatch" / "persona" / "daily" / "last-check.json"

    def put_check_record(self, **fields):
        value = {"v": 1, "at": "2026-01-01T00:00:00Z", "result": "quiet", "failed": []}
        value.update(fields)
        self.check_record.parent.mkdir(parents=True, exist_ok=True)
        self.check_record.write_text(json.dumps(value))

    def test_check_record_stores_module_failure_under_lock(self):
        self.set_case(lines=[], exit=1, stderr="\x1b[31mrequest failed\x1b[0m " + "x" * 200)
        atomic = persona._atomic

        def check_lock(path, value):
            if Path(path) == self.check_record:
                with self.check_record.with_name("lock").open() as lock:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return atomic(path, value)

        with patch.object(persona, "_atomic", side_effect=check_lock):
            self.assertEqual(2, self.call("check", "daily")[0])
        record = json.loads(self.check_record.read_text())
        self.assertEqual({"v", "at", "result", "failed"}, set(record))
        self.assertEqual(1, record["v"])
        self.assertRegex(record["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual("failed", record["result"])
        prefix = "exit 1: request failed "
        self.assertEqual([{"module": "one", "reason": prefix + "x" * (120 - len(prefix))}], record["failed"])
        self.assertEqual(0o600, stat.S_IMODE(self.check_record.stat().st_mode))

    def test_clean_check_overwrites_failed_record(self):
        for result, case, code in (("quiet", [], 0), ("changes", [{"id": "item"}], 10)):
            with self.subTest(result=result):
                self.put_check_record(result="failed", failed=[{"module": "one", "reason": "failure"}])
                self.set_case(lines=case)
                self.assertEqual(code, self.call("check", "daily")[0])
                record = json.loads(self.check_record.read_text())
                self.assertEqual((result, []), (record["result"], record["failed"]))
                self.assertNotEqual("2026-01-01T00:00:00Z", record["at"])

    def test_check_records_module_trust_refusal_only(self):
        config = self.write_config()
        shared_executables.set_mode(self.module, 0o600)
        self.assertIn("FAIL trust one", self.call("commit", "daily")[1])
        self.assertFalse(self.check_record.exists())
        with patch.object(persona.os, "geteuid", return_value=0):
            self.assertIn("refusing to run modules as root", self.call("check", "daily")[1])
        self.assertFalse(self.check_record.exists())
        config.chmod(0o622)
        self.assertIn("FAIL trust config", self.call("check", "daily")[1])
        self.assertFalse(self.check_record.exists())
        config.chmod(0o600)
        self.assertIn("FAIL trust one", self.call("check", "daily")[1])
        record = json.loads(self.check_record.read_text())
        self.assertEqual("failed", record["result"])
        self.assertEqual("trust", record["failed"][0]["module"])

    def test_long_module_path_keeps_trust_cause_in_failure_record(self):
        folder = self.root / ("long-directory-" * 9)
        folder.mkdir(mode=0o700)
        module = folder / "module.py"
        shutil.copyfile(self.module, module)
        module.chmod(0o600)
        self.write_config(path=module)
        code, output, _ = self.call("check", "daily")
        self.assertEqual(2, code)
        self.assertIn("not executable by owner", output)
        failure, = json.loads(self.check_record.read_text())["failed"]
        self.assertEqual("trust", failure["module"])
        self.assertTrue(failure["reason"].startswith("not executable by owner"), failure)

    def test_pending_directory_still_records_failed_check(self):
        self.put_check_record()
        pending = self.check_record.with_name("one.pending.json")
        pending.mkdir()
        code, output, _ = self.call("check", "daily")
        self.assertEqual(2, code)
        self.assertIn("FAIL one (cannot write pending", output)
        self.assertNotIn("NEW ", output)
        self.assertTrue(pending.is_dir())
        self.assertFalse(pending.with_name("one.pending-summaries.json").exists())
        record = json.loads(self.check_record.read_text())
        self.assertEqual("failed", record["result"])
        failure, = record["failed"]
        self.assertEqual("one", failure["module"])
        self.assertIn("cannot write pending", failure["reason"])

    def test_state_folders_files_and_lock_refuse_unsafe_entries(self):
        self.assertEqual(10, self.call("check", "daily")[0])
        self.assertEqual(0, self.call("commit", "daily")[0])
        folder = self.check_record.parent
        paths = (folder.parent.parent, folder.parent, folder, folder / "modules", folder / "modules" / "one", folder / "lock",
                 folder / "one.baseline.json", folder / "one.summaries.json", self.check_record)
        lstat = os.lstat
        wrong_uid = os.geteuid() + 1
        for path in paths:
            with self.subTest(path=path.name, problem="symbolic link"):
                saved = path.with_name(path.name + ".saved")
                path.rename(saved)
                path.symlink_to(saved)
                try:
                    code, output, _ = self.call("check", "daily")
                    self.assertEqual(2, code)
                    self.assertIn("symbolic link", output)
                    self.assertTrue(path.is_symlink())
                finally:
                    path.unlink()
                    saved.rename(path)
            with self.subTest(path=path.name, problem="group or world writable"):
                mode = stat.S_IMODE(path.stat().st_mode)
                path.chmod(mode | stat.S_IWGRP)
                try:
                    code, output, _ = self.call("check", "daily")
                    self.assertEqual(2, code)
                    self.assertIn("group or world writable", output)
                    self.assertEqual(mode | stat.S_IWGRP, stat.S_IMODE(path.stat().st_mode))
                finally:
                    path.chmod(mode)

            def other_owner(candidate, *args, **kwargs):
                result = lstat(candidate, *args, **kwargs)
                if Path(candidate) == path:
                    return SimpleNamespace(st_mode=result.st_mode, st_uid=wrong_uid)
                return result

            with self.subTest(path=path.name, problem="wrong owner"):
                with patch.object(persona.os, "lstat", side_effect=other_owner):
                    code, output, _ = self.call("check", "daily")
                self.assertEqual(2, code)
                self.assertIn("wrong owner", output)

    def test_state_checks_membership_of_a_group_writable_home(self):
        home = Path(os.environ["HOME"])
        home.mkdir()
        home.chmod(0o775)
        gid = home.stat().st_gid
        owner = SimpleNamespace(pw_name="qzvex", pw_uid=os.geteuid(), pw_gid=gid, pw_dir=str(home))
        peer = SimpleNamespace(pw_name="zqvut", pw_uid=os.geteuid() + 1, pw_gid=gid)
        check = home / ".local/state/fleetwatch/persona/daily/last-check.json"
        for name, members, accounts, expected in (
            ("staff", [], [owner, peer], 2),
            ("staff", [peer.pw_name], [owner], 2),
            (owner.pw_name, [], [owner], 10),
        ):
            group = grp.struct_group((name, "", gid, members))
            with self.subTest(members=members, accounts=accounts), patch.dict(os.environ), \
                    patch.object(persona.pwd, "getpwuid", return_value=owner), \
                    patch.object(persona.pwd, "getpwall", return_value=accounts), \
                    patch("grp.getgrgid", return_value=group), patch.object(os, "getgid", return_value=gid):
                del os.environ["XDG_STATE_HOME"]
                code, output, _ = self.call("check", "daily")
                self.assertEqual(code, expected, output)
                if expected == 2:
                    self.assertIn("group or world writable", output)
                    self.assertFalse(check.exists())
                else:
                    self.assertTrue(check.is_file())

    def test_state_refuses_a_world_writable_ancestor_without_sticky_bit(self):
        self.state.mkdir()
        self.state.chmod(0o777)
        code, output, _ = self.call("check", "daily")
        self.assertEqual(code, 2, output)
        self.assertIn("group or world writable", output)
        self.assertFalse(self.check_record.exists())
        self.state.chmod(0o1777)
        code, output, _ = self.call("check", "daily")
        self.assertEqual(code, 10, output)

    def test_state_refuses_an_ancestor_writable_by_another_group(self):
        self.state.mkdir()
        self.state.chmod(0o775)
        lstat = os.lstat

        def other_group(path, *args, **kwargs):
            st = lstat(path, *args, **kwargs)
            if Path(path) == self.state:
                return SimpleNamespace(st_mode=st.st_mode, st_uid=st.st_uid, st_gid=os.getgid() + 1)
            return st

        with patch.object(persona.os, "lstat", side_effect=other_group):
            code, output, _ = self.call("check", "daily")
        self.assertEqual(code, 2, output)
        self.assertIn("group or world writable", output)
        self.assertFalse(self.check_record.exists())

    def test_state_accepts_a_symlinked_ancestor_and_checks_its_target(self):
        target = self.root / "shared" / "state"
        target.mkdir(parents=True)
        self.state.symlink_to(target, target_is_directory=True)
        code, output, _ = self.call("check", "daily")
        self.assertEqual(code, 10, output)
        self.assertTrue(self.check_record.is_file())
        target.parent.chmod(0o777)
        code, output, _ = self.call("check", "daily")
        self.assertEqual(code, 2, output)
        self.assertIn("group or world writable", output)

    def test_board_refuses_state_record_and_baseline_through_an_unsafe_folder(self):
        self.assertEqual(10, self.call("check", "daily")[0])
        self.assertEqual(0, self.call("commit", "daily")[0])
        folder = self.check_record.parent
        now = datetime.now().timestamp()
        self.assertEqual("record", persona.board_health(now)["daily"]["source"])
        folder.chmod(0o770)
        health = persona.board_health(now)["daily"]
        self.assertTrue(health["bad_record"])
        self.assertIsNone(health["source"])

    def test_commit_refuses_unsafe_pending_without_acknowledging(self):
        log = self.root / "actions"
        self.set_case(lines=[{"id": "item"}, {"mark": "cursor"}], log=str(log))
        self.assertEqual(10, self.call("check", "daily")[0])
        pending = self.check_record.with_name("one.pending.json")
        saved = pending.with_name("saved.json")
        pending.rename(saved)
        pending.symlink_to(saved)
        before = log.read_bytes()
        code, output, _ = self.call("commit", "daily")
        self.assertEqual(2, code)
        self.assertIn("symbolic link", output)
        self.assertEqual(before, log.read_bytes())
        self.assertTrue(pending.is_symlink())

    def test_busy_check_leaves_record_alone(self):
        self.assertEqual(10, self.call("check", "daily")[0])
        original = self.check_record.read_bytes()
        with self.check_record.with_name("lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertIn("FAIL lock", self.call("check", "daily")[1])
            self.assertEqual(original, self.check_record.read_bytes())
            shared_executables.set_mode(self.module, 0o600)
            self.assertIn("FAIL trust one", self.call("check", "daily")[1])
            self.assertEqual(original, self.check_record.read_bytes())
            self.check_record.unlink()
            self.assertIn("FAIL trust one", self.call("check", "daily")[1])
            self.assertFalse(self.check_record.exists())
            shared_executables.set_mode(self.module, 0o700)
            self.assertIn("FAIL lock", self.call("check", "daily")[1])
            self.assertFalse(self.check_record.exists())

    def test_check_record_write_error_preserves_cli_result(self):
        atomic = persona._atomic

        def refuse_record(path, value):
            if Path(path) == self.check_record:
                raise OSError("cannot write check record")
            return atomic(path, value)

        for case in ({"lines": []}, {"lines": [{"id": "item"}]}, {"exit": 1}):
            with self.subTest(case=case):
                self.set_case(**case)
                expected = self.call("check", "daily")
                record = self.check_record.read_bytes()
                with patch.object(persona, "_atomic", side_effect=refuse_record):
                    self.assertEqual(expected, self.call("check", "daily"))
                self.assertEqual(record, self.check_record.read_bytes())
        shared_executables.set_mode(self.module, 0o600)
        expected = self.call("check", "daily")
        with patch.object(persona, "_atomic", side_effect=refuse_record):
            self.assertEqual(expected, self.call("check", "daily"))

    def test_board_health_rejects_untrusted_record(self):
        self.put_check_record()
        target = self.check_record.with_name("other.json")
        self.check_record.rename(target)
        self.check_record.symlink_to(target)
        invalid = {"modules": 1, "problem": None, "checked": None, "source": None,
                   "failed": [], "bad_record": True}
        self.assertEqual({"daily": invalid}, persona.board_health(0))
        self.check_record.unlink()
        self.check_record.write_bytes(target.read_bytes() + b" " * (64 * 1024))
        self.assertEqual({"daily": invalid}, persona.board_health(0))
        self.check_record.unlink()
        os.mkfifo(self.check_record)
        self.assertEqual({"daily": invalid}, persona.board_health(0))
        self.check_record.unlink()
        for fields in ({"v": True}, {"at": "2026-02-30T00:00:00Z"}, {"extra": 1},
                       {"result": "bad"}, {"result": "failed"},
                       {"failed": [{"module": "one", "reason": "ignored"}]},
                       {"result": "failed", "failed": [{"module": "bad name", "reason": "broken"}]},
                       {"result": "failed", "failed": [{"module": "one", "reason": "x" * 121}]},
                       {"result": "failed", "failed": [{"module": "one", "reason": "bad"}] * 34}):
            with self.subTest(fields=fields):
                self.put_check_record(**fields)
                self.assertEqual({"daily": invalid}, persona.board_health(0))
        self.check_record.write_bytes(b"\xff")
        self.assertEqual({"daily": invalid}, persona.board_health(0))
        with patch.object(persona.os, "listdir", side_effect=PermissionError("denied")):
            self.assertEqual({}, persona.board_health(0))

    def test_board_health_recleans_hostile_failure_reason(self):
        reason = "\x1b[31mrequest\u202e\u2028failed\x1b[0m\u200d\x00\x85again"
        self.put_check_record(result="failed", failed=[{"module": "one", "reason": reason}])
        health = persona.board_health(datetime.fromisoformat("2026-01-01T00:00:00Z").timestamp())["daily"]
        self.assertEqual([("one", "request failed again")], health["failed"])
        self.assertEqual("record", health["source"])
        self.assertEqual(datetime.fromisoformat("2026-01-01T00:00:00Z").timestamp(), health["checked"])
        self.assertFalse(health["bad_record"])

    def test_board_health_is_read_only_and_reports_config_problems(self):
        broken = self.config / "persona" / "broken.toml"
        broken.write_text("[[module")
        broken.chmod(0o600)
        with (patch.object(subprocess, "Popen", side_effect=AssertionError("spawned a process")) as spawn,
              patch.object(persona, "run_module", side_effect=AssertionError("ran a module")) as run,
              patch.object(persona, "build_env", side_effect=AssertionError("built a module environment")) as env):
            health = persona.board_health(0)
            self.assertEqual({"daily", "broken"}, set(health))
            self.assertEqual({"modules": 1, "problem": None, "checked": None, "source": None,
                              "failed": [], "bad_record": False}, health["daily"])
            self.assertIsNone(health["broken"]["modules"])
            self.assertIn("Expected ']]'", health["broken"]["problem"])
            shared_executables.set_mode(self.module, 0o600)
            refused = persona.board_health(0)["daily"]
            self.assertEqual(1, refused["modules"])
            self.assertIn("not executable", refused["problem"])
            spawn.assert_not_called()
            run.assert_not_called()
            env.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_board_health_falls_back_to_newest_baseline(self):
        now = datetime.fromisoformat("2026-01-03T00:00:00Z").timestamp()
        self.write_config(second=self.module)
        self.check_record.parent.mkdir(parents=True)
        for filename, at in (("one.baseline.json", "2026-01-03T00:00:00Z"),
                             ("two.baseline.json", "2026-01-02T00:00:00Z"),
                             ("two.pending.json", "2026-01-04T00:00:00Z")):
            self.check_record.with_name(filename).write_text(json.dumps({"v": 1, "checked_at": at, "items": {}}))
        for bad_record in (False, True):
            with self.subTest(bad_record=bad_record):
                if bad_record:
                    self.check_record.write_text("broken")
                self.assertEqual({"modules": 2, "problem": None,
                                  "checked": datetime.fromisoformat("2026-01-03T00:00:00Z").timestamp(),
                                  "source": "baseline", "failed": [], "bad_record": bad_record},
                                 persona.board_health(now)["daily"])
        self.put_check_record()
        health = persona.board_health(now)["daily"]
        self.assertEqual("record", health["source"])
        self.assertEqual(datetime.fromisoformat("2026-01-01T00:00:00Z").timestamp(), health["checked"])

    def test_unreadable_config_reports_cause_and_path_tail(self):
        cfg = self.root / ("long-directory-" * 8) / "config"
        cfg.parent.mkdir(mode=0o700)
        self.config.rename(cfg)
        path = cfg / "persona" / "daily.toml"
        with (patch.dict(os.environ, {"FLEETWATCH_CONFIG_DIR": str(cfg)}),
              patch.object(persona, "open", create=True,
                           side_effect=PermissionError(errno.EACCES, "Permission denied", str(path)))):
            health = persona.board_health(0)["daily"]
        self.assertEqual(health["problem"], "Permission denied (…/persona/daily.toml)")

    def test_board_health_limits_future_check_timestamps(self):
        now = datetime.fromisoformat("2026-01-01T00:00:00Z").timestamp()
        for source in ("record", "baseline"):
            for offset in (300, 301):
                with self.subTest(source=source, offset=offset):
                    at = f"2026-01-01T00:05:{offset - 300:02d}Z"
                    if source == "record":
                        self.put_check_record(at=at)
                    else:
                        self.check_record.with_name("one.baseline.json").write_text(
                            json.dumps({"v": 1, "checked_at": at, "items": {}}))
                    health = persona.board_health(now)["daily"]
                    self.assertEqual(health["bad_record"], offset > 300)
                    self.assertEqual(health["checked"], now + offset if offset == 300 else None)
                    self.assertEqual(health["source"], source if offset == 300 else None)
            if source == "record":
                self.check_record.unlink()

    def test_changed_gone_and_summary_only_change(self):
        self.call("check", "daily")
        self.call("commit", "daily")
        self.set_case(lines=[{"id": "item", "key": "a", "summary": "different"}])
        self.assertEqual(0, self.call("check", "daily")[0])
        self.set_case(lines=[{"id": "item", "key": "b", "summary": "changed"}])
        self.assertIn("CHANGED one item changed", self.call("check", "daily")[1])
        self.set_case(lines=[])
        self.assertIn("GONE one item", self.call("check", "daily")[1])
        self.write_config(module_extra="report_gone = false")
        self.assertEqual(0, self.call("check", "daily")[0])

    def test_changed_shows_committed_summary(self):
        self.call("check", "daily")
        self.call("commit", "daily")
        self.set_case(lines=[{"id": "item", "key": "b", "summary": "head new, 2 comments"}])
        self.assertEqual("CHANGED one item head new, 2 comments (was: hello)\n",
                         self.call("check", "daily")[1])

    def test_downgrade_reads_baseline_and_pending(self):
        git = shutil.which("git")
        if git is None:
            self.skipTest("needs git and the v1.3.0 tag")
        source = subprocess.run([git, "show", "v1.3.0:fleetwatch/persona.py"],
                                cwd=Path(__file__).resolve().parent, capture_output=True, timeout=10)
        if source.returncode:
            self.skipTest("needs v1.3.0:fleetwatch/persona.py")
        path = self.root / "persona_130.py"
        path.write_bytes(source.stdout)
        spec = importlib.util.spec_from_file_location("fleetwatch.persona_130", path)
        old = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(old)

        self.assertEqual(self.call("check", "daily")[:2], (10, "NEW one item hello\n"))
        self.assertEqual(self.call("commit", "daily")[0], 0)
        self.set_case(lines=[{"id": "item", "key": "b", "summary": "new state"}, {"mark": "cursor"}])
        self.assertEqual(self.call("check", "daily", engine=old)[:2], (10, "CHANGED one item new state\n"))
        code, output, _ = self.call("show", "daily", engine=old)
        self.assertEqual(code, 0, output)
        self.assertRegex(output, r"baseline [0-9-]+T[0-9:]+Z trust ok")
        # Let 1.3.0 commit the pending snapshot written by 1.3.1, including its mark.
        self.assertEqual(self.call("check", "daily")[0], 10)
        code, output, _ = self.call("commit", "daily", engine=old)
        self.assertEqual(code, 0, output)
        self.assertIn("COMMITTED one", output)
        self.set_case(lines=[{"id": "item", "key": "c", "summary": "after downgrade"}])
        self.assertEqual(self.call("check", "daily")[:2], (10, "CHANGED one item after downgrade\n"))

    def test_stale_or_corrupt_summary_sidecar_is_ignored(self):
        self.assertEqual(self.call("check", "daily")[0], 10)
        self.assertEqual(self.call("commit", "daily")[0], 0)
        folder = self.state / "fleetwatch" / "persona" / "daily"
        checked_at = json.loads((folder / "one.baseline.json").read_text())["checked_at"]
        sidecar = folder / "one.summaries.json"
        self.set_case(lines=[{"id": "item", "key": "c", "summary": "new state"}])
        stale = {"checked_at": checked_at, "items": {"item": {"key": persona._digest("b"), "summary": "stale"}}}
        wrong_check = {"checked_at": "2026-12-01T00:00:00Z",
                       "items": {"item": {"key": persona._digest("a"), "summary": "wrong check"}}}
        for content in (json.dumps(stale), json.dumps(wrong_check), "broken"):
            with self.subTest(content=content):
                sidecar.write_text(content)
                self.assertEqual(self.call("check", "daily")[:2], (10, "CHANGED one item new state\n"))

    def test_old_baseline_without_summaries_still_loads(self):
        self.call("check", "daily")
        self.call("commit", "daily")
        (self.state / "fleetwatch" / "persona" / "daily" / "one.summaries.json").unlink()
        self.set_case(lines=[{"id": "item", "key": "b", "summary": "new state"}])
        self.assertEqual("CHANGED one item new state\n", self.call("check", "daily")[1])

    def test_hostile_previous_summary_is_cleaned_and_capped(self):
        self.call("check", "daily")
        self.call("commit", "daily")
        sidecar = self.state / "fleetwatch" / "persona" / "daily" / "one.summaries.json"
        saved = json.loads(sidecar.read_text())
        saved["items"]["item"] = {"key": persona._digest("a"),
                                    "summary": "old\nFAIL fake\u2028\x1b[31m " + "x" * 400}
        sidecar.write_text(json.dumps(saved))
        self.set_case(lines=[{"id": "item", "key": "b", "summary": "new state"}])
        code, output, _ = self.call("check", "daily")
        self.assertEqual(10, code)
        self.assertEqual(len(output.splitlines()), 1)
        self.assertIn("(was: old FAIL fake [31m ", output)
        self.assertNotIn("\x1b", output)
        self.assertNotIn("\u2028", output)
        self.assertLessEqual(len(output), 501)
        self.assertEqual(len(output.split("(was: ", 1)[1].removesuffix(")\n")), 300)

    def test_changed_previous_summary_closes_at_output_limit(self):
        for module, item in (("one", "item"), ("m" * 64, "i" * 120)):
            with self.subTest(module=module, item=item):
                config = self.write_config()
                config.write_text(config.read_text().replace('id = "one"', f'id = "{module}"'))
                self.set_case(lines=[{"id": item, "key": "a", "summary": "x" * 300}])
                self.assertEqual(self.call("check", "daily")[0], 10)
                self.assertEqual(self.call("commit", "daily")[0], 0)
                self.set_case(lines=[{"id": item, "key": "b", "summary": "y" * 300}])
                code, output, _ = self.call("check", "daily")
                self.assertEqual(code, 10, output)
                self.assertEqual(len(output.rstrip("\n")), 500)
                self.assertRegex(output, rf"^CHANGED {module} {item} y{{297,300}} \(was: x+\)\n$")

    def test_changed_omits_previous_summary_that_cleans_to_empty(self):
        self.set_case(lines=[{"id": "item", "key": "a", "summary": "\n\t\u2028\x1b"}])
        self.assertEqual(self.call("check", "daily")[0], 10)
        self.assertEqual(self.call("commit", "daily")[0], 0)
        self.set_case(lines=[{"id": "item", "key": "b", "summary": "new state"}])
        self.assertEqual(self.call("check", "daily")[:2], (10, "CHANGED one item new state\n"))

    def test_config_rejections(self):
        for top, extra, path in [
            ("surprise = true", "", None), ("", "surprise = true", None),
            ("", "id = \"other\"", None), ("", "env_pass = [\"PATH\"]", None),
            ("", "env_pass = [\"LD_PRELOAD\"]", None), ("", "env_pass = [\"PYTHONPATH\"]", None),
            ("", "", "relative.py"), ("", "", "$HOME/module.py")]:
            self.write_config(top=top, module_extra=extra, path=path)
            code, output, _ = self.call("check", "daily")
            self.assertEqual(2, code)
            self.assertIn("FAIL config", output)
        for name in ("..", "../x", ".hidden", "a/b"):
            self.assertEqual(2, self.call("check", name)[0])
        for ident in ("..", ".hidden", "a/b"):
            config = self.write_config()
            config.write_text(config.read_text().replace('id = "one"', f'id = "{ident}"'))
            self.assertEqual(2, self.call("check", "daily")[0])
        self.write_config(top='path = ["relative"]')
        self.assertEqual(2, self.call("check", "daily")[0])
        config = self.write_config()
        config.write_text(config.read_text() + "#" * 65536)
        self.assertEqual(2, self.call("check", "daily")[0])
        self.write_config()
        (self.config / "persona" / "daily.toml").unlink()
        self.assertEqual(2, self.call("check", "daily")[0])

    def test_module_count_duplicate_and_env_names(self):
        file = self.write_config()
        block = file.read_text().split("[[module]]", 1)[1]
        file.write_text("[[module]]" + block + "[[module]]" + block)
        self.assertEqual(2, self.call("check", "daily")[0])
        file.write_text("".join(f'[[module]]\nid = "m{i}"\npath = "{self.module}"\n' for i in range(33)))
        self.assertEqual(2, self.call("check", "daily")[0])
        for name in ("HOME", "USER", "LOGNAME", "SHELL", "IFS", "ENV", "BASH_ENV", "CDPATH",
                     "DYLD_INSERT_LIBRARIES", "FLEETWATCH_STATE_DIR", "bad", "A-B"):
            self.write_config(module_extra=f'env_pass = ["{name}"]')
            self.assertEqual(2, self.call("check", "daily")[0], name)
        self.write_config(module_extra='args = ["' + 'x' * 1025 + '"]')
        self.assertEqual(2, self.call("check", "daily")[0])

    def test_deep_toml_is_config_failure_for_each_action(self):
        self.write_config(top='path = ' + '[' * 1500 + '0' + ']' * 1500)
        for action in ("check", "commit", "show"):
            with self.subTest(action=action):
                code, output, _ = self.call(action, "daily")
                self.assertEqual(2, code)
                self.assertIn("FAIL config", output)

    def test_path_entry_cannot_add_directories(self):
        self.write_config(top='path = ["/usr/bin:."]')
        code, output, _ = self.call("check", "daily")
        self.assertEqual(2, code)
        self.assertIn("FAIL config", output)

    def test_module_ids_casefold_for_duplicates(self):
        config = self.write_config()
        config.write_text(config.read_text() + f'\n[[module]]\nid = "ONE"\npath = "{self.module}"\n')
        code, output, _ = self.call("check", "daily")
        self.assertEqual(2, code)
        self.assertIn("FAIL config", output)

    def test_link_and_file_trust(self):
        second = self.second_module()
        log = self.root / "actions"
        self.set_case(log=str(log))
        alias = self.root / "module-link.py"
        alias.symlink_to(self.module)
        self.write_config(second=second, path=alias)
        self.assertIn("symbolic link", self.call("check", "daily")[1])
        self.assertFalse(log.exists())
        self.write_config(second=second)
        shared_executables.set_mode(self.module, 0o722)
        self.assertEqual(2, self.call("check", "daily")[0])
        self.assertFalse(log.exists())
        shared_executables.set_mode(self.module, 0o700)
        shared_executables.set_mode(self.module, 0o600)
        self.assertEqual(2, self.call("check", "daily")[0])
        self.assertFalse(log.exists())

    def test_parent_link_directory_file_and_sticky_ancestor(self):
        target = self.root / "real"
        target.mkdir(mode=0o700)
        (target / "module.py").write_text("not run")
        alias = self.root / "alias"
        alias.symlink_to(target, target_is_directory=True)
        self.write_config(path=alias / "module.py")
        self.assertEqual(2, self.call("check", "daily")[0])
        self.write_config()
        config = self.config / "persona" / "daily.toml"
        config.unlink()
        config.mkdir()
        self.assertEqual(2, self.call("check", "daily")[0])
        config.rmdir()
        self.write_config()
        self.root.chmod(0o1777)
        self.assertEqual(10, self.call("check", "daily")[0])

    def test_args_cwd_stdin_and_environment(self):
        inspection = self.root / "inspection.json"
        self.set_case(inspect=str(inspection))
        args = ["space here", "'quoted'", ";", "$(echo nope)", "*"]
        self.write_config(module_extra='env_pass = ["TEST_PASS"]')
        # Replace the default args line with an exact argument array.
        config = self.config / "persona" / "daily.toml"
        config.write_text(config.read_text().replace(f'args = ["{self.scenario}"]', "args = " + json.dumps([str(self.scenario), *args])))
        with patch.dict(os.environ, {"PATH": "/planted", "TEST_PASS": "yes", "TEST_CANARY": "no"}):
            code, output, _ = self.call("check", "daily")
        self.assertEqual(10, code)
        summary = json.loads(inspection.read_text())
        self.assertEqual(args, summary["argv"])
        self.assertEqual(str(self.state / "fleetwatch" / "persona" / "daily" / "modules" / "one"), summary["cwd"])
        self.assertEqual("", summary["stdin"])
        self.assertNotIn("TEST_CANARY", summary["env"])
        self.assertNotEqual("/planted", summary["env"]["PATH"])
        self.assertEqual("yes", summary["env"]["TEST_PASS"])
        self.assertNotEqual(str(self.root / "home"), summary["env"]["HOME"])
        expected = {"PATH", "HOME", "USER", "LOGNAME", "TEST_PASS", "FLEETWATCH_ACTION",
                    "FLEETWATCH_PERSONA", "FLEETWATCH_MODULE", "FLEETWATCH_STATE_DIR", "FLEETWATCH_SINCE"}
        expected.update(key for key in ("LANG", "LC_ALL", "LC_CTYPE", "TZ") if key in os.environ
                        and len(os.environ[key]) <= 64 and all(32 <= ord(c) <= 126 for c in os.environ[key]))
        self.assertEqual(expected, set(summary["env"]) - ({"__CF_USER_TEXT_ENCODING"} if sys.platform == "darwin" else set()))
        configured = persona.load_config("daily")
        built = persona.build_env(configured, configured["modules"][0], "read", summary["cwd"])
        self.assertEqual(expected - {"TEST_PASS"}, set(built))

    def test_output_parse_limits(self):
        cases = [
            [{"id": "a"}, {"id": "a"}], [{"id": ".."}], [{"id": "a", "oops": 1}],
            [{"mark": "a"}, {"mark": "b"}], ["[]"], ["{"],
            [{"id": f"i{i}"} for i in range(501)],
        ]
        for lines in cases:
            self.set_case(lines=lines)
            code, output, _ = self.call("check", "daily")
            self.assertEqual(2, code)
            self.assertIn("FAIL one", output)
        self.set_case(raw_hex="ff")
        self.assertEqual(2, self.call("check", "daily")[0])
        self.set_case(lines=[], exit=3, stderr="failure\n")
        self.assertIn("FAIL one", self.call("check", "daily")[1])
        self.set_case(lines=["[" * 1000 + "0" + "]" * 1000])
        self.assertEqual(2, self.call("check", "daily")[0])
        self.set_case(lines=[], stderr="bad\n" + "x" * 100000, exit=4)
        code, output, _ = self.call("check", "daily")
        self.assertEqual(2, code)
        self.assertIn("bad", output)
        self.assertTrue(all(len(line) <= 500 for line in output.splitlines()))
        self.set_case(lines=[{"mark": "bad\nmark"}])
        self.assertEqual(2, self.call("check", "daily")[0])
        self.set_case(signal=True)
        self.assertIn("signal", self.call("check", "daily")[1])

    def test_escaped_surrogates_fail_without_pending(self):
        pending = self.state / "fleetwatch" / "persona" / "daily" / "one.pending.json"
        for line in ({"id": "item", "summary": "bad \ud800 text"}, {"mark": "bad\udfff"}):
            with self.subTest(line=line):
                self.set_case(lines=[line])
                code, output, _ = self.call("check", "daily")
                self.assertEqual(2, code)
                self.assertIn("FAIL one (line 1: invalid text)", output)
                self.assertFalse(pending.exists())

    def test_ascii_entry_point_keeps_engine_lines(self):
        self.set_case(lines=[{"id": "item", "summary": "caf\u00e9"}])
        env = dict(os.environ, FLEETWATCH_NO_MIGRATE="1", PYTHONPATH=str(Path(__file__).parent.parent),
                   FLEETWATCH_CONFIG_DIR=str(self.config), XDG_STATE_HOME=str(self.state),
                   XDG_DATA_HOME=str(self.root / "data"), FLEETWATCH_STATUS_DIR=str(self.root / "status"),
                   FLEETWATCH_SESSIONS_DIR=str(self.root / "sessions"), HOME=str(self.root / "home"),
                   LC_ALL="en_US.US-ASCII", PYTHONIOENCODING="ascii")
        run = subprocess.run([sys.executable, "-m", "fleetwatch", "persona", "check", "daily"],
                             env=env, capture_output=True, text=True, encoding="ascii")
        self.assertEqual(10, run.returncode, run.stderr)
        self.assertTrue(run.stdout.splitlines())
        self.assertTrue(all(line.startswith(("NEW ", "CHANGED ", "GONE ", "FAIL ", "QUIET "))
                            for line in run.stdout.splitlines()))

    def test_mark_ack_retry_and_private_state(self):
        log = self.root / "actions"
        self.set_case(lines=[{"id": "a", "summary": "summary-canary"}, {"mark": "opaque"}], log=str(log), ack_fail=True)
        code, output, _ = self.call("check", "daily")
        self.assertEqual(10, code)
        self.assertEqual("read:\n", log.read_text())
        self.assertNotIn("opaque", output)
        state_files = list(self.state.rglob("*.json"))
        self.assertTrue(state_files)
        self.assertTrue(any("summary-canary" in x.read_text() for x in state_files))
        self.assertTrue(all(stat.S_IMODE(x.stat().st_mode) == 0o600 for x in state_files))
        self.assertEqual(2, self.call("commit", "daily")[0])
        self.assertEqual(2, self.call("commit", "daily")[0])
        self.set_case(lines=[{"id": "a"}, {"mark": "opaque"}], log=str(log))
        self.assertEqual(0, self.call("commit", "daily")[0])
        self.assertEqual("read:\nack:opaque\nack:opaque\nack:opaque\n", log.read_text())
        code, output, _ = self.call("check", "daily")
        self.assertEqual(0, code)
        self.assertIn("QUIET daily", output)

    def test_show_runs_nothing(self):
        log = self.root / "actions"
        self.set_case(log=str(log))
        code, output, _ = self.call("show", "daily")
        self.assertEqual(0, code)
        self.assertIn("MODULE one", output)
        self.assertFalse(log.exists())
        self.assertIn("PERSONA daily", self.call("show")[1])
        shared_executables.set_mode(self.module, 0o722)
        code, output, _ = self.call("show", "daily")
        self.assertEqual(2, code)
        self.assertIn("FAIL trust", output)

    def test_show_directory_error_is_loud(self):
        with patch("fleetwatch.persona.os.listdir", side_effect=PermissionError("denied")):
            code, output, _ = self.call("show")
        self.assertEqual(2, code)
        self.assertIn("FAIL config", output)

    def test_missing_password_record_is_failed_read(self):
        with patch("fleetwatch.persona.pwd.getpwuid", side_effect=KeyError("missing user")):
            code, output, _ = self.call("check", "daily")
        self.assertEqual(2, code)
        self.assertIn("FAIL one", output)

    def test_readme_has_module_examples(self):
        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text()
        section = readme.split("## Persona modules\n", 1)[1].split("## Session memory and search", 1)[0]
        for filename in ("gh_prs.py", "gh_closed_prs.py", "gh_ci_runs.py", "gh_outside_issues.py"):
            self.assertIn(f"| `{filename}` |", section)
        for phrase in ("author labels", "HTTP 403", "push access", "`labels`"):
            self.assertIn(phrase, section)
        self.assertIn("```python", section)

    def test_bad_module_prevents_second_module_running(self):
        second = self.second_module()
        log = self.root / "actions"
        self.set_case(log=str(log))
        shared_executables.set_mode(self.module, 0o722)
        self.write_config(second=second)
        code, output, _ = self.call("check", "daily")
        self.assertEqual(2, code)
        self.assertIn("FAIL trust one (", output)
        self.assertFalse(log.exists())

    def test_config_link_and_ancestor_refused(self):
        second = self.second_module()
        log = self.root / "actions"
        self.set_case(log=str(log))
        self.write_config(second=second)
        config = self.config / "persona" / "daily.toml"
        target = self.root / "saved.toml"
        config.rename(target)
        config.symlink_to(target)
        self.assertIn("FAIL trust config (", self.call("check", "daily")[1])
        self.assertFalse(log.exists())
        config.unlink()
        target.rename(config)
        (self.config / "persona").chmod(0o777)
        self.assertEqual(2, self.call("check", "daily")[0])
        self.assertFalse(log.exists())

    def test_trust_reason_keeps_resolved_path(self):
        long_parent = self.root / ("a" * 110)
        long_parent.mkdir(mode=0o700)
        alias = long_parent / "config"
        alias.symlink_to(self.config, target_is_directory=True)
        with patch.dict(os.environ, {"FLEETWATCH_CONFIG_DIR": str(alias)}):
            code, output, _ = self.call("check", "daily")
        self.assertEqual(2, code)
        self.assertIn("FAIL trust config (", output)
        self.assertIn("; use " + str(self.config / "persona" / "daily.toml"), output)

    def test_file_owner_and_directory_modes(self):
        second = self.second_module()
        log = self.root / "actions"
        self.set_case(log=str(log))
        self.write_config(second=second)
        with patch("fleetwatch.persona.os.geteuid", return_value=99999):
            self.assertEqual(2, self.call("check", "daily")[0])
        self.assertFalse(log.exists())
        shared_executables.set_mode(self.module, 0o777)
        self.assertEqual(2, self.call("check", "daily")[0])
        self.assertFalse(log.exists())
        shared_executables.set_mode(self.module, 0o700)
        self.root.chmod(0o777)
        self.assertEqual(2, self.call("check", "daily")[0])
        self.assertFalse(log.exists())
        self.root.chmod(0o700)
        with patch("fleetwatch.persona.os.geteuid", return_value=0):
            self.assertIn("refusing to run modules as root", self.call("check", "daily")[1])
        self.assertFalse(log.exists())

    def test_failed_read_deletes_only_its_pending(self):
        second = self.second_module()
        self.write_config(second=second)
        self.assertEqual(10, self.call("check", "daily")[0])
        first_pending = self.state / "fleetwatch" / "persona" / "daily" / "one.pending.json"
        second_pending = self.state / "fleetwatch" / "persona" / "daily" / "two.pending.json"
        self.assertTrue(first_pending.exists() and second_pending.exists())
        first_summaries = first_pending.with_name("one.pending-summaries.json")
        second_summaries = second_pending.with_name("two.pending-summaries.json")
        self.assertTrue(first_summaries.exists() and second_summaries.exists())
        # Both use the same scenario; fail just the first module.
        failed = shared_executables.script("persona/fail", "#!/bin/sh\nexit 9\n")
        self.write_config(second=second, path=failed)
        self.assertEqual(2, self.call("check", "daily")[0])
        self.assertFalse(first_pending.exists())
        self.assertTrue(second_pending.exists())
        self.assertFalse(first_summaries.exists())
        self.assertTrue(second_summaries.exists())
        self.assertEqual(0, self.call("commit", "daily")[0])

    def test_unreadable_baseline_is_failure(self):
        self.call("check", "daily")
        self.call("commit", "daily")
        base = self.state / "fleetwatch" / "persona" / "daily" / "one.baseline.json"
        base.write_text("broken")
        code, output, _ = self.call("check", "daily")
        self.assertEqual(2, code)
        self.assertIn("baseline unreadable", output)
        self.assertEqual("broken", base.read_text())

    def test_unreadable_baseline_deletes_stale_pending(self):
        self.assertEqual(10, self.call("check", "daily")[0])
        self.assertEqual(0, self.call("commit", "daily")[0])
        self.set_case(lines=[{"id": "item", "key": "b", "summary": "changed"}])
        self.assertEqual(10, self.call("check", "daily")[0])
        folder = self.state / "fleetwatch" / "persona" / "daily"
        pending = folder / "one.pending.json"
        baseline = folder / "one.baseline.json"
        self.assertTrue(pending.exists())
        baseline.write_bytes(b"broken")
        code, output, _ = self.call("check", "daily")
        self.assertEqual(2, code)
        self.assertIn("FAIL one (baseline unreadable", output)
        self.assertFalse(pending.exists())
        code, output, _ = self.call("commit", "daily")
        self.assertEqual(2, code)
        self.assertIn("KEPT one", output)
        self.assertIn("FAIL commit (nothing pending)", output)
        self.assertEqual(b"broken", baseline.read_bytes())

    def test_lock_and_modes(self):
        self.call("check", "daily")
        folder = self.state / "fleetwatch" / "persona" / "daily"
        self.assertEqual(0o700, stat.S_IMODE((self.state / "fleetwatch" / "persona").stat().st_mode))
        self.assertEqual(0o700, stat.S_IMODE(folder.stat().st_mode))
        self.assertEqual(0o700, stat.S_IMODE((folder / "modules").stat().st_mode))
        self.assertEqual(0o700, stat.S_IMODE((folder / "modules" / "one").stat().st_mode))
        with (folder / "lock").open("r") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertIn("FAIL lock", self.call("check", "daily")[1])

    def test_output_controls_are_one_line(self):
        controls = "".join(chr(x) for x in list(range(32)) + list(range(127, 160)))
        controls += "\u2028\u2029\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\u200e\u200f\ufeff"
        self.set_case(lines=[{"id": "x", "summary": "forged\nFAIL x\nQUIET" + controls}])
        code, output, _ = self.call("check", "daily")
        self.assertEqual(10, code)
        self.assertEqual(output.split("\n"), output.splitlines() + [""])
        self.assertTrue(all(line.startswith("NEW one ") for line in output.splitlines()))
        self.assertTrue(all(len(line) <= 500 for line in output.splitlines()))

    def test_output_cap_and_timeout(self):
        self.set_case(spin=True)
        code, output, _ = self.call("check", "daily")
        self.assertEqual(2, code)
        self.assertIn("1 MiB", output)
        self.write_config(module_extra="timeout_s = 1")
        child_pid = self.root / "child.pid"
        self.set_case(sleep_child=str(child_pid), sleep=60)
        code, output, _ = self.call("check", "daily")
        self.assertEqual(2, code)
        self.assertIn("timed out", output)
        self.assertTrue(child_pid.exists())
        with self.assertRaises(ProcessLookupError):
            os.kill(int(child_pid.read_text()), 0)

    def test_named_commit_and_missing_pending(self):
        second = self.second_module()
        self.write_config(second=second)
        self.assertEqual(2, self.call("commit", "daily")[0])
        self.assertEqual(10, self.call("check", "daily")[0])
        code, output, _ = self.call("commit", "daily", "one")
        self.assertEqual(0, code)
        self.assertIn("COMMITTED one", output)
        self.assertNotIn("COMMITTED two", output)
        self.assertEqual(2, self.call("commit", "daily", "missing")[0])

    def test_commit_read_ids_follow_each_module_in_order(self):
        second = self.second_module()
        self.write_config(second=second)
        self.set_case(modules={
            "one": {"lines": [{"id": "a"}, {"id": "b"}, {"mark": "first"}], "capture_read": True},
            "two": {"lines": [{"id": "c"}, {"id": "d"}, {"mark": "second"}], "capture_read": True},
        })
        self.assertEqual(10, self.call("check", "daily")[0])
        code, output, _ = self.call("commit", "daily", "two", "one", "--read", "d,a", "--read", "c,b")
        self.assertEqual(0, code, output)
        folders = self.check_record.parent / "modules"
        self.assertEqual({"present": True, "value": "a,b"}, json.loads((folders / "one" / "read.json").read_text()))
        self.assertEqual({"present": True, "value": "d,c"}, json.loads((folders / "two" / "read.json").read_text()))

    def test_commit_read_accepts_gone_baseline_id_without_acking_it(self):
        self.set_case(lines=[{"id": "gone"}, {"mark": "first"}], capture_read=True)
        self.assertEqual(10, self.call("check", "daily")[0])
        self.assertEqual(0, self.call("commit", "daily")[0])
        self.set_case(lines=[{"mark": "second"}], capture_read=True)
        code, output, _ = self.call("check", "daily")
        self.assertEqual(10, code, output)
        self.assertIn("GONE one gone", output)
        code, output, _ = self.call("commit", "daily", "--read", "gone")
        self.assertEqual(0, code, output)
        read = self.check_record.parent / "modules" / "one" / "read.json"
        self.assertEqual("", json.loads(read.read_text())["value"])

    def test_commit_read_retry_after_partial_commit(self):
        second = self.second_module()
        self.write_config(second=second)
        self.set_case(modules={
            "one": {"lines": [{"id": "a"}, {"mark": "first"}], "capture_read": True,
                    "ack_fail": True},
            "two": {"lines": [{"id": "b"}, {"mark": "second"}], "capture_read": True},
        })
        self.assertEqual(10, self.call("check", "daily")[0])
        self.assertEqual(2, self.call("commit", "daily", "--read", "a,b")[0])
        self.set_case(modules={
            "one": {"lines": [{"id": "a"}, {"mark": "first"}], "capture_read": True},
            "two": {"lines": [{"id": "b"}, {"mark": "second"}], "capture_read": True},
        })
        read_two = self.check_record.parent / "modules" / "two" / "read.json"
        read_two.unlink()
        code, output, _ = self.call("commit", "daily", "--read", "a,b")
        self.assertEqual(0, code, output)
        self.assertEqual("a", json.loads((self.check_record.parent / "modules" / "one" / "read.json").read_text())["value"])
        self.assertFalse(read_two.exists())

    def test_commit_read_deduplicates_in_first_seen_order(self):
        self.set_case(lines=[{"id": "a"}, {"id": "b"}, {"mark": "first"}], capture_read=True)
        self.assertEqual(10, self.call("check", "daily")[0])
        code, output, _ = self.call("commit", "daily", "--read", "b,a,b", "--read", "a")
        self.assertEqual(0, code, output)
        read = self.check_record.parent / "modules" / "one" / "read.json"
        self.assertEqual("b,a", json.loads(read.read_text())["value"])

    def test_commit_read_refuses_oversized_module_value(self):
        ids = [f"id-{i:04d}-" + "x" * 112 for i in range(550)]
        pending = {"v": 1, "checked_at": "2026-01-01T00:00:00Z",
                   "items": {ident: "0" * 16 for ident in ids}, "mark": "first"}
        with patch.object(persona, "_load", return_value=pending):
            code, output, _ = self.call("commit", "daily", "--read", ",".join(ids))
        self.assertEqual(2, code, output)
        self.assertIn("64 KiB", output)
        self.assertFalse((self.check_record.parent / "one.baseline.json").exists())

    def test_unknown_read_id_refuses_all_acks_and_preserves_baselines(self):
        second = self.second_module()
        self.write_config(second=second)
        self.set_case(modules={
            "one": {"lines": [{"id": "a"}, {"mark": "first"}], "capture_read": True},
            "two": {"lines": [{"id": "b"}, {"mark": "second"}], "capture_read": True},
        })
        self.assertEqual(10, self.call("check", "daily")[0])
        self.assertEqual(0, self.call("commit", "daily")[0])
        self.set_case(modules={
            "one": {"lines": [{"id": "a", "key": "next"}, {"mark": "first"}], "capture_read": True},
            "two": {"lines": [{"id": "b", "key": "next"}, {"mark": "second"}], "capture_read": True},
        })
        self.assertEqual(10, self.call("check", "daily")[0])
        folder = self.check_record.parent
        baselines = {ident: (folder / f"{ident}.baseline.json").read_bytes() for ident in ("one", "two")}
        for ident in ("one", "two"):
            (folder / "modules" / ident / "read.json").unlink()
        code, output, _ = self.call("commit", "daily", "--read", "a,missing")
        self.assertEqual(2, code, output)
        self.assertIn("missing", output)
        for ident in ("one", "two"):
            self.assertEqual(baselines[ident], (folder / f"{ident}.baseline.json").read_bytes())
            self.assertTrue((folder / f"{ident}.pending.json").exists())
            self.assertFalse((folder / "modules" / ident / "read.json").exists())
        code, output, _ = self.call("commit", "daily", "one", "--read", "b")
        self.assertEqual(2, code, output)
        self.assertIn("unknown read id b", output)

    def test_commit_without_read_sets_empty_variable(self):
        self.set_case(lines=[{"id": "a"}, {"mark": "first"}], capture_read=True)
        self.assertEqual(10, self.call("check", "daily")[0])
        code, output, _ = self.call("commit", "daily")
        self.assertEqual(0, code, output)
        own = self.check_record.parent / "modules" / "one" / "read.json"
        self.assertEqual({"present": True, "value": ""}, json.loads(own.read_text()))

    def test_refused_ack_keeps_its_pending_and_other_module_commits(self):
        second = self.second_module()
        self.write_config(second=second)
        self.set_case(modules={
            "one": {"lines": [{"id": "a"}, {"mark": "first"}], "capture_read": True,
                    "ack_fail": True, "ack_stderr": "cannot acknowledge a"},
            "two": {"lines": [{"id": "b"}, {"mark": "second"}], "capture_read": True},
        })
        self.assertEqual(10, self.call("check", "daily")[0])
        folder = self.check_record.parent
        code, output, _ = self.call("commit", "daily", "--read", "a,b")
        self.assertEqual(2, code, output)
        self.assertIn("FAIL ack one (exit 7: cannot acknowledge a)", output)
        self.assertIn("COMMITTED two", output)
        self.assertEqual("FAIL commit 1 module(s) not committed: one", output.splitlines()[-1])
        first = json.loads((folder / "one.pending.json").read_text())
        self.assertEqual("first", first["mark"])
        self.assertFalse((folder / "one.baseline.json").exists())
        self.assertFalse((folder / "two.pending.json").exists())
        self.assertTrue((folder / "two.baseline.json").exists())

    def test_multiple_commit_failures_list_all_ids_on_last_line(self):
        second = self.second_module()
        self.write_config(second=second)
        self.set_case(modules={
            "one": {"lines": [{"id": "a"}, {"mark": "first"}], "ack_fail": True},
            "two": {"lines": [{"id": "b"}, {"mark": "second"}], "ack_fail": True},
        })
        self.assertEqual(10, self.call("check", "daily")[0])
        code, output, _ = self.call("commit", "daily")
        self.assertEqual(2, code, output)
        self.assertEqual("FAIL commit 2 module(s) not committed: one,two", output.splitlines()[-1])

    def test_read_option_is_commit_only(self):
        for action in ("check", "show"):
            with self.subTest(action=action):
                code, output, _ = self.call(action, "daily", "--read", "a")
                self.assertEqual(2, code, output)
                self.assertIn("FAIL usage", output)

    def test_no_decoy_home_writes(self):
        decoy = self.root / "home"
        decoy.mkdir()
        self.assertEqual(10, self.call("check", "daily")[0])
        self.assertEqual([], list(decoy.iterdir()))

    def test_tilde_path_uses_password_home_once(self):
        actual_home = self.module.parent
        module = self.module
        (actual_home / "bin").mkdir(mode=0o700, exist_ok=True)
        self.write_config(top='path = ["~/bin"]', path="~/scenario.py")
        record = SimpleNamespace(pw_dir=str(actual_home), pw_name="test-user")
        with patch("fleetwatch.persona.pwd.getpwuid", return_value=record):
            cfg = persona.load_config("daily")
            self.assertEqual([str(actual_home / "bin")], cfg["path"])
            self.assertEqual(str(module), cfg["modules"][0]["path"])
            code, output, _ = self.call("show", "daily")
            self.assertEqual(0, code)
            self.assertIn(str(module), output)
            code, output, _ = self.call("check", "daily")
            self.assertEqual(10, code, output)
            self.write_config(top='path = ["~"]', path="~")
            cfg = persona.load_config("daily")
            self.assertEqual([str(actual_home)], cfg["path"])
            self.assertEqual(str(actual_home), cfg["modules"][0]["path"])
        self.assertNotIn(str(self.root / "home"), output)

    def test_other_path_expansions_stay_refused(self):
        for path in ("$HOME/x.py", "~other/x.py", "x.py"):
            with self.subTest(path=path):
                self.write_config(path=path)
                code, output, _ = self.call("check", "daily")
                self.assertEqual(2, code)
                self.assertIn("FAIL config", output)


if __name__ == "__main__":
    unittest.main()
