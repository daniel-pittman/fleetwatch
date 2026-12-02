"""settings.toml [board] name_suffixes: the words the timeline cuts from the end of a session name.
The default cuts nothing, and an invalid value is ignored, because the board must still draw."""
import os
import tempfile
import unittest
from unittest import mock

from fleetwatch import data


class NameSuffixes(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.config = t.name
        patch = mock.patch.dict(os.environ, {"FLEETWATCH_CONFIG_DIR": self.config})
        patch.start()
        self.addCleanup(patch.stop)

    def settings(self, text):
        path = os.path.join(self.config, "settings.toml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        # A new modification time, so a rewrite within the same clock tick is still read.
        st = os.stat(path)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

    def test_the_default_leaves_names_whole(self):
        self.assertEqual(data.short_name("Billing API Development"), "Billing API Developme…")
        self.assertEqual(data.short_name("Docs Assistant"), "Docs Assistant")
        self.settings('timezone = "UTC"\n')
        self.assertEqual(data.short_name("Docs Assistant"), "Docs Assistant")

    def test_a_configured_list_strips_one_trailing_word(self):
        self.settings('[board]\nname_suffixes = ["Team", "Lane"]\n')
        self.assertEqual(data.short_name("Billing Team"), "Billing")
        self.assertEqual(data.short_name("Docs Lane"), "Docs")
        self.assertEqual(data.short_name("Team Building"), "Team Building")   # only at the end
        self.assertEqual(data.short_name("Teamwork"), "Teamwork")             # a whole word only
        self.assertEqual(data.short_name("Docs  Lane  "), "Docs")

    def test_a_word_with_regex_characters_is_matched_literally(self):
        self.settings('[board]\nname_suffixes = ["(wip)", "v2.0"]\n')
        self.assertEqual(data.short_name("Billing (wip)"), "Billing")
        self.assertEqual(data.short_name("Docs v2x0"), "Docs v2x0")

    def test_an_edit_applies_without_a_restart(self):
        self.settings('[board]\nname_suffixes = ["Team"]\n')
        self.assertEqual(data.short_name("Billing Team"), "Billing")
        self.settings('[board]\nname_suffixes = []\n')
        self.assertEqual(data.short_name("Billing Team"), "Billing Team")

    def test_an_invalid_value_is_ignored(self):
        for text in ('[board]\nname_suffixes = "Team"\n', '[board]\nname_suffixes = 3\n',
                     'board = "x"\n', '[board\nname_suffixes = ["Team"]\n'):
            with self.subTest(text=text):
                self.settings(text)
                self.assertEqual(data.short_name("Billing Team"), "Billing Team")

    def test_entries_that_are_not_words_are_dropped(self):
        self.settings('[board]\nname_suffixes = ["Team", 3, "", "  "]\n')
        self.assertEqual(data.short_name("Billing Team"), "Billing")
        self.assertEqual(data.short_name("Billing 3"), "Billing 3")


if __name__ == "__main__":
    unittest.main()
