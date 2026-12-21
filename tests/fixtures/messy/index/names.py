"""Roster-style names for the scrubber tests: "SURNAME, Given-name" in messy shapes.

Surnames come from the package's own surname data (fleetwatch/memory/data), which the scanner
needs to tell an all-capital surname from an acronym. Given names are built from an invented
syllable pool, so no name here is a list of real people. Nothing is stored: every name is made
at test time from a seed.
"""
import gzip
import hashlib
from importlib import resources
import random
import re

# Invented syllables; none is an English word on its own.
SYLLABLES = ("zor", "vel", "tav", "quin", "mir", "osh", "dra", "nix", "pel", "ruv", "sav", "kel",
             "fen", "jal", "wim", "yor", "brix", "lune", "thar", "vosk")
ACCENTS = {"a": "á", "e": "é", "i": "ï", "o": "ö", "u": "ü"}
UPPER_ACCENTS = {k.upper(): v.upper() for k, v in ACCENTS.items()}
# Where a roster entry may sit: alone, in brackets or quotes, before a stop, a colon, a semicolon.
CONTEXTS = ("{n}", "({n})", "[{n}]", "\"{n}\"", "{n}.", "{n};", "{n}:", "{n},", "- {n}")
# Sentences the entries sit in; their words never collide with a name fragment (checked).
TEMPLATES = ("Staffing check: {e} leads the gearbox review this week.",
             "Assigned to {e} for the March release.",
             "{e}",
             "Notes from the call with {e} about the axle drawings.")


def census_surnames():
    raw = resources.files("fleetwatch.memory").joinpath(
        "data/census_surnames_2010.txt.gz").read_bytes()
    return gzip.decompress(raw).decode("ascii").split()


_POOL = None


def surname_pool():
    """Census surnames the scanner treats as surnames, four to nine plain letters long."""
    global _POOL
    if _POOL is None:
        from fleetwatch.memory import privacy_scan
        rng = random.Random(1214)
        names = [s for s in census_surnames() if s.isalpha() and 4 <= len(s) <= 9]
        picked = sorted(rng.sample(names, 600))
        words = template_words() | set(SYLLABLES)
        _POOL = [s for s in picked if privacy_scan.surname_ok(s.upper()) and s not in words]
    return _POOL


def given(rng, parts=2):
    return "".join(rng.choice(SYLLABLES) for _ in range(parts)).capitalize()


def accent(word, rng):
    """`word` with one vowel given a diacritic (the first one when none is picked at random)."""
    spots = [i for i, c in enumerate(word) if c in ACCENTS or c in UPPER_ACCENTS]
    if not spots:
        return word
    i = rng.choice(spots)
    table = ACCENTS if word[i] in ACCENTS else UPPER_ACCENTS
    return word[:i] + table[word[i]] + word[i + 1:]


def fragments(text):
    """Every run of two or more letters in a name as written: what must not survive."""
    return [f for f in re.findall(r"[^\W\d_]{2,}", text)]


def token_hash(tok):
    return hashlib.sha256(tok.lower().encode("utf-8")).hexdigest()


def denylist(names):
    """Denylist lines (sha256 of each lowercased surname) that make the scanner treat each
    roster entry as a known person, so the test does not depend on spaCy's tagging. Only the
    surnames are listed: a listed given-name piece would be redacted on its own wherever it
    appears, which would hide a given name the roster rule leaves half caught."""
    out = set()
    for n in names:
        for f in fragments(n.split(",")[0]):
            out.add(token_hash(f))
    return "".join(h + "\n" for h in sorted(out))


def template_words():
    return {w.lower() for t in TEMPLATES for w in re.findall(r"[^\W\d_]{2,}", t)}


def journey_names(seed=1214):
    """A fixed set of roster entries for the journey, one per messy shape."""
    rng = random.Random(seed)
    pool = surname_pool()
    sur = lambda: rng.choice(pool).upper()
    hyphen_low = "%s-%s" % (given(rng), rng.choice(SYLLABLES))
    shapes = [
        ("plain", "%s, %s" % (sur(), given(rng))),
        ("hyphen, lowercase part", "%s, %s" % (sur(), hyphen_low)),
        ("hyphen, capital part", "%s, %s-%s" % (sur(), given(rng), given(rng, 1))),
        ("diacritic in the given name", "%s, %s" % (sur(), accent(given(rng), rng))),
        ("diacritic in the surname", "%s, %s" % (accent(sur(), rng), given(rng))),
        ("in brackets", "(%s, %s)" % (sur(), given(rng))),
        ("before a stop", "%s, %s-%s." % (sur(), given(rng), rng.choice(SYLLABLES))),
    ]
    words = template_words()
    for _, n in shapes:
        assert not any(f.lower() in words for f in fragments(n)), n
    return shapes
