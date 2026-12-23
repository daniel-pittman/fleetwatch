"""Invariants on indexes and search that a user relies on, checked through the real CLI.

- A killed refresh never leaves an index searchable without a stale warning (L3-06, L3-07).
- Healthy `search --all` results do not depend on a broken sibling (L3-01): a differential test.
- An index name a shell or a folder cannot hold is refused before anything is stored.
"""
import hashlib
import re
import unittest

try:
    import yaml
except ImportError:      # the memory extra is not installed; the tests skip
    yaml = None

import tests.fixtures.messy.index_kit as K
from tests.fixtures.messy.index_kit import OWNERS

STALE = re.compile(r"IndexStale|\bstale\b", re.I)


def tree_digest(folder):
    h = hashlib.sha256()
    for p in sorted(folder.rglob("*")):
        h.update(str(p.relative_to(folder)).encode())
        if p.is_file():
            h.update(p.read_bytes())
    return h.hexdigest()


class _ClassCleanup:
    """Lets a class-level fixture register its cleanup the way a test does."""

    def __init__(self, cls):
        self.addCleanup = cls.addClassCleanup


@unittest.skipUnless(K.HAVE_MODEL, K.SKIP_EXTRAS)
class KilledRefreshIsNeverSilent(unittest.TestCase):

    BODY = ("# Widget notes\n\nThe widget gearbox ships in March.\n\n"
            "## Pricing\n\nThe quokkaberry discount applies to the spring batch.\n\n"
            "## Contacts\n\nWrite to quilla@example.com about the gearbox.\n")

    def build(self, allow=False):
        h = K.IndexHome(self)
        h.groups({"team": ["*"]})
        docs = K.write_docs(h.root / "widget-docs", {"notes.md": self.BODY, "extra.md":
                                                    "# Extra\n\nThe zeppelin axle spec.\n"})
        name = h.add_docs_index(*OWNERS[0], docs)
        if allow:
            self.allow_email(h, name, True)
        r = h.refresh(*OWNERS[0], name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return h, docs, name

    def edit(self, h, docs, name):
        (docs / "notes.md").write_text(self.BODY.replace(
            "The quokkaberry discount applies to the spring batch.", "Pricing is pending."))
        return "quokkaberry"

    def delete(self, h, docs, name):
        (docs / "extra.md").unlink()
        return "zeppelin"

    def allow_email(self, h, name, allowed):
        path = h.registry_dir / name / "scan_allowlist.yaml"
        spec = yaml.safe_load(path.read_text()) or {}
        spec["emails"] = ["quilla@example.com"] if allowed else []
        path.write_text(yaml.safe_dump(spec))

    def withhold(self, h, docs, name):
        # The user takes an address off the allowlist: the scrubber now withholds text it let by.
        self.allow_email(h, name, False)
        return "quilla"

    def test_a_killed_refresh_never_serves_removed_text_without_a_warning(self):
        for change in (self.edit, self.delete, self.withhold):
            with self.subTest(change=change.__name__):
                h, docs, name = self.build(allow=change == self.withhold)
                if change == self.withhold:
                    before = h.search(*OWNERS[0], "--index", name, "--exact", "quilla")
                    self.assertEqual(before.returncode, 0, before.stderr)
                    self.assertIn("quilla", before.stdout.lower(), "the allowlist did not apply")
                word = change(h, docs, name)
                killed = h.refresh(*OWNERS[0], name, kill=True)
                self.assertNotEqual(killed.returncode, 0, "the refresh was not killed")
                after = h.search(*OWNERS[0], "--index", name, "--exact", word)
                shown = after.stdout + after.stderr
                self.assertEqual(after.returncode, 1, shown)
                self.assertRegex(after.stderr, STALE)
                self.assertIn("fleetwatch index refresh " + name, after.stderr)
                self.assertNotIn(word, after.stdout.lower())


@unittest.skipUnless(K.HAVE_MODEL, K.SKIP_EXTRAS)
class AllSearchDifferential(unittest.TestCase):

    QUERIES = ("gearbox", "axle torque", "drawings sketches", "blue")
    BROKEN = ("similarity: {backend: tfidf\n  roots: [unclosed\n", "- corpus_root: x\n- y\n",
              "42\n")

    @classmethod
    def setUpClass(cls):
        h = cls.h = K.IndexHome(_ClassCleanup(cls))
        h.groups({"team": ["*"]})
        texts = {
            OWNERS[0]: {"alpha.md": "# Alpha\n\nThe gearbox torque table lists the blue axle.\n"},
            OWNERS[1]: {"beta.md": "# Beta\n\nGearbox review: the axle passed the torque test.\n"},
            OWNERS[2]: {"gamma.md": "# Gamma\n\nGearbox drawings and axle sketches, all blue.\n"},
        }
        cls.names = []
        for owner, files in texts.items():
            docs = K.write_docs(h.root / ("docs-" + owner[1][:4]), files)
            name = h.add_docs_index(owner[0], owner[1], docs)
            r = h.refresh(owner[0], owner[1], name)
            assert r.returncode == 0, r.stdout + r.stderr
            cls.names.append(name)

    def run_all(self, query):
        return self.h.search(*OWNERS[0], query, "--all")

    def test_healthy_results_are_the_same_with_and_without_a_broken_sibling(self):
        base = {}
        for q in self.QUERIES:
            r = self.run_all(q)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            base[q] = K.hits(r.stdout)
        for broken in self.names[1:]:
            for body in self.BROKEN:
                self.h.config_file(broken).write_text(body)
                try:
                    for q in self.QUERIES:
                        with self.subTest(broken=broken, config=body[:12], query=q):
                            r = self.run_all(q)
                            self.assertEqual(K.hits(r.stdout),
                                             [x for x in base[q] if x[0] != broken],
                                             r.stdout + r.stderr[-600:])
                finally:
                    self.h.config_file(broken).unlink()


@unittest.skipUnless(K.HAVE_EXTRAS, K.SKIP_EXTRAS)
class IndexNamesAShellCannotMisread(unittest.TestCase):

    def test_names_with_spaces_or_metacharacters_are_refused_with_nothing_stored(self):
        h = K.IndexHome(self)
        h.groups({"team": ["*"]})
        docs = K.write_docs(h.root / "widget-docs", {"a.md": "# A\n\nwidget\n"})
        h.transcript(OWNERS[0][1], [{"type": "user", "sessionId": OWNERS[0][1], "uuid": "u1",
                                     "timestamp": "2026-12-14T16:00:00Z",
                                     "message": {"role": "user", "content": "hi"}}])
        before = tree_digest(h.config)
        for bad in ("widget notes", "widget;touch x", "$(id)", "widget`x`", "../widget",
                    "widget|tee", "Widget"):
            with self.subTest(name=bad):
                r = h.as_session(*OWNERS[0], "index", "add", "--group", "team", "--name", bad,
                                 "--docs", str(docs))
                self.assertNotEqual(r.returncode, 0, r.stdout)
                self.assertIn("not valid", r.stderr)
                self.assertEqual(tree_digest(h.config), before, "something was stored")


if __name__ == "__main__":
    unittest.main()
