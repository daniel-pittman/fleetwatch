"""Run one command as a detached process, so its ancestry is what a user's machine would show.

Usage: python detached.py RCFILE SESSIONS_DIR NAME SID PTY -- COMMAND...

The process forks and the parent exits at once, so the child is re-parented away from the test
runner (and from any agent or session process the runner itself sits under). When SESSIONS_DIR is
not "-", the child writes a Claude Code session record into it, <pid>.json, naming itself (NAME,
SID, its own pid) before it runs COMMAND, and removes it afterwards: COMMAND then runs inside that session.
Started through an executable named `claude`, the child's process name is `claude`, as a real
session's is. PTY "1" gives COMMAND a pseudo-terminal as stdin (a person at a terminal). The exit
code goes to RCFILE. Standard library only: it may run on a bare interpreter.
"""
import json
import os
import subprocess
import sys
import time


def main(argv):
    rcfile, sessions, name, sid, use_pty = argv[:5]
    command = argv[6:] if argv[5:6] == ["--"] else argv[5:]
    parent = os.getpid()
    if os.fork():
        os._exit(0)
    deadline = time.monotonic() + 10
    while os.getppid() == parent and time.monotonic() < deadline:
        time.sleep(0.005)
    stdin, master = None, None
    if use_pty == "1":
        import pty
        master, slave = pty.openpty()
        stdin = slave
    record = "-" if sessions == "-" else os.path.join(sessions, "%d.json" % os.getpid())
    try:
        if record != "-":
            with open(record, "w") as fh:
                json.dump({"name": name, "sessionId": sid, "pid": os.getpid(), "kind": "interactive",
                           "cwd": os.getcwd(), "status": "busy",
                           "updatedAt": int(time.time() * 1000),
                           "statusUpdatedAt": int(time.time() * 1000),
                           "startedAt": int(time.time() * 1000)}, fh)
        try:
            code = subprocess.call(command, stdin=stdin)
        except OSError:
            code = 127
    finally:
        if record != "-":
            try:
                os.unlink(record)
            except OSError:
                pass
        if master is not None:
            os.close(master)
    with open(rcfile + ".part", "w") as fh:
        fh.write(str(code))
    os.replace(rcfile + ".part", rcfile)
    os._exit(0)


if __name__ == "__main__":
    main(sys.argv[1:])
