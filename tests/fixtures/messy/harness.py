"""A temp HOME for journey and invariant tests, and the ways a user runs fleetwatch in it.

Every folder fleetwatch reads or writes points into one temporary directory; nothing touches the
real home, config, state or data folders. Commands run through the real entry point
(`python -P -m fleetwatch`) as a subprocess, in one of three positions:

- `cli()`: a plain process with no session above it and no terminal (a script or a scheduler);
- `as_session()`: inside a running Claude Code session with the given name and session ID;
- `as_owner()`: the person at a terminal, outside any session.

The last two run detached from the test runner (detached.py), so the caller classification sees
the ancestry a user's machine would show, whatever runs the test suite.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import sysconfig
import tempfile
import time

REPO = Path(__file__).resolve().parents[3]
MESSY = Path(__file__).resolve().parent
DETACHED = MESSY / "detached.py"


def _interpreter_image():
    """The interpreter binary a `claude` symlink should point at.

    A macOS framework build's bin/python re-executes Python.app, and the process name then reads
    `Python`, not `claude`, so caller classification would not see a session. Pointing at the
    Python.app binary itself keeps the symlink's name. Other builds use the resolved executable.
    """
    framework = sysconfig.get_config_var("PYTHONFRAMEWORK")
    if sys.platform == "darwin" and framework:
        image = os.path.join(sysconfig.get_config_var("PYTHONFRAMEWORKPREFIX") or "",
                             sysconfig.get_config_var("PYTHONFRAMEWORKDIR") or "", "Versions",
                             sysconfig.get_config_var("py_version_short") or "", "Resources",
                             "Python.app", "Contents", "MacOS", framework)
        if os.access(image, os.X_OK):
            return image
    return os.path.realpath(sys.executable)

# Session IDs used across the corpus: an owner that stops, its continuation, and a third session.
AAAA = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
BBBB = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
CCCC = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"

# Variables a test runner might carry that would change who fleetwatch thinks is calling.
_DROP = ("FLEETWATCH_PS_CMD", "CODEX_SANDBOX", "CODEX_THREAD_ID", "CLAUDECODE",
         "CLAUDE_CODE_ENTRYPOINT", "FLEETWATCH_POLICY_FILE", "FLEETWATCH_PERSONA",
         "FLEETWATCH_MODULE", "FLEETWATCH_DEMO")


class Home:
    """One temp HOME, its folders and environment, removed by the test's cleanup."""

    def __init__(self, test, *, settings=None):
        self._tmp = tempfile.TemporaryDirectory(prefix="fw-messy-")
        test.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.home = self.root / "home"
        self.config = self.home / ".config" / "fleetwatch"
        self.state = self.home / ".local" / "state"
        self.data = self.home / ".local" / "share"
        self.sessions = self.home / ".claude" / "sessions"
        self.status = self.home / ".claude" / "state" / "fleetwatch"
        self.projects = self.home / ".claude" / "projects"
        self.jobs = self.home / ".claude" / "jobs"
        self.archive = self.root / "archive"
        self.bin = self.root / "bin"
        self.tmp = self.root / "tmp"
        self.runs = self.root / "runs"
        for folder in (self.config, self.state, self.data, self.sessions, self.status,
                       self.projects, self.jobs, self.archive, self.bin, self.tmp, self.runs):
            folder.mkdir(parents=True, exist_ok=True)
        (self.config / "settings.toml").write_text(settings if settings is not None else
                                                     'timezone = "UTC"\n')
        env = {k: v for k, v in os.environ.items() if k not in _DROP}
        env.update({
            "HOME": str(self.home), "TMPDIR": str(self.tmp),
            "XDG_CONFIG_HOME": str(self.home / ".config"), "XDG_STATE_HOME": str(self.state),
            "XDG_DATA_HOME": str(self.data), "FLEETWATCH_CONFIG_DIR": str(self.config),
            "FLEETWATCH_SESSIONS_DIR": str(self.sessions), "FLEETWATCH_STATUS_DIR": str(self.status),
            "FLEETWATCH_PROJECTS_DIR": str(self.projects), "FLEETWATCH_JOBS_DIR": str(self.jobs),
            "FLEETWATCH_ARCHIVE_DIR": str(self.archive), "FLEETWATCH_NO_MIGRATE": "1",
            "FLEETWATCH_AGENTS_CMD": "printf '[]'", "FLEETWATCH_NOTIFY_BACKEND": "none",
            "PATH": os.pathsep.join((str(self.bin), env.get("PATH", "/usr/bin:/bin"))),
            "PYTHONPATH": os.pathsep.join(filter(None, (str(REPO), env.get("PYTHONPATH")))),
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        self.env = env
        claude = self.root / "sessionbin" / "claude"
        claude.parent.mkdir()
        claude.symlink_to(_interpreter_image())
        self._claude = claude
        self._n = 0

    # -------------------------------------------------------------- running fleetwatch

    def argv(self, *args):
        return [sys.executable, "-P", "-m", "fleetwatch", *args]

    def cli(self, *args, payload=None, stdin=None, env=None, timeout=60):
        """Run fleetwatch as a plain process: no session above it, stdin not a terminal."""
        text = stdin if stdin is not None else ("" if payload is None else json.dumps(payload))
        return subprocess.run(self.argv(*args), cwd=self.root, env=dict(self.env, **(env or {})),
                              input=text, capture_output=True, text=True, timeout=timeout)

    def _detached(self, launcher, record, name, sid, pty, args, payload, env, timeout):
        self._n += 1
        rcfile = self.runs / ("rc-%d" % self._n)
        text = "" if payload is None else (payload if isinstance(payload, str) else json.dumps(payload))
        cmd = [str(launcher), str(DETACHED), str(rcfile), record, name, sid, "1" if pty else "0",
               "--", *self.argv(*args)]
        # The launcher may be a bare interpreter reached through a symlink: keep the venv's
        # packages off its path; only the command it starts needs them.
        out = subprocess.run(cmd, cwd=self.root, env=dict(self.env, **(env or {})), input=text,
                             capture_output=True, text=True, timeout=timeout)
        deadline = time.monotonic() + 10
        while not rcfile.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        code = int(rcfile.read_text()) if rcfile.exists() else -1
        return subprocess.CompletedProcess(args, code, out.stdout, out.stderr)

    def as_session(self, name, sid, *args, payload=None, env=None, timeout=60):
        """Run fleetwatch inside a live Claude Code session named `name` with ID `sid`."""
        return self._detached(self._claude, str(self.sessions), name, sid, False, args, payload, env, timeout)

    def as_owner(self, *args, env=None, timeout=60):
        """Run fleetwatch as the person at a terminal, outside every session."""
        return self._detached(sys.executable, "-", "", "", True, args, None, env, timeout)

    # -------------------------------------------------------------- building the corpus

    def record(self, name, sid, pid, **extra):
        """A session record; a dead pid makes a stopped session."""
        doc = {"name": name, "sessionId": sid, "pid": pid, "kind": "interactive", "cwd": "/Users/alex/widget",
               "status": "idle", "updatedAt": int((time.time() - 3600) * 1000),
               "statusUpdatedAt": int((time.time() - 3600) * 1000),
               "startedAt": int((time.time() - 7200) * 1000), **extra}
        path = self.sessions / ("%d.json" % pid)
        path.write_text(json.dumps(doc))
        return path

    def live(self, test, name, sid, **extra):
        """A session that stays running until the test ends: a live process with its record."""
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3600)"],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)

        def stop():
            proc.kill()
            proc.wait()
        test.addCleanup(stop)
        return self.record(name, sid, proc.pid, status="busy",
                           updatedAt=int(time.time() * 1000), statusUpdatedAt=int(time.time() * 1000),
                           **extra)

    def status_file(self, fname, doc):
        path = self.status / fname
        path.write_text(json.dumps(doc, ensure_ascii=False))
        return path

    def read_status(self, fname):
        return json.loads((self.status / fname).read_text())

    def transcript(self, sid, lines, project="-Users-alex-widget", raw_tail=None):
        """A transcript of JSON records (and an optional raw, possibly cut, last line)."""
        folder = self.projects / project
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (sid + ".jsonl")
        text = "".join(json.dumps(line) + "\n" for line in lines)
        if raw_tail is not None:
            text += raw_tail
        path.write_text(text)
        return path

    def executable(self, name, body):
        from tests import shared_executables
        return shared_executables.link(self.bin, name, "messy/" + name, body)

# A process ID no live process holds: a stopped session's record.
DEAD_PID = 2 ** 22 + 4242
