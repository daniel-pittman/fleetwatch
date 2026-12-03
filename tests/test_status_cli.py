"""Status compatibility through the fleetwatch entry point."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime


class StatusCLI(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = dict(os.environ, FLEETWATCH_NO_MIGRATE="1", FLEETWATCH_AGENTS_CMD="printf '[]'",
                        PYTHONPATH=os.pathsep.join(filter(None, (os.environ.get("PYTHONPATH"),
                                                               str(Path(__file__).resolve().parents[1])))))
        for key, folder in (("HOME", "home"), ("FLEETWATCH_CONFIG_DIR", "config"),
                            ("XDG_STATE_HOME", "state"), ("XDG_DATA_HOME", "data"),
                            ("FLEETWATCH_SESSIONS_DIR", "sessions"), ("FLEETWATCH_STATUS_DIR", "status")):
            path = root / folder
            path.mkdir()
            self.env[key] = str(path)
        self.env.pop("FLEETWATCH_PS_CMD", None)
        record = Path(self.env["FLEETWATCH_SESSIONS_DIR"]) / f"{os.getpid()}.json"
        record.write_text(json.dumps({"name": "Event Planning", "sessionId": "event-sid",
                                      "pid": os.getpid()}))
        self.target = Path(self.env["FLEETWATCH_STATUS_DIR"]) / "event-planning.json"
        self.cwd = root

    def cli(self, *args, payload=None):
        return subprocess.run([sys.executable, "-P", "-m", "fleetwatch", *args], cwd=self.cwd,
                              env=self.env, input="" if payload is None else json.dumps(payload),
                              capture_output=True, text=True, timeout=30)

    def store(self, *items):
        doc = {"session": "Event Planning", "sessionId": "event-sid",
               "updated": datetime.now().astimezone().isoformat(), "upcoming": list(items)}
        self.target.write_text(json.dumps(doc))

    def test_write_refuses_every_yours_value(self):
        message = ("fleetwatch write-status: bad upcoming item 'Rotate the staging key': the yours key was "
                   "removed in 1.5; every upcoming item is shown to you. Keep a session's own task in its "
                   "notes, not in upcoming.\n")
        for value in (True, False, "yes", None):
            with self.subTest(yours=value):
                item = {"what": "Rotate the staging key", "due": "2026-12-10", "yours": value}
                result = self.cli("write-status", payload={"upcoming": [item]})
                self.assertEqual((result.returncode, result.stdout, result.stderr), (1, "", message))
        self.assertFalse(self.target.exists())

    def test_stored_yours_is_ignored_by_reader(self):
        self.store(*({"what": f"Review draft {n}", "yours": value}
                     for n, value in enumerate((True, False, "yes"))))
        result = self.cli("--once")
        self.assertEqual(result.returncode, 0, result.stderr)
        for n in range(3):
            self.assertIn(f"Needs a date: Review draft {n}", result.stdout)
