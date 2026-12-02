"""Unnamed status files attach to their session without a rename note."""
from unittest import mock

import standin
from test_v7 import NOW, Tree

from fleetwatch import data, render_text, views


class UnnamedStatusBoard(Tree):
    tag = "unnamed: /rename it"

    def write_unnamed(self, **fields):
        self.status("docs-abcdef01.json", session="docs abcdef01", sessionId="abcdef01-2345",
                    updated=standin.iso(-60), unnamed=True, **fields)

    def setUp(self):
        super().setUp()
        self.reg("Quick Fox", "abcdef01-2345")

    def once(self):
        sections, stale, warnings = standin.collect_view(self.paths)
        with mock.patch.object(render_text, "collect", return_value=(sections, stale, NOW, warnings)):
            return render_text.snapshot(24 * 3600, False, data.DEFAULT_HORIZON_DAYS, False, self.paths)

    def assert_dim_tag(self, node):
        self.assertIn(self.tag, node.head.plain)
        self.assertTrue(any(span.style == views.DIM and node.head.plain[span.start:span.end] == self.tag
                            for span in node.head.spans))

    def test_unnamed_needs_you_head_and_once(self):
        self.write_unnamed(questions=["Which form?"])
        view, _ = self.view()
        self.assert_dim_tag(views.needs_nodes(view, NOW)[0])
        self.assertIn(self.tag, self.once())

    def test_unnamed_sessions_head_has_no_rename_note(self):
        self.write_unnamed(working_on="Reviewing docs")
        view, _ = self.view()
        self.assertIsNone(view["rows"][0]["renamed_from"])
        node = views.sessions_nodes(view, [], NOW)[0].children[0]
        self.assert_dim_tag(node)
        self.assertNotIn("renamed from", " ".join(text.plain for _, text in node.body))
        self.assertNotIn("renamed from", self.once())

    def test_unnamed_once_lists_idle_working_and_quiet(self):
        for state, extra in (("idle", {}), ("busy", {}), ("busy", {"cadence_min": 0.5})):
            with self.subTest(state=state, extra=extra):
                self.reg("Quick Fox", "abcdef01-2345", extra={"status": state})
                self.write_unnamed(**extra)
                self.assertIn(self.tag, self.once())

    def test_unnamed_gone_task_keeps_tag(self):
        self.status("gone-abcd1234.json", session="gone abcd1234", sessionId="abcd1234-5678",
                    updated=standin.iso(-60), unnamed=True,
                    upcoming=[{"what": "Send form", "due": "2026-10-16", "yours": True}])
        sections, stale, _ = standin.collect_view(self.paths)
        view = data.build_view(sections, NOW, stale=stale)
        self.assert_dim_tag(views.needs_nodes(view, NOW)[0])
