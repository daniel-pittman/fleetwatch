"""Generated metamorphic tests for the scrubber (privacy_scan), on roster entries (L3-05).

A roster entry the scanner catches ("SURNAME, Given") must stay caught when its given name is
hyphenated (with a capital or a lowercase part), recased after the hyphen, given diacritics, or
moved next to punctuation; and no run of two or more letters from it may survive the scan.
The scanner knows each surname from the index's denylist, as a user would list them, so the
outcome does not depend on spaCy's tagging. Profiles: tests/fixtures/messy/hypo.py.
"""
import importlib.util
from pathlib import Path
import random
import re
import tempfile
import unittest

from tests.fixtures.messy.hypo import HAVE, SKIP_REASON, example, given, st

HAVE_SCANNER = (importlib.util.find_spec("spacy") is not None
                and importlib.util.find_spec("en_core_web_sm") is not None
                and importlib.util.find_spec("yaml") is not None)
SKIP_SCANNER = "the memory extra (spaCy with en_core_web_sm, PyYAML) is not installed"

if HAVE_SCANNER:
    from fleetwatch.memory import privacy_scan
    from tests.fixtures.messy.index import names as N


def leaked(entry, out):
    """Fragments of `entry` (two or more letters) still in the scanned text `out`."""
    return [f for f in N.fragments(entry)
            if re.search(r"(?<![^\W\d_])%s(?![^\W\d_])" % re.escape(f), out, re.I)]


@unittest.skipUnless(HAVE, SKIP_REASON)
@unittest.skipUnless(HAVE_SCANNER, SKIP_SCANNER)
class RosterNamesStayCaught(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.folder = Path(cls._tmp.name)
        (cls.folder / "allow.yaml").write_text("version: 1\n")
        cls.pool = N.surname_pool()
        cls.scanners = {}

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def scan(self, surname, text):
        """`text` through a scanner whose denylist lists `surname` (and its accent-free form)."""
        key = surname
        if key not in self.scanners:
            deny = self.folder / ("deny-%d.txt" % len(self.scanners))
            deny.write_text(N.denylist([surname + ", x"]))
            self.scanners[key] = privacy_scan.Scanner(self.folder / "allow.yaml", deny)
        return self.scanners[key].scan_text(text)[0]

    def check(self, surname, entry, template):
        words = N.template_words()
        if any(f.lower() in words for f in N.fragments(entry)):
            return
        out = self.scan(surname, template.format(e=entry))
        self.assertEqual(leaked(entry, out), [], "%r scanned to %r" % (entry, out))

    @given(seed=st.integers(0, 2 ** 32 - 1), shape=st.sampled_from(
        ("plain", "hyphen-low", "hyphen-cap", "accent-given")),
        context=st.sampled_from(N.CONTEXTS if HAVE_SCANNER else ("{n}",)),
        template=st.sampled_from(N.TEMPLATES if HAVE_SCANNER else ("{e}",)))
    @example(seed=1214, shape="hyphen-low", context="{n}", template="{e}")
    @example(seed=7, shape="accent-given", context="({n})", template="{e}")
    def test_variant_of_a_caught_entry_is_caught(self, seed, shape, context, template):
        rng = random.Random(seed)
        base_sur = rng.choice(self.pool).upper()
        first = N.given(rng)
        plain = "%s, %s" % (base_sur, first)
        # The base form is caught: the precondition every variant is measured against.
        self.check(base_sur, plain, template)
        sur = base_sur
        if shape == "plain":
            name = plain
        elif shape == "hyphen-low":
            name = "%s, %s-%s" % (sur, first, rng.choice(N.SYLLABLES))
        elif shape == "hyphen-cap":
            name = "%s, %s-%s" % (sur, first, N.given(rng, 1))
        else:
            name = "%s, %s" % (sur, N.accent(first, rng))
        self.check(base_sur, context.format(n=name), template)

    @given(seed=st.integers(0, 2 ** 32 - 1))
    @example(seed=7)
    def test_diacritics_on_a_listed_surname_keep_it_caught(self, seed):
        # The denylist lists the surname as plain letters; the text spells it with an accent.
        rng = random.Random(seed)
        sur = rng.choice(self.pool).upper()
        first = N.given(rng)
        self.check(sur, "%s, %s" % (sur, first), "{e}")
        self.check(sur, "%s, %s" % (N.accent(sur, rng), first), "{e}")

    @given(seed=st.integers(0, 2 ** 32 - 1), upper=st.booleans())
    @example(seed=1214, upper=False)
    def test_recasing_the_hyphenated_part_keeps_it_caught(self, seed, upper):
        rng = random.Random(seed)
        sur = rng.choice(self.pool).upper()
        part = rng.choice(N.SYLLABLES)
        part = part.capitalize() if upper else part
        self.check(sur, "%s, %s-%s" % (sur, N.given(rng), part), "{e}")

    def test_scanning_twice_changes_nothing_more(self):
        sur = self.pool[0].upper()
        text = "Assigned to %s, Zorvel for the March release." % sur
        once = self.scan(sur, text)
        self.assertEqual(self.scan(sur, once), once)


if __name__ == "__main__":
    unittest.main()
