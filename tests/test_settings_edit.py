"""The Settings tab's settings.toml editor: one key changes, everything else in the file stays as it was,
and nothing is written unless the result parses and holds exactly the new value."""
import os
import stat
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from fleetwatch import send, settings_edit as se  # noqa: E402

OPT = se.option("jump", "review_message")

COMMENTED = """\
# fleetwatch settings for alex
timezone = "Europe/Lisbon"   # where alex works

[board]
name_suffixes = ["Team"]

# the review message
[jump]
other = 1                    # kept
# trailing comment in jump

[send]
helpers = [
  "docker",   # a comment inside an array
  "podman",
]
"""


class Workspace(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.join(tmp.name, "config", "fleetwatch")
        self.path = os.path.join(self.dir, "settings.toml")

    def put(self, text, mode=None):
        os.makedirs(self.dir, exist_ok=True)
        with open(self.path, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        if mode is not None:
            os.chmod(self.path, mode)

    def text(self):
        with open(self.path, encoding="utf-8", newline="") as fh:
            return fh.read()

    def parsed(self):
        return tomllib.loads(self.text())

    def save(self, value):
        return se.set_value(OPT, value, self.path)

    def leftovers(self):
        return [n for n in os.listdir(self.dir) if n != "settings.toml"]


class Writing(Workspace):
    def test_no_file_creates_the_folder_and_the_file(self):
        self.assertTrue(self.save("Review, please."))
        self.assertEqual(self.parsed(), {"jump": {"review_message": "Review, please."}})
        self.assertEqual(self.leftovers(), [])

    def test_a_new_file_gets_the_mode_the_umask_gives(self):
        old = os.umask(0o027)
        try:
            self.save("Review, please.")
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o640)

    def test_an_empty_file(self):
        self.put("")
        self.save("Review, please.")
        self.assertEqual(self.text(), '[jump]\nreview_message = "Review, please."\n')

    def test_comments_order_and_other_tables_are_kept(self):
        self.put(COMMENTED)
        self.save("Review, please.")
        expected = COMMENTED.replace("other = 1                    # kept\n",
                                     'other = 1                    # kept\nreview_message = "Review, please."\n')
        self.assertEqual(self.text(), expected)

    def test_a_comment_under_an_empty_table_header_stays_above_the_new_key(self):
        self.put("[jump]\n# the message\n\n# about board\n[board]\n")
        self.save("x")
        self.assertEqual(self.text(), '[jump]\n# the message\nreview_message = "x"\n\n# about board\n[board]\n')

    def test_an_existing_key_changes_in_place_and_keeps_its_comment(self):
        self.put('[jump]\nreview_message = "old"   # mine\nother = 2\n')
        self.save("new")
        self.assertEqual(self.text(), '[jump]\nreview_message = "new"   # mine\nother = 2\n')

    def test_a_multi_line_string_value_is_replaced_whole(self):
        self.put('[jump]\nreview_message = """first\nsecond "" \\""" still\nthird"""\nafter = "x"\n[board]\n')
        self.save("one line")
        self.assertEqual(self.text(), '[jump]\nreview_message = "one line"\nafter = "x"\n[board]\n')

    def test_a_multi_line_literal_value_is_replaced_whole(self):
        self.put("[jump]\nreview_message = '''a\n[board]\nb''''\nafter = 1\n")
        self.save("x")
        self.assertEqual(self.text(), '[jump]\nreview_message = "x"\nafter = 1\n')

    def test_quote_backslash_and_unicode_round_trip(self):
        value = 'Say "hi" to C:\\temp, café, 日本 and 🙂'
        self.put("[jump]\n")
        self.save(value)
        self.assertEqual(self.parsed()["jump"]["review_message"], value)
        self.assertIn('"Say \\"hi\\" to C:\\\\temp, café, 日本 and 🙂"', self.text())

    def test_a_missing_jump_table_is_appended(self):
        self.put('timezone = "UTC"\n\n[board]\nname_suffixes = []')
        self.save("hello")
        self.assertEqual(self.text(), 'timezone = "UTC"\n\n[board]\nname_suffixes = []\n\n'
                                      '[jump]\nreview_message = "hello"\n')

    def test_a_quoted_header_and_a_dotted_key_are_found(self):
        self.put('[ "jump" ]\nreview_message = "a"\n')
        self.save("b")
        self.assertEqual(self.text(), '[ "jump" ]\nreview_message = "b"\n')
        self.put('jump.review_message = "a"\n')
        self.save("b")
        self.assertEqual(self.text(), 'jump.review_message = "b"\n')

    def test_a_key_in_an_array_of_tables_is_not_the_target(self):
        self.put('[[jump]]\nreview_message = "a"\n')
        with self.assertRaises(se.SettingsError):
            self.save("b")
        self.assertEqual(self.text(), '[[jump]]\nreview_message = "a"\n')

    def test_crlf_line_endings_are_kept(self):
        self.put('timezone = "UTC"\r\n[jump]\r\nother = 1\r\n')
        self.save("x")
        self.assertEqual(self.text(), 'timezone = "UTC"\r\n[jump]\r\nother = 1\r\nreview_message = "x"\r\n')

    def test_the_file_mode_is_kept(self):
        self.put("[jump]\n", mode=0o600)
        self.save("x")
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_a_symlinked_file_is_written_through_the_link(self):
        real = os.path.join(os.path.dirname(self.dir), "dotfiles.toml")
        os.makedirs(self.dir)
        with open(real, "w", encoding="utf-8") as fh:
            fh.write("# shared\n")
        os.symlink(real, self.path)
        self.save("x")
        self.assertTrue(os.path.islink(self.path))
        with open(real, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), '# shared\n\n[jump]\nreview_message = "x"\n')


class Refusing(Workspace):
    def assert_untouched(self, original, call):
        with self.assertRaises(se.SettingsError) as caught:
            call()
        self.assertEqual(self.text(), original)
        self.assertEqual(self.leftovers(), [])
        return str(caught.exception)

    def test_an_unparsable_file_is_refused_and_untouched(self):
        broken = '[jump]\nreview_message = "unterminated\n# alex was here\n'
        self.put(broken)
        reason = self.assert_untouched(broken, lambda: self.save("x"))
        self.assertIn("does not parse", reason)
        self.assertIn("line 2", reason)
        self.assert_untouched(broken, lambda: se.reset(OPT, self.path))

    def test_an_invalid_value_is_never_written(self):
        self.put("[jump]\n")
        for bad in ("two\nlines", "tab\there", "esc\x1b[31m", "sep\u2028arator", "   ", "x" * (send.MAX_LEN + 1)):
            self.assert_untouched("[jump]\n", lambda: self.save(bad))

    def test_an_inline_table_is_refused(self):
        self.put('jump = { review_message = "a" }\n')
        reason = self.assert_untouched('jump = { review_message = "a" }\n', lambda: self.save("b"))
        self.assertIn("by hand", reason)

    def test_edit_reset_and_save_all_refuse_a_key_in_an_inline_table_with_the_reason(self):
        reason = "review_message is set inside an inline table; edit settings.toml by hand"
        for text in ('jump = { review_message = "a" }\n', 'timezone = "UTC"\njump = { review_message = "a", x = 1 }\n'):
            with self.subTest(text=text):
                self.put(text)
                for action in (lambda: self.save("b"), lambda: se.reset(OPT, self.path)):
                    self.assertEqual(self.assert_untouched(text, action), reason)
                self.assertEqual(se.inline_options(self.path), {("jump", "review_message")})

    def test_an_inline_table_without_the_key_is_named_as_the_inline_one(self):
        # The key is not set anywhere, so the refusal must not say it is "set inside" the table.
        reason = "the [jump] table is inline; edit settings.toml by hand"
        for text in ("jump = {}\n", "jump = { other = 1 }\n"):
            with self.subTest(text=text):
                self.put(text)
                for action in (lambda: self.save("b"), lambda: se.reset(OPT, self.path)):
                    self.assertEqual(self.assert_untouched(text, action), reason)
                self.assertEqual(se.inline_options(self.path), {("jump", "review_message")})

    def test_the_status_wording_fits_80_columns_for_every_option(self):
        for opt in se.OPTIONS:
            for table in (None, opt.section):
                text = se.inline_status(opt.key, table)
                self.assertTrue(text.endswith("Nothing changed."), text)
                self.assertLessEqual(len(text), 76, text)

    def test_a_key_on_its_own_line_is_not_held_inline(self):
        for text in ('[jump]\nreview_message = "a"\n', 'jump.review_message = "a"\n', "[jump]\n", ""):
            with self.subTest(text=text):
                self.put(text)
                self.assertEqual(se.inline_options(self.path), set())

    def test_an_edit_that_would_change_another_key_writes_nothing(self):
        self.put('timezone = "UTC"\n[jump]\n')
        broken = lambda text, *a: text.replace('"UTC"', '"Asia/Tokyo"') + 'review_message = "x"\n'  # noqa: E731
        with mock.patch.object(se, "_splice", broken):
            reason = self.assert_untouched('timezone = "UTC"\n[jump]\n', lambda: self.save("x"))
        self.assertIn("other settings", reason)

    def test_an_edit_that_misses_the_value_writes_nothing(self):
        self.put("[jump]\n")
        with mock.patch.object(se, "_splice", lambda text, *a: text + 'review_message = "y"\n'):
            self.assert_untouched("[jump]\n", lambda: self.save("x"))

    def test_a_file_changed_while_saving_is_not_overwritten(self):
        self.put("[jump]\n")
        real_splice = se._splice

        def meanwhile(text, *a):
            with open(self.path, "w", encoding="utf-8") as fh:
                fh.write("# saved by an editor\n")
            return real_splice(text, *a)
        with mock.patch.object(se, "_splice", meanwhile):
            reason = self.assert_untouched("# saved by an editor\n", lambda: self.save("x"))
        self.assertIn("changed", reason)


class Resetting(Workspace):
    def test_reset_removes_the_key_and_keeps_the_rest(self):
        self.put('[jump]\n# mine\nreview_message = """a\nb"""  # note\nother = 1\n')
        self.assertTrue(se.reset(OPT, self.path))
        self.assertEqual(self.text(), "[jump]\n# mine\nother = 1\n")
        self.assertEqual(se.current(OPT, self.parsed()), (None, None))

    def test_reset_of_an_unset_key_writes_nothing(self):
        self.assertFalse(se.reset(OPT, self.path))
        self.assertFalse(os.path.exists(self.path))
        self.put("# nothing\n", mode=0o600)
        before = os.stat(self.path).st_mtime_ns
        self.assertFalse(se.reset(OPT, self.path))
        self.assertEqual(os.stat(self.path).st_mtime_ns, before)


class Reading(Workspace):
    def test_read_reports_why_a_file_does_not_parse(self):
        self.assertEqual(se.read(self.path), ({}, None))
        self.put("[jump\n")
        raw, error = se.read(self.path)
        self.assertIsNone(raw)
        self.assertIn("does not parse", error)

    def test_current_value_and_problem(self):
        self.assertEqual(se.current(OPT, {}), (None, None))
        self.assertEqual(se.current(OPT, {"jump": {"review_message": "hi"}}), ("hi", None))
        self.assertEqual(se.current(OPT, {"jump": {"review_message": 5}})[1], "is not text")
        self.assertEqual(se.current(OPT, {"jump": {"review_message": "a\tb"}})[1], send.ONE_LINE)


class Serializing(unittest.TestCase):
    def test_basic_string_escapes(self):
        self.assertEqual(se.toml_string('a"b\\c'), '"a\\"b\\\\c"')
        self.assertEqual(se.toml_string("\b\t\n\f\r\x00\x7f\u2028é"), '"\\b\\t\\n\\f\\r\\u0000\\u007F\\u2028é"')
        for s in ('a"b\\c', "\b\t\n\f\r\x00\x1f\x7f\u2028\u2029", "日本🙂", ""):
            self.assertEqual(tomllib.loads("k = %s" % se.toml_string(s))["k"], s)


class Validator(unittest.TestCase):
    def test_the_review_message_option_uses_send_check_text(self):
        self.assertIs(OPT.validator, send.check_text)
        self.assertEqual(OPT.default, send.DEFAULT_REVIEW_MESSAGE)

    def test_control_characters_and_newlines_are_refused(self):
        for bad in ("a\nb", "a\rb", "a\tb", "a\x1bb", "a\x7fb", "a\x00b", "a\u2028b", "a\u2029b"):
            self.assertEqual(OPT.check(bad), send.ONE_LINE, repr(bad))
        self.assertEqual(OPT.check(7), "is not text")
        self.assertIsNone(OPT.check("Please review, café 🙂"))

    def test_no_file_only_section_is_editable(self):
        for opt in se.OPTIONS:
            self.assertNotIn(opt.section, se.FILE_ONLY, opt)


if __name__ == "__main__":
    unittest.main()
