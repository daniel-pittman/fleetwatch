"""Generated tests for the date a person types into the snooze and due-date pickers.

`holds.parse_date(text, now)` also serves `status todo edit --snooze`. Properties: it raises only
its own ValueError; a compact YYYYMMDD reads as YYYY-MM-DD; case and surrounding space do not
change the answer; `today` and `tomorrow` follow the injected "now". Plan row L2-16.
"""
import atexit
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta

_CONFIG = tempfile.TemporaryDirectory()
atexit.register(_CONFIG.cleanup)
os.environ["FLEETWATCH_CONFIG_DIR"] = _CONFIG.name
os.environ["FLEETWATCH_NO_MIGRATE"] = "1"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from tests.fixtures.messy import hypo  # noqa: E402
from tests.fixtures.messy.hypo import example, given, st  # noqa: E402

from fleetwatch import holds  # noqa: E402


class ModuleIsolation(unittest.TestCase):
    def test_uses_private_config_without_migration(self):
        self.assertTrue(os.environ.get("FLEETWATCH_CONFIG_DIR"))
        self.assertEqual(os.environ.get("FLEETWATCH_NO_MIGRATE"), "1")
        self.assertNotEqual(os.path.realpath(os.environ["FLEETWATCH_CONFIG_DIR"]),
                            os.path.realpath(os.path.join(os.path.expanduser("~"), ".config", "fleetwatch")))

# 2026-01-01 to 2035-12-31, as epoch seconds.
NOWS = st.integers(min_value=1767225600, max_value=2082758399)
MIDNIGHT_EDGE = 1798761599       # 2026-12-31 23:59:59 UTC: a year boundary close to midnight
FORMS = ("3d", "2w", "fri", "Friday", "dec 15", "15 dec", "12/15", "15", "2031-07-04", "tomorrow")


def local_day(now):
    return datetime.fromtimestamp(now, holds.LOCAL_TZ).date()


def answer(text, now):
    try:
        return holds.parse_date(text, now)
    except ValueError:
        return ValueError


@unittest.skipUnless(hypo.HAVE, hypo.SKIP_REASON)
class ParseDateProperties(unittest.TestCase):
    @given(st.text(max_size=40), NOWS)
    @example("2026-02-30", MIDNIGHT_EDGE)
    @example("99999999", MIDNIGHT_EDGE)
    @example("0/0", MIDNIGHT_EDGE)
    @example("\x00", MIDNIGHT_EDGE)
    def test_only_its_own_error(self, text, now):
        try:
            day = holds.parse_date(text, now)
        except ValueError:
            return
        self.assertIsInstance(day, date)

    @given(st.dates(min_value=date(2026, 1, 1), max_value=date(2040, 12, 31)), NOWS)
    @example(date(2027, 1, 1), MIDNIGHT_EDGE)
    def test_compact_reads_as_iso(self, day, now):
        iso = answer(day.isoformat(), now)
        compact = answer(day.strftime("%Y%m%d"), now)
        self.assertEqual(compact, iso, "%s and %s read differently" % (day.strftime("%Y%m%d"), day))

    @given(st.sampled_from(FORMS), NOWS, st.text(alphabet=" \t", max_size=3),
           st.text(alphabet=" \t", max_size=3), st.integers(min_value=0, max_value=2 ** 16))
    def test_case_and_space_do_not_matter(self, form, now, before, after, mask):
        recased = "".join(c.upper() if mask >> (i % 16) & 1 else c.lower() for i, c in enumerate(form))
        self.assertEqual(answer(before + recased + after, now), answer(form, now))

    @given(NOWS)
    @example(MIDNIGHT_EDGE)
    def test_today_and_tomorrow_follow_now(self, now):
        today = local_day(now)
        self.assertEqual(answer("tomorrow", now), today + timedelta(days=1))
        with self.assertRaises(ValueError):
            holds.parse_date("today", now)
        self.assertEqual(holds.parse_picker_date("today", now, allow_today=True), today)


if __name__ == "__main__":
    unittest.main()
