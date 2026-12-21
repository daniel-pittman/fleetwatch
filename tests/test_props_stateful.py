"""A generated sequence of status actions, with the users' expectations checked after every step.

Actions: `status todo add`, `status question add`, a full `write-status`, a done mark from the
board, a snooze, a takeover by a new session ID, a /rename by one character, and a takeover by a
different session whose name is one character apart. After every step:

- one item, one ID: every to-do and question has an ID, unique in its file, stable across writes;
- nothing disappears silently: an item gone after a step is named in that step's output;
- a refused step changes no file;
- a status action never changes the index registry.

Runs in-process on temp folders. Plan rows L1-09, L1-17, L1-26 to L1-32.
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from tests.fixtures.messy import hypo  # noqa: E402
from tests.fixtures.messy import status_corpus as C  # noqa: E402

from fleetwatch import app, status, write_status  # noqa: E402

try:
    import yaml  # noqa: F401
    from fleetwatch import settings as fw_settings
    from fleetwatch.memory import refresh
except ImportError:          # no PyYAML: the registry half of the check is skipped
    refresh = None

if hypo.HAVE:
    from hypothesis import strategies as st
    from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule
else:
    RuleBasedStateMachine = object

PID = 4343
SIDS = (C.AAAA, C.BBBB, C.CCCC, "dddddddd-dddd-4ddd-8ddd-dddddddddddd", "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee")


class FakeHome:
    def __init__(self):
        self.root = Path(tempfile.mkdtemp(prefix="fw-stateful-"))
        self.sessions, self.status = self.root / "sessions", self.root / "status"
        self.config = self.root / "config"
        for folder in (self.sessions, self.status, self.config, self.root / "projects"):
            folder.mkdir(parents=True)
        self.env = {"HOME": str(self.root), "FLEETWATCH_CONFIG_DIR": str(self.config),
                    "XDG_STATE_HOME": str(self.root / "state"), "XDG_DATA_HOME": str(self.root / "data"),
                    "XDG_CONFIG_HOME": str(self.root / "xdg"), "FLEETWATCH_NO_MIGRATE": "1",
                    "FLEETWATCH_SESSIONS_DIR": str(self.sessions), "FLEETWATCH_STATUS_DIR": str(self.status),
                    "FLEETWATCH_PROJECTS_DIR": str(self.root / "projects")}
        (self.config / "settings.toml").write_text(C.SETTINGS)

    def paths(self):
        return {"sessions": str(self.sessions), "status": str(self.status),
                "projects": str(self.root / "projects")}


if hypo.HAVE:
    class StatusActions(RuleBasedStateMachine):
        def __init__(self):
            super().__init__()
            self.home = FakeHome()
            self.stack = contextlib.ExitStack()
            self.stack.enter_context(mock.patch.dict(os.environ, self.home.env))
            if refresh is not None:
                previous = refresh.SETTINGS
                self.stack.callback(refresh.configure, previous)
                refresh.configure(fw_settings.indexer(cfg_dir=self.home.config))
                C.registry(self.home)
            self.name, self.sid = C.NAME_SPACE, SIDS[0]
            self.used_sids = 1
            self.counter = 0
            self.ids = {}            # item text -> the ID it first had
            self.registry = self.registry_bytes()
            self.set_record()

        def teardown(self):
            self.stack.close()
            shutil.rmtree(self.home.root, ignore_errors=True)

        # ---------------------------------------------------------------- helpers

        def registry_bytes(self):
            folder = self.home.config / "indexes"
            return {p.name: p.read_bytes() for p in folder.rglob("*") if p.is_file()} if folder.exists() else {}

        def set_record(self):
            for old in self.home.sessions.glob("*.json"):
                old.unlink()
            (self.home.sessions / ("%d.json" % PID)).write_text(json.dumps(
                {"name": self.name, "sessionId": self.sid, "pid": PID}))

        def files(self):
            out = {}
            for path in sorted(self.home.status.glob("*.json")):
                try:
                    out[path.name] = json.loads(path.read_text())
                except ValueError:
                    out[path.name] = None
            return out

        def items(self):
            """(text, id or None) of every to-do and question in every status file."""
            seen = []
            for doc in self.files().values():
                if not isinstance(doc, dict):
                    continue
                for item in doc.get("upcoming") or ():
                    if isinstance(item, dict):
                        seen.append((item.get("what"), item.get("id")))
                for item in doc.get("questions") or ():
                    if isinstance(item, dict):
                        seen.append((item.get("q"), item.get("id")))
                    elif isinstance(item, str):
                        seen.append((item, None))
            return seen

        def own(self):
            path = self.home.status / (write_status.slug(self.name) + ".json")
            try:
                return json.loads(path.read_text())
            except (OSError, ValueError):
                return {}

        def step(self, fn):
            before_bytes = {p.name: p.read_bytes() for p in self.home.status.glob("*.json")}
            before = {text for text, _id in self.items()}
            out, err = io.StringIO(), io.StringIO()
            code = fn(out, err)
            said = out.getvalue() + err.getvalue()
            assert "Traceback" not in said, said
            if code not in (0, None):
                after_bytes = {p.name: p.read_bytes() for p in self.home.status.glob("*.json")}
                assert after_bytes == before_bytes, "a refused step changed a status file:\n" + said
            gone = before - {text for text, _id in self.items()}
            for text in gone:
                assert text in said, "%r disappeared without a removal line:\n%s" % (text, said)
            return code, said

        def text(self, kind):
            self.counter += 1
            return "%s %d for the widget" % (kind, self.counter)

        def cli(self, argv):
            return lambda out, err: status.run(argv, out, err, paths=self.home.paths(), ppids={},
                                               start_pid=PID)

        # ---------------------------------------------------------------- actions

        @rule()
        def todo_add(self):
            self.step(self.cli(["todo", "add", self.text("To-do"), "--due", "2027-02-01"]))

        @rule()
        def question_add(self):
            self.step(self.cli(["question", "add", self.text("Question") + "?"]))

        @rule(drop=st.booleans(), new=st.booleans())
        def full_write(self, drop, new):
            doc = self.own()
            upcoming = [dict(x) for x in doc.get("upcoming") or () if isinstance(x, dict)]
            questions = list(doc.get("questions") or [])
            flags = []
            if drop and upcoming:
                gone = upcoming.pop(0)
                flags += ["--drop", gone.get("id") or gone.get("what")]
            if new:
                upcoming.append({"what": self.text("Loop to-do"), "due": "2027-02-02", "kind": "todo"})
                questions.append(self.text("Loop question") + "?")
            payload = json.dumps({"working_on": "drafting", "upcoming": upcoming, "questions": questions})
            self.step(lambda out, err: write_status.run(flags, io.StringIO(payload), out, err,
                                                        paths=self.home.paths(), ppids={}, start_pid=PID))

        @precondition(lambda self: any(isinstance(x, dict) and x.get("id")
                                       for x in self.own().get("upcoming") or ()))
        @rule(data=st.data())
        def board_done(self, data):
            doc = self.own()
            choices = [x["id"] for x in doc["upcoming"] if isinstance(x, dict) and x.get("id")]
            ident = data.draw(st.sampled_from(choices))
            shim = types.SimpleNamespace(paths=self.home.paths())
            shim._owned_status_item = types.MethodType(app.FleetwatchApp._owned_status_item, shim)

            def mark(out, err):
                try:
                    app.FleetwatchApp._write_hold_file(shim, (self.sid, self.name, ident), "done_at",
                                                      "2026-12-14T15:00:00+00:00")
                except (write_status.StatusError, OSError, ValueError) as exc:
                    print("board: %s" % exc, file=err)
                return 0
            self.step(mark)

        @precondition(lambda self: any(isinstance(x, dict) and x.get("id")
                                       for x in self.own().get("upcoming") or ()))
        @rule(data=st.data(), when=st.sampled_from(["3d", "2w", "fri", "2027-03-01"]))
        def snooze(self, data, when):
            choices = [x["id"] for x in self.own()["upcoming"] if isinstance(x, dict) and x.get("id")]
            ident = data.draw(st.sampled_from(choices))
            self.step(self.cli(["todo", "edit", ident, "--snooze", when]))

        @precondition(lambda self: self.used_sids < len(SIDS))
        @rule()
        def takeover_by_new_session_id(self):
            self.sid = SIDS[self.used_sids]
            self.used_sids += 1
            self.set_record()
            self.step(self.cli(["working-on", "back after a new session ID"]))

        @rule()
        def rename_by_one_character(self):
            self.name = C.NAME_DASH if self.name == C.NAME_SPACE else C.NAME_SPACE
            self.set_record()
            self.step(self.cli(["working-on", "renamed"]))

        @precondition(lambda self: self.used_sids < len(SIDS))
        @rule()
        def other_session_one_character_apart(self):
            self.sid = SIDS[self.used_sids]
            self.used_sids += 1
            self.name = C.NAME_DASH if self.name == C.NAME_SPACE else C.NAME_SPACE
            self.set_record()
            self.step(self.cli(["working-on", "a different session"]))

        # ---------------------------------------------------------------- invariants

        @invariant()
        def one_item_one_id(self):
            for name, doc in self.files().items():
                if not isinstance(doc, dict):
                    continue
                ids = []
                for field in ("upcoming", "questions"):
                    for item in doc.get(field) or ():
                        ident = item.get("id") if isinstance(item, dict) else None
                        assert ident, "%s: a %s item has no ID: %r" % (name, field, item)
                        ids.append(ident)
                assert len(ids) == len(set(ids)), "%s: duplicate IDs %r" % (name, ids)

        @invariant()
        def ids_are_stable(self):
            for text, ident in self.items():
                if ident is None:
                    continue
                first = self.ids.setdefault(text, ident)
                assert first == ident, "%r changed ID from %s to %s" % (text, first, ident)

        @invariant()
        def registry_unchanged(self):
            assert self.registry_bytes() == self.registry, "a status action changed the index registry"

    TestStatusActions = unittest.skipUnless(hypo.HAVE, hypo.SKIP_REASON)(StatusActions.TestCase)
else:
    @unittest.skip(hypo.SKIP_REASON)
    class TestStatusActions(unittest.TestCase):
        def test_skipped(self):
            pass


if __name__ == "__main__":
    unittest.main()
