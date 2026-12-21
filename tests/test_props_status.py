"""Generated payloads into `write-status`, in-process on temp folders.

Properties: a payload gives either a written document or the module's own one-line error, never a
traceback; a field only fleetwatch writes (the session name and ID, the time, the clearance and
takeover records) is never taken from a payload. The stored file before the write is drawn from
the messy corpus too, so a takeover meets a non-list `upcoming`. Plan rows L1-10, L1-16, L1-17,
L1-28.
"""
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from tests.fixtures.messy import hypo  # noqa: E402
from tests.fixtures.messy import status_corpus as C  # noqa: E402
from tests.fixtures.messy.hypo import example, given, st  # noqa: E402

from fleetwatch import write_status  # noqa: E402

NAME, SID, OLD = "Widget Props", C.BBBB, C.AAAA
FORGED = {"session": "Forged Name", "sessionId": "ffffffff-ffff-4fff-8fff-ffffffffffff",
          "updated": "1999-01-01T00:00:00+00:00", "unnamed": True,
          "cleared": [{"id": "abcd0123", "at": "1999-01-01T00:00:00+00:00"}],
          # Plausible names for the record of taken-over session IDs (L1-28); whatever its name,
          # a payload must not set it.
          "taken_over": [C.CCCC], "took_over": [C.CCCC], "taken_from": [C.CCCC],
          "previous_session_ids": [C.CCCC], "takeovers": [C.CCCC]}

SCALARS = st.one_of(st.none(), st.booleans(), st.integers(-3, 10 ** 6), st.text(max_size=12),
                    st.sampled_from(C.HOSTILE_TEXTS[:4]))
DUE = st.one_of(st.sampled_from(["2027-01-04", "2027-01-04T09:00:00", "2027-01-04T09:00:00-07:00",
                                 "20270104", "tomorrow", "", "2027-02-30"]), SCALARS)
HOLD = st.one_of(st.sampled_from(["2026-12-01", "2027-03-01", "2027-01-05T00:00:00+00:00"]), SCALARS)
ITEM_ID = st.one_of(st.sampled_from(["aaaa0001", "aaaa0001", "bbbb0002", "AAAA0001", "x"]), SCALARS)
UPCOMING_ITEM = st.fixed_dictionaries(
    {"what": st.one_of(st.sampled_from(["Review the widget guide", "Book the room"]), SCALARS)},
    optional={"due": DUE, "kind": st.sampled_from(["todo", "deadline", "meeting", "nope"]), "id": ITEM_ID,
              "snoozed_until": HOLD, "done_at": HOLD, "done": st.booleans(), "since": HOLD,
              "when": DUE, "yours": st.booleans()})
QUESTION = st.one_of(st.text(max_size=20), st.fixed_dictionaries(
    {"q": st.one_of(st.text(max_size=20), SCALARS)}, optional={"id": ITEM_ID, "since": HOLD, "via": SCALARS}))
FIELD_VALUES = {
    "working_on": st.one_of(st.sampled_from(["waiting on you to approve", "drafting"]), SCALARS),
    "persona": SCALARS, "cadence_min": st.one_of(st.integers(-1, 120), st.floats(allow_nan=True), SCALARS),
    "upcoming": st.one_of(st.lists(st.one_of(UPCOMING_ITEM, SCALARS), max_size=4), SCALARS),
    "questions": st.one_of(st.lists(QUESTION, max_size=3), SCALARS),
    "remind": st.one_of(st.lists(st.text(max_size=10), max_size=2), SCALARS),
    "scope": st.one_of(st.dictionaries(st.text(max_size=6), SCALARS, max_size=2), SCALARS),
}
PAYLOAD = st.fixed_dictionaries({}, optional={**FIELD_VALUES, **{k: st.just(v) for k, v in FORGED.items()}})
STORED = st.sampled_from([None, "own", "stopped_list", "stopped_5", "stopped_text", "stopped_list5"])


class Folders:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="fw-props-")
        root = Path(self.tmp.name)
        self.sessions, self.status = root / "sessions", root / "status"
        self.sessions.mkdir()
        self.status.mkdir()
        self.pid = 4242
        (self.sessions / ("%d.json" % self.pid)).write_text(json.dumps(
            {"name": NAME, "sessionId": SID, "pid": self.pid}))

    def store(self, shape):
        if shape is None:
            return
        sid = SID if shape == "own" else OLD
        upcoming = {"own": [], "stopped_list": [{"id": "dddd0004", "what": "Carried item",
                                                 "due": "2027-01-09", "kind": "todo"}],
                    "stopped_5": 5, "stopped_text": "text", "stopped_list5": [5]}[shape]
        (self.status / "widget-props.json").write_text(json.dumps(C.status_doc(
            NAME, sid, upcoming=upcoming, questions=["Old question?"])))

    def run(self, payload, flags=()):
        out, err = io.StringIO(), io.StringIO()
        code = write_status.run(list(flags), io.StringIO(json.dumps(payload)), out, err,
                                paths={"sessions": str(self.sessions), "status": str(self.status),
                                       "projects": str(self.status.parent / "projects")},
                                ppids={}, start_pid=self.pid)
        return code, out.getvalue(), err.getvalue()

    def stored(self):
        files = list(self.status.glob("*.json"))
        return json.loads(files[0].read_text()) if files else None


@unittest.skipUnless(hypo.HAVE, hypo.SKIP_REASON)
class WriteStatusPayloads(unittest.TestCase):
    def setUp(self):
        self.env = self.enterContext(_env())

    @given(PAYLOAD, STORED)
    @example({"upcoming": [{"what": "Book the room", "due": "2027-01-04"}]}, "stopped_5")
    @example({"upcoming": [{"what": "Book the room", "due": "2027-01-04"}]}, "stopped_text")
    @example({"upcoming": [{"what": "Book the room", "due": "2027-01-04"}]}, "stopped_list5")
    @example({"working_on": "drafting"}, "stopped_5")
    @example(dict(FORGED, working_on="drafting"), "own")
    def test_valid_document_or_own_error(self, payload, stored):
        folders = Folders()
        try:
            folders.store(stored)
            code, out, err = folders.run(payload)
            self.assertNotIn("Traceback", err)
            if code != 0:
                self.assertTrue(err.strip().splitlines()[-1].startswith("fleetwatch write-status: "), err)
                return
            doc = folders.stored()
            self.assertIsNotNone(doc)
            self.assertEqual((doc["session"], doc["sessionId"]), (NAME, SID))
            for key, forged in FORGED.items():
                if key in payload and key not in ("session",):
                    self.assertNotEqual(doc.get(key), forged, "%s came from the payload" % key)
            self.assertIsInstance(doc.get("upcoming", []), list)
            for field in ("upcoming", "questions"):
                for item in doc.get(field) or ():
                    if isinstance(item, dict):
                        self.assertTrue(item.get("id"), "a stored %s item has no ID: %r" % (field, item))
        finally:
            folders.tmp.cleanup()

    @given(PAYLOAD)
    def test_dry_run_never_writes(self, payload):
        folders = Folders()
        try:
            folders.store("own")
            before = (folders.status / "widget-props.json").read_bytes()
            code, out, err = folders.run(payload, ["--dry-run"])
            self.assertNotIn("Traceback", err)
            self.assertEqual((folders.status / "widget-props.json").read_bytes(), before)
        finally:
            folders.tmp.cleanup()


def _env():
    import contextlib
    from unittest import mock
    tmp = tempfile.mkdtemp(prefix="fw-props-home-")
    env = {"HOME": tmp, "FLEETWATCH_CONFIG_DIR": os.path.join(tmp, "cfg"),
           "XDG_STATE_HOME": os.path.join(tmp, "state"), "XDG_DATA_HOME": os.path.join(tmp, "data"),
           "XDG_CONFIG_HOME": os.path.join(tmp, "config"), "FLEETWATCH_NO_MIGRATE": "1"}

    @contextlib.contextmanager
    def scope():
        import shutil
        try:
            with mock.patch.dict(os.environ, env):
                yield env
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return scope()


if __name__ == "__main__":
    unittest.main()
