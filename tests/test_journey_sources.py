"""Journey J10: declaring a source whose follow child no index reads, fixing it, and the scheduled
check on a docs root with a large node_modules (L4-01, L4-02, L4-08).

A session declares a web source through `write-status`. Its follow child stores a `.txt` copy
that no index include selects, so it would fail on every run: the declaration must be refused
with nothing stored. With the child fixed the declaration is accepted. The scheduled check then
validates the source on a docs root holding a large `node_modules`, a `.git` and a symlinked
folder: it must not walk `node_modules` or `.git` (counted by directory listings, not by time).
"""
import json
import os
import unittest
from unittest import mock

import yaml

from tests.fixtures.messy import harness
from tests.fixtures.messy.sources import tree

from fleetwatch import data, settings, watches  # noqa: E402
from fleetwatch.memory import refresh  # noqa: E402

NAME, SID = "Widget Docs", harness.BBBB
PARENT = "<main><h1>Rules</h1><a href='/rules/current.html'>Current rules</a></main>"
CHILD = "<main><p>Rule 1: widgets ship on Tuesdays.</p></main>"


class SourcesJourney(unittest.TestCase):
    def setUp(self):
        self.h = harness.Home(self)
        self.docs = tree.build(self.h.root / "widget-docs")
        reg = self.h.config / "indexes"
        (reg / "registry.d").mkdir(parents=True)
        (reg / "registry.yaml").write_text(yaml.safe_dump({"groups": {"team": {"readers": ["*"]}}}))
        (reg / "registry.d" / "widget.yaml").write_text(yaml.safe_dump({"indexes": {"widget-docs": {
            "group": "team", "owner_session": NAME, "owner_session_id": SID,
            "docs": [{"path": str(self.docs), "include": ["**/*.md"], "label": "widget-docs"}]}}}))

    def source(self, child_text="current.txt", **follow):
        notes = self.docs / "notes"
        return {"kind": "source", "label": "rules", "url": "https://example.com/rules",
                "dest": str(notes / "rules.html"), "text": str(notes / "rules.md"),
                "follow": {"link": r"current\.html", "dest": str(notes / "current.html"),
                           "text": str(notes / child_text), **follow}}

    def reference_copy(self):
        """A source kept beside the notes but out of every index (index: false)."""
        return {"kind": "source", "label": "changelog", "url": "https://example.com/changelog",
                "dest": str(self.docs / "notes" / "changelog.html"), "index": False}

    def declare(self, *watch_list):
        payload = {"working_on": "tracking the widget shipping rules", "watches": list(watch_list)}
        return self.h.as_session(NAME, SID, "write-status", payload=payload)

    def stored_watches(self):
        path = self.h.status / "widget-docs.json"
        return json.loads(path.read_text()).get("watches", []) if path.exists() else []

    def scheduled_check(self, fetched):
        """The scheduled `watch run`, in this process, counting every directory it lists."""
        listed = []
        real_scandir, real_listdir = os.scandir, os.listdir

        def scandir(path="."):
            listed.append(os.fspath(path))
            return real_scandir(path)

        def listdir(path="."):
            listed.append(os.fspath(path))
            return real_listdir(path)

        def fetcher(url):
            fetched.append(url)
            return (200, (CHILD if url.endswith("current.html") else PARENT).encode())

        with mock.patch.dict(os.environ, self.h.env, clear=True):
            previous = refresh.SETTINGS
            self.addCleanup(refresh.configure, previous)
            refresh.configure(settings.indexer(cfg_dir=self.h.config))
            with mock.patch.object(os, "scandir", scandir), mock.patch.object(os, "listdir", listdir), \
                    open(os.devnull, "w") as quiet:
                watches.run(paths=data.default_paths(), out=quiet, fetcher=fetcher,
                            indexer=lambda *a, **k: None)
        return listed

    def test_a_child_no_include_selects_is_refused_then_fixed(self):
        refused = self.declare(self.source(child_text="current.txt"))
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("current.txt", refused.stderr)
        self.assertEqual(self.stored_watches(), [], "a refused declaration must store nothing")

        accepted = self.declare(self.source(child_text="current.md"))
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual([w["label"] for w in self.stored_watches()], ["rules"])

    def test_the_scheduled_check_does_not_walk_node_modules_or_git(self):
        accepted = self.declare(self.source(child_text="current.md"), self.reference_copy())
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        fetched = []
        listed = self.scheduled_check(fetched)
        self.assertEqual(sorted(fetched), ["https://example.com/changelog", "https://example.com/rules",
                                           "https://example.com/rules/current.html"])
        heavy = [p for p in listed if "node_modules" in p.split(os.sep) or ".git" in p.split(os.sep)]
        self.assertEqual(heavy, [], "the check listed %d folders inside node_modules or .git" % len(heavy))

    def test_an_empty_follow_exclude_does_not_drop_the_child(self):
        declared = self.declare(self.source(child_text="current.md", exclude=""))
        if declared.returncode != 0:
            # Refusing the empty pattern at declaration is a fine outcome; it must say why.
            self.assertIn("exclude", declared.stderr)
            self.assertEqual(self.stored_watches(), [])
            return
        fetched = []
        self.scheduled_check(fetched)
        self.assertIn("https://example.com/rules/current.html", fetched,
                      "an empty exclude pattern silently stopped the follow")


if __name__ == "__main__":
    unittest.main()
