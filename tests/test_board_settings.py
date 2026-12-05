"""settings.toml [board]: the options the Settings tab edits and the board reads on every refresh. Each has a
type, a default equal to the board's behavior with no setting, a validator, and a reader that ignores an
invalid value because the board must still draw."""
import os
import sys
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")
sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import test_app  # noqa: E402,F401  (sets FLEETWATCH_CONFIG_DIR before fleetwatch reads it)
from test_app import World  # noqa: E402
from fleetwatch import __main__ as cli, app as fapp, data, settings, settings_edit as se, views  # noqa: E402


def board(text):
    import tomllib
    return tomllib.loads("[board]\n" + text)


class Defaults(unittest.TestCase):
    def test_each_default_is_what_the_board_does_with_no_setting(self):
        self.assertEqual(settings.start_tab({}), 0)
        self.assertEqual(settings.board_interval({}), 5.0)
        self.assertEqual(settings.horizon_days({}), 21)
        self.assertEqual(settings.name_suffixes({}), [])
        self.assertEqual(data.DEFAULT_INTERVAL_S, 5.0)
        self.assertEqual(data.DEFAULT_HORIZON_DAYS, 21)
        self.assertEqual(settings.DEFAULT_START_TAB, settings.BOARD_TABS[0])

    def test_each_option_lists_its_default_and_the_default_passes_its_own_validator(self):
        wanted = {"start_tab": "needs", "interval": 5, "horizon_days": 21, "name_suffixes": []}
        for key, default in wanted.items():
            opt = se.option("board", key)
            self.assertEqual(opt.default, default)
            self.assertIsNone(opt.check(opt.default), key)
            self.assertFalse(opt.differs(opt.default))

    def test_the_tab_names_follow_the_tab_titles(self):
        names = dict(zip(views.TAB_TITLES, settings.BOARD_TABS))
        self.assertEqual(names, {"Needs you": "needs", "Your to-dos": "todos", "Sessions": "sessions",
                                 "Resume": "resume", "Indexes": "indexes", "Settings": "settings"})
        self.assertEqual(views.SETTINGS_TAB, settings.BOARD_TABS.index("settings"))


class Validators(unittest.TestCase):
    def test_start_tab(self):
        for ok in ("needs", " Sessions ", "SETTINGS", "todos"):
            self.assertIsNone(settings.check_start_tab(ok), ok)
        for bad in ("", "tab", "7", 3, None, ["needs"]):
            self.assertIn("must be one of needs, todos", settings.check_start_tab(bad), bad)

    def test_interval_and_look_ahead_are_whole_numbers_in_a_range(self):
        for check, ok, bad in ((settings.check_interval, (1, 5, 3600), (0, -1, 3601, 2.5, "5", True)),
                               (settings.check_horizon_days, (21, 90, 3650), (20, 0, 3651, 30.0, "30", False))):
            for v in ok:
                self.assertIsNone(check(v), v)
            for v in bad:
                self.assertIsNotNone(check(v), v)

    def test_a_suffix_word_is_one_nonempty_word(self):
        self.assertIsNone(settings.check_suffix_word("Team"))
        self.assertIsNone(settings.check_suffix_word(" (wip) "))
        for bad in ("", "   ", "Two Words", "tab\there", "esc\x1b", "sep x", "nb sp", 3, None):
            self.assertIsNotNone(settings.check_suffix_word(bad), repr(bad))
        self.assertIsNone(settings.check_name_suffixes(["Team", "Lane"]))
        self.assertIn("Two Words", settings.check_name_suffixes(["Team", "Two Words"]))
        self.assertEqual(settings.check_name_suffixes("Team"), "is not a list")

    def test_the_editor_options_refuse_what_the_validators_refuse(self):
        self.assertIn("whole number", se.option("board", "interval").check(True))
        self.assertIn("whole number", se.option("board", "interval").check("5"))
        self.assertIn("list", se.option("board", "name_suffixes").check("Team"))
        self.assertIsNotNone(se.option("board", "horizon_days").check(20))


class Readers(unittest.TestCase):
    def test_a_valid_value_is_used(self):
        raw = board('start_tab = "Sessions"\ninterval = 9\nhorizon_days = 45\nname_suffixes = [" Team ", "Lane"]\n')
        self.assertEqual(settings.start_tab(raw), 2)
        self.assertEqual(settings.board_interval(raw), 9.0)
        self.assertEqual(settings.horizon_days(raw), 45)
        self.assertEqual(settings.name_suffixes(raw), ["Team", "Lane"])

    def test_an_invalid_value_gives_the_default(self):
        for text in ('start_tab = "nowhere"\ninterval = 0\nhorizon_days = 7\n', 'start_tab = 2\ninterval = "9"\nhorizon_days = 30.5\n',
                     "interval = true\nhorizon_days = true\n"):
            raw = board(text)
            self.assertEqual((settings.start_tab(raw), settings.board_interval(raw), settings.horizon_days(raw)),
                             (0, 5.0, 21), text)
        for raw in ({"board": "x"}, {"board": 3}, {}):
            self.assertEqual((settings.start_tab(raw), settings.board_interval(raw), settings.horizon_days(raw)),
                             (0, 5.0, 21))

    def test_the_name_suffix_reader_drops_entries_the_tab_would_refuse(self):
        raw = board('name_suffixes = ["Team", "Two Words", "x\\ty", 3, "", "Lane"]\n')
        self.assertEqual(settings.name_suffixes(raw), ["Team", "Lane"])

    def test_the_readers_read_the_file_each_time(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"FLEETWATCH_CONFIG_DIR": tmp}):
            path = os.path.join(tmp, "settings.toml")
            self.assertEqual(settings.board_interval(), 5.0)
            for text, want in (("[board]\ninterval = 7\n", 7.0), ("[board]\ninterval = 12\n", 12.0)):
                with open(path, "w") as fh:
                    fh.write(text)
                self.assertEqual(settings.board_interval(), want)


class Writing(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "settings.toml")

    def put(self, text):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def text(self):
        with open(self.path, encoding="utf-8") as fh:
            return fh.read()

    def test_a_whole_number_and_a_list_are_written_as_toml_and_read_back(self):
        self.put("# mine\n[board]\nname_suffixes = []   # none yet\n")
        se.set_value(se.option("board", "interval"), 12, self.path)
        se.set_value(se.option("board", "name_suffixes"), ["Team", "Lane"], self.path)
        self.assertEqual(self.text(), '# mine\n[board]\nname_suffixes = ["Team", "Lane"]   # none yet\ninterval = 12\n')
        raw, _ = se.read(self.path)
        self.assertEqual(raw["board"], {"name_suffixes": ["Team", "Lane"], "interval": 12})

    def test_start_tab_is_saved_in_lower_case(self):
        se.set_value(se.option("board", "start_tab"), " Resume ", self.path)
        self.assertEqual(self.text(), '[board]\nstart_tab = "resume"\n')

    def test_a_value_the_validator_refuses_is_never_written(self):
        self.put("[board]\n")
        for key, bad in (("interval", 0), ("interval", True), ("horizon_days", 20), ("start_tab", "x"),
                         ("name_suffixes", ["Two Words"]), ("name_suffixes", [""]), ("name_suffixes", "Team")):
            with self.subTest(key=key, bad=bad):
                with self.assertRaises(se.SettingsError):
                    se.set_value(se.option("board", key), bad, self.path)
                self.assertEqual(self.text(), "[board]\n")

    def test_a_list_with_comments_inside_it_is_not_rewritten(self):
        text = '[board]\nname_suffixes = [\n  "Team",   # the usual one\n  "Lane",\n]\n'
        self.put(text)
        with self.assertRaises(se.SettingsError) as raised:
            se.set_value(se.option("board", "name_suffixes"), ["Team"], self.path)
        self.assertIn("comments inside", str(raised.exception))
        self.assertEqual(self.text(), text)
        se.reset(se.option("board", "name_suffixes"), self.path)       # removing the key is still allowed
        self.assertEqual(self.text(), "[board]\n")

    def test_a_multi_line_list_without_comments_is_replaced_whole(self):
        self.put('[board]\nname_suffixes = [\n  "Team",\n  "Lane",\n]\ninterval = 3\n')
        se.set_value(se.option("board", "name_suffixes"), ["Crew"], self.path)
        self.assertEqual(self.text(), '[board]\nname_suffixes = ["Crew"]\ninterval = 3\n')

    def test_changed_means_a_usable_value_other_than_the_default(self):
        opt = se.option("board", "interval")
        for text, want in (("", False), ("[board]\ninterval = 5\n", False), ("[board]\ninterval = 6\n", True),
                           ("[board]\ninterval = 0\n", False), ('[board]\ninterval = "9"\n', False)):
            self.put(text)
            self.assertEqual(se.changed(opt, se.read(self.path)[0]), want, text)
        tab = se.option("board", "start_tab")
        for text, want in (('[board]\nstart_tab = "Needs"\n', False), ('[board]\nstart_tab = "todos"\n', True)):
            self.put(text)
            self.assertEqual(se.changed(tab, se.read(self.path)[0]), want, text)
        names = se.option("board", "name_suffixes")
        for text, want in (("[board]\nname_suffixes = []\n", False), ('[board]\nname_suffixes = ["Team"]\n', True),
                           ('[board]\nname_suffixes = ["Two Words"]\n', False)):
            self.put(text)
            self.assertEqual(se.changed(names, se.read(self.path)[0]), want, text)


class ResetAll(unittest.TestCase):
    FILE = """\
# alex's settings
timezone = "UTC"   # keep me

[board]
# how long to wait
interval = 9
start_tab = "todos"      # opens on to-dos
unrelated = 1
name_suffixes = ["Team"]

[jump]
review_message = "hello"
other = 2

[send]
helpers = ["docker"]
"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "settings.toml")
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(self.FILE)

    def text(self):
        with open(self.path, encoding="utf-8") as fh:
            return fh.read()

    def test_it_removes_only_the_keys_the_tab_manages_and_keeps_the_rest(self):
        removed, left = se.reset_all(self.path)
        self.assertEqual([o.key for o in removed], ["review_message", "start_tab", "interval", "name_suffixes"])
        self.assertEqual(left, [])
        self.assertEqual(self.text(), """\
# alex's settings
timezone = "UTC"   # keep me

[board]
# how long to wait
unrelated = 1

[jump]
other = 2

[send]
helpers = ["docker"]
""")

    def test_it_leaves_a_key_held_in_an_inline_table_and_reports_it(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write('board = { interval = 9 }\n[jump]\nreview_message = "x"\n')
        removed, left = se.reset_all(self.path)
        self.assertEqual([o.key for o in removed], ["review_message"])
        self.assertEqual([o.key for o in left], ["interval"])
        self.assertEqual(self.text(), 'board = { interval = 9 }\n[jump]\n')

    def test_it_changes_nothing_for_a_file_that_does_not_parse_or_that_holds_no_managed_key(self):
        for text in ("[board\ninterval = 9\n", '# nothing set\ntimezone = "UTC"\n'):
            with open(self.path, "w", encoding="utf-8") as fh:
                fh.write(text)
            try:
                self.assertEqual(se.reset_all(self.path), ([], []))
            except se.SettingsError:
                pass
            self.assertEqual(self.text(), text)

    def test_set_options_names_every_managed_key_the_file_holds(self):
        raw, _ = se.read(self.path)
        self.assertEqual([o.key for o in se.set_options(raw)],
                         ["review_message", "start_tab", "interval", "name_suffixes"])


class Wiring(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.config = t.name
        env = mock.patch.dict(os.environ, {"FLEETWATCH_CONFIG_DIR": t.name, "FLEETWATCH_PS_CMD": "true",
                                           "FLEETWATCH_OSASCRIPT": "false", "FLEETWATCH_TTY_CMD": "true"})
        env.start()
        self.addCleanup(env.stop)

    def put(self, text):
        with open(os.path.join(self.config, "settings.toml"), "w", encoding="utf-8") as fh:
            fh.write(text)

    def test_the_flags_default_to_none_so_the_settings_can_apply(self):
        args = cli.build_parser().parse_args([])
        self.assertIsNone(args.interval)
        self.assertIsNone(args.horizon)
        args = cli.build_parser().parse_args(["--interval", "2", "--horizon", "90d"])
        self.assertEqual((args.interval, args.horizon), (2.0, 90))

    def test_gather_reads_the_look_ahead_each_poll_and_a_flag_wins(self):
        w = World()
        self.addCleanup(w.close)
        with mock.patch.object(fapp.iterm, "jump_context", lambda: {"ttys": {}, "iterm": None, "err": None}):
            self.assertEqual(fapp.gather(w.paths, 86400, None).horizon, 21)
            self.put("[board]\nhorizon_days = 60\n")
            self.assertEqual(fapp.gather(w.paths, 86400, None).horizon, 60)
            self.assertEqual(fapp.gather(w.paths, 86400, 90).horizon, 90)
            self.put("[board]\nhorizon_days = 5\n")
            self.assertEqual(fapp.gather(w.paths, 86400, None).horizon, 21)


if __name__ == "__main__":
    unittest.main()
