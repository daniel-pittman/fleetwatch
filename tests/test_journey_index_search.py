"""Journeys J7 and J8: a refresh killed mid-run, and `search --all` beside a broken index.

Real indexes, built through the real CLI in a temp HOME (tests/fixtures/messy/index_kit.py).
"""
import json
import re
import unittest

from tests.fixtures.messy import index_kit as K
from tests.fixtures.messy.index import rollouts as R
from tests.fixtures.messy.index_kit import OWNERS

STALE = re.compile(r"IndexStale|\bstale\b", re.I)

PLAN = """# Gearbox release plan

The widget gearbox ships in March with the blue harness and the spare axle kit.

## Withdrawn

The quarterly quokkaberry rebate stays private until the board signs off.
"""

PLAN_EDITED = """# Gearbox release plan

The widget gearbox ships in March with the blue harness and the spare axle kit.
"""


@unittest.skipUnless(K.HAVE_MODEL, K.SKIP_EXTRAS)
class KilledRefresh(unittest.TestCase):
    """J7 (L3-06, L3-07): a refresh killed between the corpus write and the build."""

    def test_killed_refresh_warns_until_the_rebuild(self):
        h = K.IndexHome(self)
        h.groups({"team": ["*"]})
        session, sid = OWNERS[0]
        docs = K.write_docs(h.root / "widget-docs", {"plan.md": PLAN})
        name = h.add_docs_index(session, sid, docs)
        first = h.refresh(session, sid, name)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        before = h.search(session, sid, "--index", name, "quokkaberry")
        self.assertEqual(before.returncode, 0, before.stderr)
        self.assertIn("plan.md", before.stdout, "the first build does not hold the text")

        # The user takes the paragraph out, and the next refresh dies (a logout) after it wrote
        # the new corpus and before the engine build finished.
        (docs / "plan.md").write_text(PLAN_EDITED)
        killed = h.refresh(session, sid, name, kill=True)
        self.assertNotEqual(killed.returncode, 0, "the refresh was not killed")

        after = h.search(session, sid, "--index", name, "quokkaberry")
        shown = after.stdout + after.stderr
        self.assertRegex(shown, STALE, "a search of the killed index gives no stale warning:\n"
                         + shown)

        # The backout the plan names: refresh the index, which rebuilds it.
        again = h.refresh(session, sid, name)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        clean = h.search(session, sid, "--index", name, "quokkaberry")
        self.assertEqual(clean.returncode, 0, clean.stderr)
        self.assertNotRegex(clean.stdout + clean.stderr, STALE)
        self.assertNotIn("quokkaberry", clean.stdout.lower())
        kept = h.search(session, sid, "--index", name, "gearbox")
        self.assertIn("plan.md", kept.stdout)
        self.assertNotRegex(kept.stdout + kept.stderr, STALE)


BAD_CONFIGS = {
    "does not parse": "similarity: {backend: tfidf\n  roots: [unclosed\n",
    "is a list": "- corpus_root: x\n- index_path: y\n",
    "chunking": "corpus_root: x\nindex_path: y\nchunking: small\n",
    "labels": "corpus_root: x\nindex_path: y\nlabels: [one, two]\n",
}


@unittest.skipUnless(K.HAVE_MODEL, K.SKIP_EXTRAS)
class AllWithBrokenSibling(unittest.TestCase):
    """J8 (L3-01, L3-03): `search --all` with one index whose search_config.yaml is broken."""

    @classmethod
    def setUpClass(cls):
        cls.texts = {
            OWNERS[0]: {"alpha.md": "# Alpha\n\nThe gearbox torque table lists the blue axle.\n"},
            OWNERS[1]: {"beta.md": "# Beta\n\nGearbox review notes: the axle passed the torque test.\n"},
            OWNERS[2]: {"gamma.md": "# Gamma\n\nArchive of gearbox drawings and axle sketches.\n"},
        }

    def build(self):
        h = K.IndexHome(self)
        h.groups({"team": ["*"]})
        names = {}
        for owner, files in self.texts.items():
            docs = K.write_docs(h.root / ("docs-" + owner[1][:4]), files)
            names[owner] = h.add_docs_index(owner[0], owner[1], docs)
            r = h.refresh(owner[0], owner[1], names[owner])
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return h, names

    def test_healthy_results_do_not_depend_on_the_broken_sibling(self):
        h, names = self.build()
        for why, body in BAD_CONFIGS.items():
            with self.subTest(config=why):
                caller = OWNERS[0]
                healthy = h.search(*caller, "gearbox axle", "--all")
                self.assertEqual(healthy.returncode, 0, healthy.stdout + healthy.stderr)
                base = K.hits(healthy.stdout)
                self.assertEqual({i for i, _ in base}, set(names.values()), healthy.stdout)

                broken = names[OWNERS[2]]
                h.config_file(broken).write_text(body)
                mixed = h.search(*caller, "gearbox axle", "--all")
                self.assertNotIn("Traceback", mixed.stderr)
                self.assertEqual(mixed.returncode, 1, mixed.stdout + mixed.stderr)
                self.assertIn(broken, mixed.stderr, "the broken index is not named")
                if why in ("chunking", "labels"):
                    self.assertIn(f"search_config.yaml {why} must be a mapping", mixed.stderr)
                self.assertEqual([x for x in base if x[0] != broken], K.hits(mixed.stdout),
                                 "the healthy results changed beside the broken index")

                # The backout: fix the hand-edited file (here, remove it) and search again.
                h.config_file(broken).unlink()
                fixed = h.search(*caller, "gearbox axle", "--all")
                self.assertEqual(fixed.returncode, 0, fixed.stdout + fixed.stderr)
                self.assertEqual(K.hits(fixed.stdout), base)

    def test_single_index_search_names_the_broken_config(self):
        h, names = self.build()
        broken = names[OWNERS[2]]
        for why, body in BAD_CONFIGS.items():
            with self.subTest(config=why):
                h.config_file(broken).write_text(body)
                r = h.search(*OWNERS[2], "--index", broken, "gearbox")
                self.assertNotEqual(r.returncode, 0)
                self.assertEqual(len(r.stderr.splitlines()), 1, r.stderr)
                self.assertIn("search_config.yaml", r.stderr)
                if why in ("chunking", "labels"):
                    self.assertIn(f"{why} must be a mapping", r.stderr)


@unittest.skipUnless(K.HAVE_MODEL, K.SKIP_EXTRAS)
class CodexRollouts(unittest.TestCase):
    """A Codex index over a messy rollouts folder (L3-09, L3-11, L3-12)."""

    def codex_index(self, h, folder, docs=None):
        args = ["index", "add", "--source", "codex", "--group", "team", "--path", str(folder)]
        if docs is not None:
            args += ["--docs", str(docs)]
        r = h.as_session(*OWNERS[0], *args)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        name = re.search(r"added index (\S+)", r.stdout).group(1)
        h.overrides(name)
        return name

    def messy(self):
        h = K.IndexHome(self)
        h.groups({"team": ["*"]})
        folder = h.root / "codex-sessions"
        shapes = R.build(folder)
        name = self.codex_index(h, folder)
        r = h.refresh(*OWNERS[0], name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return h, name, shapes

    def look(self, h, name, *query):
        return h.search(*OWNERS[0], "--index", name, "--exact", *query)

    def test_messy_rollouts_index_what_they_can(self):
        h, name, shapes = self.messy()
        self.assertNotIn("No matches", self.look(h, name, "gearbox").stdout,
                         "the good session is missing")
        # The good part of a damaged rollout is still searchable.
        self.assertNotIn("No matches", self.look(h, name, "gasket").stdout)
        if "compressed" in shapes:
            self.assertNotIn("No matches", self.look(h, name, "saffron").stdout)

    def exact_rows(self, h, name, query):
        result = self.look(h, name, "--json", query)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_reply_after_a_bad_timestamp_is_not_merged(self):
        # A reply to a sub-agent message whose timestamp does not parse is not merged into the
        # exchange before it.
        h, name, _ = self.messy()
        previous = self.exact_rows(h, name, "axle")
        self.assertTrue(any("axle parts are the shaft" in row["text"] for row in previous), previous)
        self.assertEqual(self.exact_rows(h, name, "marmalade crates counted"), [],
                         "the reply to a skipped message joined an exchange")

    def test_missing_timestamp_is_not_dated_1970(self):
        h, name, _ = self.messy()
        rows = self.exact_rows(h, name, "bracket")
        self.assertTrue(any("three mounting holes" in row["text"] for row in rows), rows)
        self.assertEqual({row["level"] for row in rows}, {20261214})
        self.assertEqual(self.exact_rows(h, name, "zeppelin"), [], "the undated message was indexed")

    def test_empty_rollouts_folder_with_docs_builds(self):
        h = K.IndexHome(self)
        h.groups({"team": ["*"]})
        folder = h.root / "codex-sessions"
        folder.mkdir()
        docs = K.write_docs(h.root / "codex-docs", {"guide.md": "# Guide\n\nThe widget lathe guide.\n"})
        name = self.codex_index(h, folder, docs)
        r = h.refresh(*OWNERS[0], name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("EmptyCorpus", r.stdout + r.stderr)
        found = h.search(*OWNERS[0], "--index", name, "lathe")
        self.assertIn("guide.md", found.stdout, found.stdout + found.stderr)


if __name__ == "__main__":
    unittest.main()
