"""Needs you also holds his overdue, due-today and undated items."""
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from test_fleetwatch import NOW, Env, dstr, iso, render_env, up_env  # noqa: E402
from fleetwatch import data, index_health, views  # noqa: E402


def view_of(e):
    sections, stale, _w = e.run()
    return data.build_view(sections, NOW, 21, stale)


def names(view):
    return [x["name"] for x in view["for_you"]]


class OnNeedsTests(unittest.TestCase):
    def test_legacy_false_item_is_in_needs_and_overdue(self):
        view = view_of(up_env([{"what": "Send the form", "due": dstr(-3), "yours": False}]))
        self.assertEqual(names(view), ["Alpha"])
        needs = views.needs_nodes(view, NOW)[0]
        self.assertRegex(needs.children[0].head.plain, r"^Overdue \(.+\): Send the form$")
        todos = views.todo_nodes(view, NOW, mode="time")
        self.assertEqual(todos[0].head.plain, "Overdue · 1")
        self.assertIn("✎ overdue Send the form", todos[0].children[0].children[0].head.plain)

    def test_keyless_undated_item_needs_a_date(self):
        view = view_of(up_env([{"what": "Send the form"}]))
        self.assertEqual(names(view), ["Alpha"])
        self.assertEqual(views.needs_nodes(view, NOW)[0].children[0].head.plain,
                         "Needs a date: Send the form")

    def test_stored_nonboolean_yours_is_ignored(self):
        view = view_of(up_env([{"what": "Send the form", "due": dstr(0), "yours": "yes"}]))
        self.assertEqual(names(view), ["Alpha"])
        self.assertEqual([t["what"] for t in view["for_you"][0]["tasks"]], ["Send the form"])
        self.assertEqual(view["up_warnings"], [])

    def test_each_kind_puts_a_session_on_needs(self):
        for label, item in (("overdue", {"what": "A", "due": dstr(-2), "yours": True}),
                            ("today", {"what": "A", "due": dstr(0), "yours": True}),
                            ("undated", {"what": "A", "yours": True})):
            view = view_of(up_env([item]))
            self.assertEqual(names(view), ["Alpha"], label)
            self.assertEqual([t["kind"] for t in view["for_you"][0]["tasks"]], [label])

    def test_tomorrow_does_not_put_a_session_on_needs(self):
        view = view_of(up_env([{"what": "A", "due": dstr(1)}]))
        self.assertEqual(names(view), [])

    def test_timed_item_today_is_overdue_once_the_time_has_passed(self):
        from datetime import datetime
        now = datetime.fromtimestamp(NOW, data.LOCAL_TZ)
        past = now.replace(hour=0, minute=0, second=1).isoformat()
        # The last instant of today, so F is still ahead of NOW when the suite starts at 23:59.
        future = now.replace(hour=23, minute=59, second=59, microsecond=999999).isoformat()
        view = view_of(up_env([{"what": "P", "due": past, "yours": True},
                               {"what": "F", "due": future, "yours": True}]))
        kinds = {t["what"]: t["kind"] for t in view["for_you"][0]["tasks"]}
        self.assertEqual(kinds["F"], "today")
        if now.hour or now.minute:
            self.assertEqual(kinds["P"], "overdue")

    def test_remind_strings_count_as_undated(self):
        e = up_env([])
        e.status("a.json", session="Alpha", updated=iso(-60), remind=["call ITS"])
        self.assertEqual(names(view_of(e)), ["Alpha"])


class RowTests(unittest.TestCase):
    ITEMS = [{"what": "zeta", "yours": True},
             {"what": "today B", "due": dstr(0), "yours": True},
             {"what": "late newer", "due": dstr(-1), "yours": True},
             {"what": "late older", "due": dstr(-3), "yours": True},
             {"what": "alpha", "yours": True},
             {"what": "look again", "due": dstr(-2), "kind": "checkin", "yours": True},
             {"what": "look today", "due": dstr(0), "kind": "checkin", "yours": True}]

    def test_labels_and_order(self):
        from datetime import timedelta
        today = data.datetime.fromtimestamp(NOW, data.LOCAL_TZ).date()
        d = lambda n: (today + timedelta(days=n)).strftime("%b %-d")
        text = render_env(up_env(self.ITEMS))
        fy = text[text.index("FOR YOU"):text.index("COMING UP")].splitlines()[1:]
        got = [ln.strip() for ln in fy if ":" in ln]
        # overdue first (oldest due first), then due today, then undated by text
        self.assertEqual(got, [
            "Overdue (%s): late older" % d(-3),
            "Check-in overdue (%s): look again" % d(-2),
            "Overdue (%s): late newer" % d(-1),
            "Check in today: look today",
            "Due today: today B",
            "Needs a date: alpha",
            "Needs a date: zeta"])

    def test_due_today_shows_its_time(self):
        # The clock is pinned to noon so the 11:00 PM item is still ahead at any wall time.
        from datetime import datetime
        from unittest import mock
        import test_fleetwatch
        noon = datetime.fromtimestamp(NOW, data.LOCAL_TZ).replace(hour=12, minute=0, second=0)
        late = noon.replace(hour=23).isoformat()
        with mock.patch.object(test_fleetwatch, "NOW", noon.timestamp()):
            text = render_env(up_env([{"what": "ship", "due": late, "yours": True}]))
        self.assertIn("Due today 11:00 PM: ship", text)

    def test_tui_rows_precede_questions_and_jump_to_the_session(self):
        view = view_of(up_env([{"what": "A", "due": dstr(-2), "yours": True}], questions=["q?"]))
        node = views.needs_nodes(view, NOW)[0]
        plain = [c.head.plain for c in node.children]
        self.assertTrue(plain[0].startswith("Overdue ("), plain)
        self.assertTrue(plain[1].startswith("1. q?"), plain)
        self.assertEqual(node.children[0].session, "Alpha")


class SortTests(unittest.TestCase):
    def test_overdue_leads_under_every_sort(self):
        e = Env()
        e.reg("Alpha", "s1")
        e.reg("Zed", "s2")
        e.status("a.json", session="Alpha", updated=iso(-60), questions=["q1", "q2", "q3"])
        e.status("z.json", session="Zed", updated=iso(-600),
                 upcoming=[{"what": "late", "due": dstr(-1), "yours": True}])
        view = view_of(e)
        for sort in ("oldest", "count", "recent", "name"):
            self.assertEqual([n.session for n in views.needs_nodes(view, NOW, sort)], ["Zed", "Alpha"], sort)
        self.assertEqual(names(view), ["Zed", "Alpha"])

    def test_stuck_leads_overdue_under_every_sort(self):
        e = Env()
        e.reg("Alpha", "s1")
        e.status("a.json", session="Alpha", updated=iso(-60),
                 upcoming=[{"what": "late", "due": dstr(-1), "yours": True}])
        e.reg("Zed", "s2", status="blocked", age=100)
        e.status("z.json", session="Zed", updated=iso(-60), questions=[])
        view = view_of(e)
        for sort in ("oldest", "count", "recent", "name"):
            self.assertEqual([n.session for n in views.needs_nodes(view, NOW, sort)], ["Zed", "Alpha"], sort)
        self.assertEqual(names(view), ["Zed", "Alpha"])
        self.assertLess(render_env(e).index("Zed"), render_env(e).index("Alpha"))

    def test_stabilise_keeps_the_seen_order_for_ties(self):
        e = Env()
        for n in ("Aa", "Bb"):
            e.reg(n, n)
            e.status(n + ".json", session=n, updated=iso(-60), questions=["q"])
        nodes = views.needs_nodes(view_of(e), NOW, "name")
        again = views.stabilise(nodes, [views.node_key("needs", ("s", "Bb")), views.node_key("needs", ("s", "Aa"))])
        self.assertEqual([n.session for n in again], ["Aa", "Bb"])   # name sort ranks Aa first
        nodes = views.needs_nodes(view_of(e), NOW, "oldest")
        order = [n.key for n in views.stabilise(nodes, [views.node_key("needs", ("s", "Bb")), views.node_key("needs", ("s", "Aa"))])]
        self.assertEqual(order, [views.node_key("needs", ("s", "Bb")), views.node_key("needs", ("s", "Aa"))])


class HeaderTests(unittest.TestCase):
    ITEMS = [{"what": "late", "due": dstr(-2), "yours": True},
             {"what": "now", "due": dstr(0), "yours": True},
             {"what": "n1", "yours": True}, {"what": "n2", "yours": True}, {"what": "n3", "yours": True}]

    def parts(self, e, short=False):
        return [t for t, _s in views.needs_parts(view_of(e), short)]

    def test_counts_full_and_short(self):
        e = up_env(self.ITEMS, questions=["a", "b"])
        self.assertEqual(self.parts(e), ["2 questions", "1 overdue", "1 due today", "3 need a date"])
        self.assertEqual(self.parts(e, True), ["2 q", "1 overdue", "1 today", "3 undated"])
        plain = views.header_text(view_of(e), [1, 0, 0], NOW, []).plain
        self.assertIn("2 questions · 1 overdue · 1 due today · 3 need a date", plain)
        self.assertNotIn("need you", plain)
        self.assertEqual(plain.count("overdue"), 1)

    def test_overdue_count_includes_every_item(self):
        e = up_env(self.ITEMS + [{"what": "Send the form", "due": dstr(-2), "kind": "deadline"}])
        self.assertIn("2 overdue", self.parts(e))

    def test_short_header_fits_sixty_columns_up_to_the_counts(self):
        e = up_env(self.ITEMS, questions=["a", "b"])
        plain = views.header_text(view_of(e), [1, 0, 0], NOW, [], short=True).plain
        self.assertLessEqual(len(plain.split(" · 0 working")[0]), 60)

    def test_nothing_needs_you(self):
        plain = views.header_text(view_of(up_env([])), [0, 0, 0], NOW, []).plain
        self.assertIn("nothing needs you", plain)

    def test_text_header_at_full_and_narrow_width(self):
        e = up_env(self.ITEMS, questions=["a", "b"])
        self.assertIn("2 questions · 1 overdue · 1 due today · 3 need a date", render_env(e, width=140))
        narrow = render_env(e, width=60)
        self.assertIn("2 q", narrow)
        self.assertIn("3 undated", narrow)
        self.assertTrue(all(len(ln) <= 60 for ln in narrow.splitlines()))


class GoneSessionTests(unittest.TestCase):
    def setUp(self):
        self.e = Env()
        self.e.status("gone.json", session="Gone Session", updated=iso(-5 * 86400 * 4),
                      upcoming=[{"what": "send the form", "due": dstr(-1), "yours": True},
                                {"what": "file the report", "due": dstr(-1), "kind": "deadline"}])

    def test_item_of_a_session_with_no_row_still_shows(self):
        view = view_of(self.e)
        self.assertEqual(names(view), ["Gone Session"])
        self.assertEqual([t["what"] for t in view["for_you"][0]["tasks"]], ["file the report", "send the form"])
        self.assertEqual(view["rows"], [])

    def test_stopped_sessions_legacy_false_item_shows(self):
        self.e.status("gone.json", session="Gone Session", updated=iso(-20 * 86400),
                      upcoming=[{"what": "Send the form", "due": dstr(-2), "yours": False}])
        view = view_of(self.e)
        self.assertEqual(names(view), ["Gone Session"])
        self.assertEqual([t["what"] for t in view["for_you"][0]["tasks"]], ["Send the form"])

    def test_once_output_lists_it(self):
        text = render_env(self.e)
        self.assertIn("FOR YOU", text)
        self.assertIn("Gone Session", text)
        self.assertIn("send the form", text)

    def test_tui_row_builds(self):
        node = views.needs_nodes(view_of(self.e), NOW)[0]
        self.assertTrue(node.children[0].head.plain.startswith("Overdue ("))


class CheckinKindTests(unittest.TestCase):
    def test_checkin_is_a_known_kind_and_behaves_like_todo(self):
        self.assertIn("checkin", data.KINDS)
        e = up_env([{"what": "look", "due": dstr(5), "kind": "checkin", "yours": True}])
        view = view_of(e)
        self.assertEqual([r["kind"] for r in data.timeline_rows(view["timeline"])], ["checkin"])
        _, dated = views.todo_rows(view)
        self.assertEqual([r["what"] for r in dated], ["look"])
        self.assertEqual(names(view), [])


class NeedsFilterModelTests(unittest.TestCase):
    def test_each_choice_selects_session_rows_and_matching_children(self):
        e = Env()
        rows = (("Past", "o1", "idle"), ("Today", "d1", "idle"),
                ("Undated", "t1", "idle"), ("Question", "q1", "idle"),
                ("Blocked", "b1", "blocked"), ("Waiting", "w1", "waiting"))
        for name, sid, state in rows:
            e.reg(name, sid, status=state)
        e.status("o.json", session="Past", updated=iso(-60), questions=["Can this ship?"],
                 upcoming=[{"what": "Past task", "due": dstr(-2), "yours": True},
                           {"what": "Undated task", "yours": True}])
        e.status("d.json", session="Today", updated=iso(-60),
                 upcoming=[{"what": "Today task", "due": dstr(0), "yours": True}])
        e.status("t.json", session="Undated", updated=iso(-60),
                 upcoming=[{"what": "Another task", "yours": True}])
        e.status("q.json", session="Question", updated=iso(-60), questions=["Choose the release?"])
        for name, sid in (("Blocked", "b1"), ("Waiting", "w1")):
            e.status(sid + ".json", session=name, updated=iso(-60))
        view = view_of(e)
        expected = {
            "urgent": {"Past", "Blocked", "Waiting"}, "overdue": {"Past"},
            "due today": {"Today"}, "blocked": {"Blocked", "Waiting"},
            "health": set(), "questions": {"Past", "Question"},
            "to-dos": {"Past", "Today", "Undated"},
            "all": {name for name, _sid, _state in rows},
        }
        for choice, wanted in expected.items():
            filtered = views.filtered_needs(view, choice)
            self.assertEqual(set(names(filtered)), wanted, choice)
        overdue = views.filtered_needs(view, "overdue")["for_you"][0]
        self.assertEqual([t["what"] for t in overdue["tasks"]], ["Past task"])
        self.assertEqual(overdue["qs"], [])
        self.assertEqual(views.breakdown(needs=[overdue])["overdue"], 1)
        self.assertEqual(views.breakdown(needs=[overdue])["question"], 0)
        original = next(x for x in view["for_you"] if x["name"] == "Past")
        self.assertEqual(len(original["tasks"]), 2)
        self.assertEqual(len(original["qs"]), 1)

    def test_only_prompt_filters_keep_prompt_details_and_sort_priority(self):
        e = Env()
        for name, sid, state in (("A Normal", "n1", "idle"), ("Z Prompt", "p1", "waiting"),
                                 ("Helper Owner", "h1", "idle")):
            e.reg(name, sid, status=state)
            e.status(sid + ".json", session=name, sessionId=sid, updated=iso(-60),
                     questions=["Choose a color?"], upcoming=[
                         {"what": "Past task", "due": dstr(-2), "yours": True},
                         {"what": "Today task", "due": dstr(0), "yours": True},
                         {"what": "Undated task", "yours": True}])
        view = view_of(e)
        helper_owner = next(x for x in view["for_you"] if x["name"] == "Helper Owner")
        helper_owner.update(silent=60, quiet=15)
        helper_owner["helper_stuck"] = [({"name": "Widget Helper", "sessionId": "child1"}, 60)]
        for choice in ("urgent", "overdue", "due today", "blocked", "questions", "to-dos", "all"):
            filtered = views.filtered_needs(view, choice)
            for sort in ("oldest", "count", "recent", "name"):
                nodes = views.needs_nodes(filtered, NOW, sort)
                if choice not in ("all", "urgent", "blocked"):
                    if sort == "name":
                        self.assertEqual(nodes[0].session, "A Normal")
                    for node in nodes:
                        self.assertNotIn("stuck", node.head.plain)
                        self.assertNotIn("silent", node.head.plain)
                        self.assertFalse(any(c.helper or "no status" in c.head.plain for c in node.children))
                        if node.session == "Z Prompt":
                            self.assertNotIn("idle", node.head.plain)
                    continue
                self.assertEqual({n.session for n in nodes[:2]}, {"Helper Owner", "Z Prompt"},
                                 (choice, sort))
                by_name = {n.session: n for n in nodes}
                self.assertIn("stuck on a prompt", by_name["Z Prompt"].head.plain)
                self.assertIn("a helper is stuck", by_name["Helper Owner"].head.plain)
        self.assertEqual(set(names(views.filtered_needs(view, "blocked"))),
                         {"Z Prompt", "Helper Owner"})

    def test_group_counts_and_unmatched_sections_follow_the_filter(self):
        view = view_of(up_env([{"what": "Past task", "due": dstr(-2), "yours": True},
                               {"what": "Undated task", "yours": True}], questions=["Can this ship?"]))
        owner = view["for_you"][0]
        owner["persona_health"] = {"name": "Builder", "problem": "config refused"}
        group = views.Grouping({owner["name"]: "Widget"}, ["Widget"])
        watch = SimpleNamespace(sid=None, key="watch-run", error="offline")
        index = index_health.Health("Widget Index", "Widget", "plain", "failed", reason="build")

        def needs(choice):
            tabs, _seen = views.build_tabs(view, [], NOW, grouping=group, indexes=[index], watches=[watch],
                                           personas=[owner], needs_filter=choice)
            return tabs[0]

        self.assertEqual([n.head.plain for n in needs("all") if n.section],
                         ["Widget · 1 question · 1 overdue · 1 to-do", "Indexes · 1", "Watches · 1",
                          "Personas · 1"])
        self.assertEqual([n.head.plain for n in needs("health")],
                         ["Indexes · 1", "Watches · 1", "Personas · 1"])
        filtered = needs("overdue")
        self.assertEqual([n.head.plain for n in filtered], ["Widget · 1 overdue"])
        self.assertEqual([n.head.plain for n in filtered[0].children[0].children][0].split(": ")[1],
                         "Past task")


if __name__ == "__main__":
    unittest.main()
