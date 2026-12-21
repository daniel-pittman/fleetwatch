"""Generated tests for `data.clean()`, the board's guard on text another session wrote.

Properties: cleaning twice changes nothing; no line separator, paragraph separator or format
character (a bidirectional override, for example) survives, except a zero-width joiner inside an
emoji ZWJ sequence, which stays whole. Plan row L2-10.
"""
import os
import sys
import unicodedata
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from tests.fixtures.messy import hypo  # noqa: E402
from tests.fixtures.messy import status_corpus as C  # noqa: E402
from tests.fixtures.messy.hypo import example, given, st  # noqa: E402

from fleetwatch import data  # noqa: E402

ZWJ = "‍"
BANNED = ("Zl", "Zp", "Cf")
# Characters a hostile status file might carry, mixed into ordinary text.
NASTY = (" ", " ", "‮", "‭", "⁦", "⁩", "​", "‎", "﻿",
         "­", "\x1b", "\x9b", "\t", "\n", "\r", ZWJ, "️", "\U0001F469", "\U0001F467",
         "\U0001F3FD", "\U000E0067")
TEXT = st.text(alphabet=st.one_of(st.sampled_from(NASTY), st.characters()), max_size=60)


def is_emoji(char):
    return unicodedata.category(char) == "So" or 0x1F000 <= ord(char) <= 0x1FAFF


def offenders(text):
    """Banned characters in `text` that are not a ZWJ between two emoji (an emoji modifier or a
    variation selector may sit next to the emoji)."""
    bad = []
    for i, char in enumerate(text):
        if unicodedata.category(char) not in BANNED:
            continue
        if char == ZWJ:
            left = text[:i].rstrip("️\U0001F3FB\U0001F3FC\U0001F3FD\U0001F3FE\U0001F3FF")
            right = text[i + 1:]
            if left and right and is_emoji(left[-1]) and is_emoji(right[0]):
                continue
        bad.append("U+%04X" % ord(char))
    return bad


@unittest.skipUnless(hypo.HAVE, hypo.SKIP_REASON)
class CleanProperties(unittest.TestCase):
    @given(TEXT)
    @example("Review the release notes")
    @example("Invoice ‮fdp.exe")
    def test_idempotent(self, text):
        once = data.clean(text)
        self.assertEqual(data.clean(once), once)

    @given(TEXT)
    @example("Review the release notes")
    @example("Ship it then rest")
    @example("Invoice ‮fdp.exe")
    @example("a‍b")
    def test_no_separator_or_format_character_survives(self, text):
        self.assertEqual(offenders(data.clean(text)), [])

    @given(st.text(max_size=10), st.text(max_size=10))
    def test_emoji_zwj_sequence_stays_whole(self, before, after):
        cleaned = data.clean(before + C.ZWJ_FAMILY + after)
        self.assertIn(C.ZWJ_FAMILY, cleaned)


class CorpusTexts(unittest.TestCase):
    def test_hostile_corpus_texts(self):
        for text in C.HOSTILE_TEXTS:
            with self.subTest(text=text[:30]):
                self.assertEqual(offenders(data.clean(text)), [])


if __name__ == "__main__":
    unittest.main()
