"""Journey J9: names the scrubber catches stay out of search, in every messy shape (L3-05).

A user indexes notes that hold roster entries ("SURNAME, Given-name"), lists the people in the
index's denylist so the scanner knows them, refreshes, and searches for each piece of each name.
"""
import re
import unittest

from tests.fixtures.messy import index_kit as K
from tests.fixtures.messy.index import names as N
from tests.fixtures.messy.index_kit import OWNERS


def found(fragment, output):
    return re.search(r"(?<![^\W\d_])%s(?![^\W\d_])" % re.escape(fragment), output, re.I)


@unittest.skipUnless(K.HAVE_MODEL, K.SKIP_EXTRAS)
class ScrubbedNamesStayScrubbed(unittest.TestCase):

    def test_no_fragment_of_a_listed_name_is_searchable(self):
        shapes = N.journey_names()
        h = K.IndexHome(self)
        h.groups({"team": ["*"]})
        session, sid = OWNERS[0]
        lines = ["# Widget release notes", ""]
        for i, (_, entry) in enumerate(shapes):
            lines.append(N.TEMPLATES[i % len(N.TEMPLATES)].format(e=entry))
            lines.append("")
        docs = K.write_docs(h.root / "widget-notes", {"release-notes.md": "\n".join(lines)})
        name = h.add_docs_index(session, sid, docs)
        (h.registry_dir / name / "deny.txt").write_text(N.denylist([e for _, e in shapes]))
        h.edit_entry(name, lambda e: e["privacy"].update(denylist="%s/deny.txt" % name))
        r = h.refresh(session, sid, name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

        probe = h.search(session, sid, "--index", name, "gearbox")
        self.assertIn("release-notes.md", probe.stdout, "the notes were not indexed")
        leaks = []
        for shape, entry in shapes:
            for frag in N.fragments(entry):
                out = h.search(session, sid, "--index", name, "--exact", frag)
                if found(frag, out.stdout):
                    leaks.append("%s (%s): %r" % (entry, shape, frag))
        self.assertEqual(leaks, [], "name fragments still searchable:\n" + "\n".join(leaks))


if __name__ == "__main__":
    unittest.main()
