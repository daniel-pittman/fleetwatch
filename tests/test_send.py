"""Send a message to a session from its board row: which session a row means, the checks that stand
between a typed message and a terminal, and the board's `t`."""
import json
import os
import sys
import unittest

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")
sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import standin  # noqa: E402
from test_resume import Tree, sid  # noqa: E402
from datetime import timedelta  # noqa: E402
import rowkeys  # noqa: E402
from fleetwatch import data, views  # noqa: E402

YESTERDAY = (data.datetime.fromtimestamp(standin.NOW, data.LOCAL_TZ).date() - timedelta(days=1)).isoformat()


class Fleet(Tree):
    """Registry rows and status files on disk, and the view the board builds from them."""

    def setUp(self):
        super().setUp()
        self.ppids = dict(standin.PPIDS)

    def status_file(self, fname, name, session, **body):
        doc = {"session": name, "updated": standin.iso(-60)}
        if session is not None:
            doc["sessionId"] = session
        with open(os.path.join(self.paths["status"], fname), "w") as fh:
            json.dump(dict(doc, **body), fh)

    def bare(self, fname, name, pid, cwd="/x"):
        """A registry row that names no session ID."""
        with open(os.path.join(self.paths["sessions"], fname), "w") as fh:
            json.dump({"name": name, "sessionId": None, "pid": pid, "kind": "interactive", "cwd": cwd,
                       "status": "idle", "statusUpdatedAt": standin.ms(-60), "updatedAt": standin.ms(-60)}, fh)

    def reg_old(self, name, session, cwd="/x"):
        """A registry row for a session that exited days ago: no row on the board, only what it left."""
        with open(os.path.join(self.paths["sessions"], "%s.json" % session), "w") as fh:
            json.dump({"name": name, "sessionId": session, "pid": standin.DEAD_PID, "kind": "interactive", "cwd": cwd,
                       "status": "idle", "statusUpdatedAt": standin.ms(-9 * 86400), "updatedAt": standin.ms(-9 * 86400)}, fh)

    def view(self):
        recs = data.build_records(self.paths, standin.NOW, [], ppids=self.ppids)
        sections, stale = data.classify(recs, standin.NOW, 24 * 3600, True)
        return data.build_view(sections, standin.NOW, 21, stale)

    def row(self, view, session):
        return next(x for x in view["rows"] if x["r"].get("sessionId") == session)


def todo(what, **more):
    return dict({"what": what, "due": YESTERDAY, "yours": True}, **more)


class Reported(Fleet):
    """What each question and item says about the session that reported it."""

    def test_a_question_keeps_its_identity_when_the_one_before_it_clears(self):
        s = sid()
        self.reg("Alpha", s)
        self.status_file("a.json", "Alpha", s, questions=[{"q": "first?", "id": "q-1"}, {"q": "second?", "id": "q-2"}])
        before = self.row(self.view(), s)
        self.status_file("a.json", "Alpha", s, questions=[{"q": "second?", "id": "q-2"}])
        after = self.row(self.view(), s)
        self.assertEqual(len(set(before["q_keys"])), 2)
        self.assertEqual(after["q_keys"], [before["q_keys"][1]])

    def test_a_question_with_no_id_is_known_by_its_text_and_time(self):
        s = sid()
        self.reg("Alpha", s)
        asked = [{"q": "first?", "since": standin.iso(-600)}, "second?"]
        self.status_file("a.json", "Alpha", s, questions=asked)
        before = self.row(self.view(), s)["q_keys"]
        self.status_file("a.json", "Alpha", s, questions=asked[1:])
        self.assertEqual(self.row(self.view(), s)["q_keys"], [before[1]])
        self.status_file("a.json", "Alpha", s, questions=["second, reworded?"])
        self.assertNotIn(self.row(self.view(), s)["q_keys"][0], before)

    def test_two_questions_that_cannot_be_told_apart_still_get_two_keys(self):
        s = sid()
        self.reg("Alpha", s)
        self.status_file("a.json", "Alpha", s, questions=["same?", "same?", {"q": "x", "id": "d"}, {"q": "y", "id": "d"}])
        keys = self.row(self.view(), s)["q_keys"]
        self.assertEqual(len(set(keys)), 4, keys)

    def test_a_question_is_keyed_and_addressed_by_the_session_that_asked_it(self):
        parent, helper = sid(), sid()
        self.reg("Alpha", parent)
        self.reg("wt-helper", helper, pid=standin.CHILD_PID)
        self.status_file("a.json", "Alpha", parent, questions=[{"q": "mine?", "id": "q-1"}])
        self.status_file("h.json", "wt-helper", helper, questions=[{"q": "the helper's?", "id": "q-1"}])
        x = self.row(self.view(), parent)
        self.assertEqual([q[0] for q in x["qs"]], ["mine?", "the helper's?"])
        self.assertEqual([k[0] for k in x["q_keys"]], [("s", parent), ("s", helper)])
        self.assertEqual(x["q_tell"], [(parent, "Alpha", True), (helper, "wt-helper", True)])

    def test_a_helpers_item_is_owned_by_the_helper_and_sits_under_its_parent(self):
        parent, helper = sid(), sid()
        self.reg("Alpha", parent)
        self.reg("wt-helper", helper, pid=standin.CHILD_PID)
        self.status_file("h.json", "wt-helper", helper, remind=["the helper's reminder"], upcoming=[todo("its item")])
        x = self.row(self.view(), parent)
        self.assertEqual({t["what"]: t["owners"] for t in x["tasks"]},
                         {"the helper's reminder": [(helper, "wt-helper", True)], "its item": [(helper, "wt-helper", True)]})

    def test_a_status_file_that_names_no_session_id_establishes_no_owner(self):
        a, b = sid(), sid()
        self.reg("Alpha", a)
        self.reg("Alpha", b, pid=os.getppid())
        self.status_file("a.json", "Alpha", None, upcoming=[todo("whose is this")], questions=["who asked?"])
        view = self.view()
        for s in (a, b):
            x = self.row(view, s)
            self.assertEqual([t["owners"] for t in x["tasks"]], [[(None, "Alpha", True)]], "no owner for %s" % s)
            self.assertEqual(x["q_tell"], [(None, "Alpha", True)])
        shared = data.timeline_rows(view["timeline"])[0]
        self.assertEqual({owner[0] for _home, owner in shared["owners"]}, {None})

    def test_a_status_file_that_names_another_session_id_establishes_no_owner(self):
        # A registry row with no ID takes a namesake's status file by name; the file is not its own.
        self.bare("bare.json", "Alpha", standin.PARENT_PID)
        self.status_file("a.json", "Alpha", sid(), upcoming=[todo("whose is this")])
        x = self.view()["rows"][0]
        self.assertEqual([t["owners"] for t in x["tasks"]], [[(None, "Alpha", True)]])

    def test_each_of_two_sessions_of_one_name_keeps_its_own_task(self):
        a, b = sid(), sid()
        self.reg("Alpha", a)
        self.reg("Alpha", b, pid=os.getppid())
        self.status_file("a.json", "Alpha", a, upcoming=[todo("the first's"), todo("shared")])
        self.status_file("b.json", "Alpha", b, upcoming=[todo("the second's"), todo("shared")])
        view = self.view()
        self.assertEqual({t["what"]: t["owners"] for t in self.row(view, a)["tasks"]},
                         {"the first's": [(a, "Alpha", True)], "shared": [(a, "Alpha", True)]})
        self.assertEqual({t["what"]: t["owners"] for t in self.row(view, b)["tasks"]},
                         {"the second's": [(b, "Alpha", True)], "shared": [(b, "Alpha", True)]})
        shared = next(r for r in data.timeline_rows(view["timeline"]) if r["what"] == "shared")
        self.assertEqual(sorted(owner[0] for _home, owner in shared["owners"]), sorted([a, b]))

    def test_a_stopped_namesakes_item_sits_under_the_running_row_once_and_names_its_own_owner(self):
        live, old = sid(), sid()
        self.reg("Alpha", live)
        self.reg_old("Alpha", old)
        self.status_file("live.json", "Alpha", live, upcoming=[todo("shared")])
        self.status_file("old.json", "Alpha", old, updated=standin.iso(-9 * 86400), upcoming=[todo("shared"), todo("old only")])
        view = self.view()
        self.assertEqual([x["name"] for x in view["for_you"]], ["Alpha"])
        tasks = {t["what"]: t["owners"] for t in self.row(view, live)["tasks"]}
        self.assertEqual(len(self.row(view, live)["tasks"]), 2, "one row per item")
        self.assertEqual(tasks["old only"], [(old, "Alpha", False)])
        self.assertEqual(sorted(tasks["shared"], key=lambda o: not o[2]), [(live, "Alpha", True), (old, "Alpha", False)])


def all_nodes(nodes):
    for n in nodes:
        yield n
        yield from all_nodes(n.children)


class Rows(Fleet):
    """What each kind of row carries for `t`: the session its own data came from, set where it is read."""

    def tabs(self):
        recs = data.build_records(self.paths, standin.NOW, [], ppids=self.ppids)
        sections, stale = data.classify(recs, standin.NOW, 24 * 3600, True)
        view = data.build_view(sections, standin.NOW, 21, stale)
        return views.build_tabs(view, stale, standin.NOW)[0]

    def one(self, nodes, pick, what):
        found = [n for n in all_nodes(nodes) if pick(n)]
        self.assertEqual(len(found), 1, "%s: %s" % (what, [n.key for n in found]))
        return found[0]

    def family(self, helper_name="wt-helper"):
        """A session, and a helper of it with a status file of its own."""
        parent, helper = sid(), sid()
        self.reg("Alpha", parent, cwd=self.folder)
        self.reg(helper_name, helper, pid=standin.CHILD_PID, cwd=self.folder)
        self.status_file("a.json", "Alpha", parent, questions=[{"q": "mine?", "id": "q-1"}], upcoming=[todo("my item")])
        self.status_file("h.json", helper_name, helper, questions=[{"q": "the helper's?", "id": "q-1"}],
                         remind=["the helper's reminder"])
        return parent, helper

    def test_session_rows_carry_their_own_session(self):
        parent, helper = self.family()
        needs, _todos, sessions = self.tabs()
        mine = ((parent, "Alpha", True),)
        self.assertEqual(self.one(needs, lambda n: n.key == rowkeys.needs(parent), "the Needs row").tell, mine)
        self.assertEqual(self.one(sessions, lambda n: n.key == rowkeys.ses(parent), "the Sessions row").tell, mine)

    def test_helper_rows_carry_the_helper_and_never_its_parent(self):
        parent, helper = self.family()
        with open(os.path.join(self.paths["sessions"], "%s.json" % helper)) as fh:
            row = json.load(fh)
        with open(os.path.join(self.paths["sessions"], "%s.json" % helper), "w") as fh:
            json.dump(dict(row, status="waiting"), fh)
        needs, _todos, sessions = self.tabs()
        its = ((helper, "wt-helper", True),)
        self.assertEqual(self.one(sessions, lambda n: n.key == rowkeys.ses(parent, helper), "the helper line").tell, its)
        self.assertEqual(self.one(needs, lambda n: "stuck on a prompt" in n.head.plain and n.helper, "the stuck line").tell, its)
        self.assertEqual(self.one(needs, lambda n: "the helper's?" in n.head.plain and not n.children, "its question").tell, its)
        self.assertEqual(self.one(needs, lambda n: "the helper's reminder" in n.head.plain, "its reminder").tell, its)

    def test_a_helper_whose_name_cleans_to_nothing_is_still_the_helper(self):
        parent, helper = self.family(helper_name="\x1b")
        needs, _todos, sessions = self.tabs()
        its = ((helper, "", True),)
        for node in (self.one(sessions, lambda n: n.key == rowkeys.ses(parent, helper), "the helper line"),
                     self.one(needs, lambda n: "the helper's?" in n.head.plain and not n.children, "its question"),
                     self.one(needs, lambda n: "the helper's reminder" in n.head.plain, "its reminder")):
            self.assertEqual(node.tell, its, node.key)
            self.assertNotIn(parent, [t[0] for t in node.tell])

    def test_a_question_row_is_keyed_by_who_asked_and_which_question_never_by_its_place(self):
        parent, helper = self.family()
        needs = self.tabs()[0]
        mine = self.one(needs, lambda n: "mine?" in n.head.plain and not n.children, "the session's question")
        its = self.one(needs, lambda n: "the helper's?" in n.head.plain and not n.children, "the helper's question")
        self.assertEqual(mine.key, rowkeys.question(parent, parent, "q-1"))
        self.assertEqual(its.key, rowkeys.question(parent, helper, "q-1"))
        self.assertEqual((mine.question, its.question), ((("s", parent), ("id", "q-1")), (("s", helper), ("id", "q-1"))))
        self.assertEqual(mine.tell, ((parent, "Alpha", True),))
        # The session's own question clears: the helper's keeps its key, so the cursor cannot slide onto it.
        self.status_file("a.json", "Alpha", parent, upcoming=[todo("my item")])
        keys = [n.key for n in all_nodes(self.tabs()[0])]
        self.assertIn(its.key, keys)
        self.assertNotIn(mine.key, keys)

    def test_item_rows_carry_every_session_that_reported_them(self):
        parent, helper = self.family()
        other = sid()
        self.reg("Beta", other, pid=os.getppid(), cwd=self.mkdir("elsewhere"))
        self.status_file("b.json", "Beta", other, upcoming=[todo("my item")])
        needs, todos, _sessions = self.tabs()
        shared = self.one(todos, lambda n: n.todo and "my item" in n.head.plain, "the shared to-do")
        self.assertEqual(sorted(shared.tell), sorted([(parent, "Alpha", True), (other, "Beta", True)]))
        under = {n.session: n.tell for n in all_nodes(needs) if n.todo and "my item" in n.head.plain}
        self.assertEqual(under, {"Alpha": ((parent, "Alpha", True),), "Beta": ((other, "Beta", True),)})
        reminder = self.one(todos, lambda n: n.todo and "the helper's reminder" in n.head.plain, "the reminder")
        self.assertEqual(reminder.tell, ((helper, "wt-helper", True),))

    def test_rows_of_sessions_that_are_not_running_say_so(self):
        gone, stale = sid(), sid()
        self.status_file("gone.json", "Left", gone, updated=standin.iso(-9 * 86400), upcoming=[todo("left behind")])
        self.reg_old("Old", stale)
        needs, todos, sessions = self.tabs()
        self.assertEqual(self.one(needs, lambda n: n.session == "Left" and n.children, "the Needs row").tell,
                         ((gone, "Left", False),))
        for tab in (needs, todos):
            # A file with no registry row behind it has no record that carries its ID: nobody owns the item.
            self.assertEqual(self.one(tab, lambda n: n.todo and "left behind" in n.head.plain, "its item").tell,
                             ((None, "Left", False),))
        self.assertEqual(self.one(sessions, lambda n: n.key.startswith("stale:") and "Old" in n.head.plain, "the stale row").tell,
                         ((stale, "Old", False),))

    def test_an_unattached_helper_carries_its_own_session(self):
        h = sid()
        self.reg("wt-loose", h, pid=standin.PARENT_PID)
        sessions = self.tabs()[2]
        self.assertEqual(self.one(sessions, lambda n: n.key.startswith("orph:"), "the orphan").tell, ((h, "wt-loose", True),))

    def test_headers_carry_nothing(self):
        self.family()
        for tab in self.tabs():
            for n in all_nodes(tab):
                self.assertEqual(bool(n.tell), not n.section, n.key)


if __name__ == "__main__":
    unittest.main()
