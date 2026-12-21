"""The board in a temp HOME, driven by Textual's pilot.

`open_board(home)` returns a FleetwatchApp that reads only the temp HOME's folders; the caller
runs it with `run_test()` inside `in_home(home)`, which points the process's environment at the
temp HOME for the board's own state and settings files.
"""
import contextlib
import os
import sys
import time
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
from waiting import first_scan, settle  # noqa: E402,F401  (tests/waiting.py)


@contextlib.contextmanager
def in_home(home):
    with mock.patch.dict(os.environ, home.env, clear=True):
        yield


def paths(home):
    return {"command": "printf '[]'", "sessions": str(home.sessions), "jobs": str(home.jobs),
            "status": str(home.status), "ps": "ps -axo pid=,ppid=", "projects": str(home.projects),
            "archive": str(home.archive)}


def loader(home):
    from fleetwatch import app, data
    p = paths(home)

    def load():
        now = time.time()
        with mock.patch.object(data, "read_agents", return_value=[]):
            records = data.build_records(p, now, [], ppids={})
        sections, stale = data.classify(records, now, 86400, True)
        return app.Snapshot(sections, stale, now, [], 21,
                            jump={"ttys": {}, "iterm": None, "err": "unavailable"})
    return load


def open_board(home, interval=3600):
    from fleetwatch import app
    return app.FleetwatchApp(loader(home), interval, paths=paths(home))


def walk(nodes):
    for node in nodes:
        yield node
        yield from walk(node.children)


def todo_node(board, what_part):
    """The To-dos tab row whose text contains `what_part`, or None."""
    for node in walk(board.lists[1].nodes):
        if node.todo and what_part in node.todo[1]:
            return node
    return None
