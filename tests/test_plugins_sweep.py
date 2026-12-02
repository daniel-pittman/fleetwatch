"""`fleetwatch plugins sweep`: removes the plugin updater's leftover temp clones from the plugin cache and
nothing else. Every test runs against a throwaway HOME, and every path a test hands the sweep is asserted
to be under it first; the real ~/.claude/plugins/cache is never named."""
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from fleetwatch import plugins, schedule  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
HOUR = 3600
STAMP = "1767225600123"
GOOD = ("temp_git_%s_a1b2c3" % STAMP, "temp_subdir_%s_zz9y8x" % STAMP, "temp_git_%s_a1b2c3.clone" % STAMP,
        "temp_subdir_%s_000000.clone" % STAMP)


class Sandbox:
    """A throwaway HOME holding ~/.claude/plugins/cache, plus a folder beside HOME that nothing may touch."""

    def __init__(self, test):
        d = tempfile.TemporaryDirectory()
        test.addCleanup(d.cleanup)
        self.test = test
        self.base = Path(d.name).resolve()
        self.home = self.base / "home"
        self.cache = self.home / ".claude" / "plugins" / "cache"
        self.cache.mkdir(parents=True)
        self.outside = self.base / "outside"
        self.outside.mkdir()
        (self.outside / "precious.txt").write_text("keep me\n")
        patch = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patch.start()
        test.addCleanup(patch.stop)

    def under(self, path):
        p = Path(os.path.abspath(path))
        self.test.assertTrue(p == self.base or self.base in p.parents, "outside the temp tree: %s" % p)
        return p

    def folder(self, name, age_h=30, files=3, parent=None):
        """A real directory `age_h` hours old holding `files` files of 100 bytes each."""
        path = self.under((parent or self.cache) / name)
        path.mkdir(parents=True)
        for i in range(files):
            (path / ("f%d" % i)).write_bytes(b"x" * 100)
        t = time.time() - age_h * HOUR
        os.utime(path, (t, t))
        return path

    def link(self, name, target, age_h=30):
        path = self.under(self.cache / name)
        path.symlink_to(target)
        t = time.time() - age_h * HOUR
        os.utime(path, (t, t), follow_symlinks=False)
        return path

    def names(self):
        return sorted(os.listdir(self.cache))


def sweep(box, *argv, **kw):
    out = io.StringIO()
    code = plugins.main(["sweep", *argv], out, **kw)
    return code, out.getvalue()


class Sweep(unittest.TestCase):
    def setUp(self):
        self.box = Sandbox(self)

    def test_only_exact_pattern_names_older_than_a_day_are_removed(self):
        for name in GOOD:
            self.box.folder(name)
        keep = self.box.folder("claude-plugins-official")
        code, out = sweep(self.box)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.box.names(), ["claude-plugins-official"])
        self.assertTrue((keep / "f0").exists())

    def test_near_misses_are_kept(self):
        near = (
            "temp_git_%s_a1b2c3" % STAMP[:12],          # a 12-digit stamp
            "temp_git_%s_a1b2c3" % (STAMP + "4"),       # a 14-digit stamp
            "temp_git_%s_A1B2C3" % STAMP,               # an uppercase suffix
            "temp_git_%s_a1b2c" % STAMP,                # a 5-character suffix
            "temp_git_%s_a1b2c3d" % STAMP,              # a 7-character suffix
            "temp_git_%s_a1b2c3.clone.bak" % STAMP,     # a suffix after .clone
            "temp_git_%s_a1b2c3.clone.clone" % STAMP,
            "temp_git_%s_a1b2c3.CLONE" % STAMP,
            "temp_other_%s_a1b2c3" % STAMP,             # another kind
            "xtemp_git_%s_a1b2c3" % STAMP,              # a prefix before temp_
            "temp_git_%s_a1b2c3\n" % STAMP,             # a trailing newline ($ would accept it)
            "temp_git_%s_a1b2c3 " % STAMP,
            "temp_git_%s_a1b2c-" % STAMP,
            "temp_git_١٢٣٤٥٦٧٨٩١٢٣٤_a1b2c3",
            "temp_git_%s_a1b2c3_extra" % STAMP,
        )
        for name in near:
            self.box.folder(name)
        code, out = sweep(self.box)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.box.names(), sorted(near))

    def test_a_match_nested_below_the_cache_is_never_chosen(self):
        market = self.box.folder("some-marketplace")
        nested = self.box.folder(GOOD[0], parent=market)
        code, out = sweep(self.box)
        self.assertEqual(code, 0, out)
        self.assertTrue(nested.is_dir())
        self.assertTrue((nested / "f0").exists())

    def test_a_regular_file_with_a_matching_name_is_kept(self):
        path = self.box.under(self.box.cache / GOOD[0])
        path.write_text("not a folder\n")
        t = time.time() - 30 * HOUR
        os.utime(path, (t, t))
        code, out = sweep(self.box)
        self.assertEqual(code, 0, out)
        self.assertTrue(path.is_file())

    def test_a_symbolic_link_is_skipped_and_its_target_untouched(self):
        target = self.box.outside / "target"
        target.mkdir()
        (target / "data").write_text("keep\n")
        old = time.time() - 30 * HOUR      # old enough that only the link guard protects it
        os.utime(target, (old, old))
        link = self.box.link(GOOD[0], target)
        dangling = self.box.link(GOOD[1], self.box.outside / "gone")
        code, out = sweep(self.box)
        self.assertEqual(code, 0, out)
        self.assertTrue(link.is_symlink())
        self.assertTrue(dangling.is_symlink())
        self.assertEqual((target / "data").read_text(), "keep\n")
        self.assertEqual((self.box.outside / "precious.txt").read_text(), "keep me\n")

    def test_a_link_to_a_file_is_skipped(self):
        old = time.time() - 30 * HOUR
        os.utime(self.box.outside / "precious.txt", (old, old))
        link = self.box.link(GOOD[0], self.box.outside / "precious.txt")
        code, out = sweep(self.box)
        self.assertEqual(code, 0, out)
        self.assertTrue(link.is_symlink())
        self.assertEqual((self.box.outside / "precious.txt").read_text(), "keep me\n")

    def test_a_link_inside_a_removed_folder_is_removed_without_touching_its_target(self):
        victim = self.box.folder(GOOD[0])
        (victim / "escape").symlink_to(self.box.outside)
        old = time.time() - 30 * HOUR
        os.utime(victim, (old, old))     # adding the link just touched the folder
        code, out = sweep(self.box)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.box.names(), [])
        self.assertEqual((self.box.outside / "precious.txt").read_text(), "keep me\n")

    def test_a_folder_swapped_for_a_link_after_the_listing_is_not_removed(self):
        victim = self.box.folder(GOOD[0])
        real_dir = plugins._real_dir
        swapped = []

        def check_dir(path, *a, **kw):
            result = real_dir(path, *a, **kw)
            if not swapped and os.fspath(path).endswith(GOOD[0]):
                swapped.append(path)
                import shutil
                shutil.rmtree(victim)
                os.symlink(self.box.outside, victim)
            return result
        with mock.patch.object(plugins, "_real_dir", check_dir):
            code, out = sweep(self.box)
        self.assertTrue(swapped)
        self.assertEqual(code, 0, out)
        self.assertIn("skipped %s" % GOOD[0], out)
        self.assertEqual((self.box.outside / "precious.txt").read_text(), "keep me\n")
        self.assertTrue(os.path.islink(self.box.cache / GOOD[0]))

    def test_a_swapped_cache_parent_cannot_redirect_the_delete(self):
        self.box.folder(GOOD[0])
        decoy = self.box.under(self.box.home / "precious_docs")
        decoy_victim = self.box.folder(GOOD[0], parent=decoy)
        (decoy_victim / "keep.txt").write_text("must survive\n")
        moved = self.box.under(self.box.cache.with_name("cache_moved"))
        real_targets = plugins.targets
        swapped = []

        def swap_after_list(*a, **kw):
            found = real_targets(*a, **kw)
            if not swapped:
                swapped.append(True)
                os.rename(self.box.cache, moved)
                os.symlink(decoy, self.box.cache)
            return found

        with mock.patch.object(plugins, "targets", swap_after_list):
            code, out = sweep(self.box)
        self.assertTrue(swapped)
        self.assertEqual(code, 0, out)
        self.assertEqual((decoy_victim / "keep.txt").read_text(), "must survive\n")
        self.assertFalse((moved / GOOD[0]).exists())

    def test_fallback_path_without_dir_fd_sweeps_normally_and_blocks_swapped_parent(self):
        self.box.folder(GOOD[0])
        with mock.patch.object(plugins, "_SUPPORTS_PINNED_DIR", False):
            code, out = sweep(self.box)
        self.assertEqual(code, 0, out)
        self.assertIn("removed 1 folder", out)
        self.assertEqual(self.box.names(), [])

        self.box.folder(GOOD[1])
        decoy = self.box.under(self.box.home / "precious_docs")
        decoy_victim = self.box.folder(GOOD[1], parent=decoy)
        (decoy_victim / "keep.txt").write_text("must survive\n")
        moved = self.box.under(self.box.cache.with_name("cache_moved_fb"))
        real_targets = plugins.targets
        swapped = []

        def swap_after_list(*a, **kw):
            found = real_targets(*a, **kw)
            if not swapped:
                swapped.append(True)
                os.rename(self.box.cache, moved)
                os.symlink(decoy, self.box.cache)
            return found

        with mock.patch.object(plugins, "_SUPPORTS_PINNED_DIR", False), \
                mock.patch.object(plugins, "targets", swap_after_list):
            code, out = sweep(self.box)
        self.assertTrue(swapped)
        self.assertEqual(code, 0, out)
        self.assertIn("skipped %s" % GOOD[1], out)
        self.assertEqual((decoy_victim / "keep.txt").read_text(), "must survive\n")

    def test_a_folder_modified_within_a_day_is_kept(self):
        recent = self.box.folder(GOOD[0], age_h=1)
        edge = self.box.folder(GOOD[1], age_h=23.9)
        old = self.box.folder(GOOD[2], age_h=24.1)
        code, out = sweep(self.box)
        self.assertEqual(code, 0, out)
        self.assertTrue(recent.is_dir() and edge.is_dir())
        self.assertFalse(old.exists())

    def test_dry_run_prints_the_targets_and_changes_nothing(self):
        for name in GOOD:
            self.box.folder(name)
        kept = self.box.folder(GOOD[0].replace("temp_git", "temp_gitx"))
        before = {p: os.lstat(p).st_mtime for p in self.box.cache.rglob("*")}
        code, out = sweep(self.box, "--dry-run")
        self.assertEqual(code, 0, out)
        for name in GOOD:
            self.assertIn(name, out)
        self.assertNotIn(kept.name, out)
        self.assertIn("would remove 4 folders", out)
        self.assertEqual({p: os.lstat(p).st_mtime for p in self.box.cache.rglob("*")}, before)
        self.assertEqual(len(self.box.names()), 5)

    def test_the_run_logs_the_count_and_the_bytes_freed(self):
        for name in GOOD[:3]:
            self.box.folder(name, files=3)
        code, out = sweep(self.box)
        self.assertEqual(code, 0, out)
        self.assertIn("removed 3 folders, freed 900 B", out)
        for name in GOOD[:3]:
            self.assertIn("removed %s" % name, out)

    def test_a_run_with_nothing_to_remove_still_says_so(self):
        code, out = sweep(self.box)
        self.assertEqual(code, 0, out)
        self.assertIn("removed 0 folders, freed 0 B", out)

    def test_a_failure_on_one_folder_is_logged_and_the_sweep_goes_on(self):
        for name in GOOD:
            self.box.folder(name)
        real = plugins.shutil.rmtree

        def rmtree(path, *a, **kw):
            if os.fspath(path).endswith(GOOD[1]):
                raise PermissionError(13, "Permission denied", os.fspath(path))
            return real(path, *a, **kw)
        with mock.patch.object(plugins.shutil, "rmtree", rmtree):
            code, out = sweep(self.box)
        self.assertEqual(code, 1)
        self.assertIn("could not remove %s" % GOOD[1], out)
        self.assertIn("removed 3 folders", out)
        self.assertEqual(self.box.names(), [GOOD[1]])

    def test_a_missing_cache_folder_is_not_an_error(self):
        os.rmdir(self.box.cache)
        code, out = sweep(self.box)
        self.assertEqual(code, 0, out)
        self.assertIn("no plugin cache", out)

    def test_it_never_runs_when_the_cache_resolves_outside_the_home_folder(self):
        elsewhere = self.box.outside / "cache"
        elsewhere.mkdir()
        victim = self.box.folder(GOOD[0], parent=elsewhere)
        for cache in (elsewhere, self.box.base):
            code, out = sweep(self.box, cache=cache)
            self.assertEqual(code, 1, out)
            self.assertIn("outside the home folder", out)
            self.assertTrue(victim.is_dir())

    def test_a_cache_folder_that_is_a_link_out_of_home_is_refused(self):
        elsewhere = self.box.outside / "cache"
        elsewhere.mkdir()
        victim = self.box.folder(GOOD[0], parent=elsewhere)
        os.rmdir(self.box.cache)
        self.box.cache.symlink_to(elsewhere)
        code, out = sweep(self.box)
        self.assertEqual(code, 1, out)
        self.assertIn("outside the home folder", out)
        self.assertTrue(victim.is_dir())

    def test_the_home_folder_itself_is_never_a_cache(self):
        victim = self.box.folder(GOOD[0], parent=self.box.home)
        code, out = sweep(self.box, cache=self.box.home)
        self.assertEqual(code, 1, out)
        self.assertTrue(victim.is_dir())

    def test_the_default_cache_is_under_the_home_folder(self):
        self.assertEqual(plugins.cache_dir(), self.box.cache)


class EndToEnd(unittest.TestCase):
    def test_the_real_entry_point_against_a_temp_home(self):
        box = Sandbox(self)
        for name in GOOD:
            box.folder(name)
        box.link("temp_git_%s_ffffff" % STAMP, box.outside)
        box.folder("claude-plugins-official")
        env = dict(os.environ, HOME=str(box.home), PYTHONPATH=str(REPO), FLEETWATCH_NO_MIGRATE="1",
                   XDG_STATE_HOME=str(box.base / "state"), XDG_DATA_HOME=str(box.base / "data"),
                   FLEETWATCH_CONFIG_DIR=str(box.base / "config"))

        def cli(*args):
            return subprocess.run([sys.executable, "-P", "-m", "fleetwatch", "plugins", *args], env=env,
                                  capture_output=True, text=True, cwd=str(box.base), timeout=60)
        dry = cli("sweep", "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("would remove 4 folders", dry.stdout)
        self.assertEqual(len(box.names()), 6)
        real = cli("sweep")
        self.assertEqual(real.returncode, 0, real.stderr)
        self.assertIn("removed 4 folders, freed 1.2 KB", real.stdout)
        self.assertEqual(box.names(), ["claude-plugins-official", "temp_git_%s_ffffff" % STAMP])
        self.assertEqual((box.outside / "precious.txt").read_text(), "keep me\n")


class Schedule(unittest.TestCase):
    """The daily job: `fleetwatch plugins schedule install|remove|status`."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.base = Path(d.name).resolve()
        p = mock.patch.dict(os.environ, {
            "FLEETWATCH_LAUNCH_AGENTS_DIR": str(self.base / "agents"),
            "FLEETWATCH_SYSTEMD_USER_DIR": str(self.base / "systemd"),
            "XDG_STATE_HOME": str(self.base / "state"), "XDG_DATA_HOME": str(self.base / "data"),
            "FLEETWATCH_CONFIG_DIR": str(self.base / "config")})
        p.start()
        self.addCleanup(p.stop)

    def run_cli(self, verb, platform):
        out = io.StringIO()
        with mock.patch.object(schedule.sys, "platform", platform):
            code = plugins.main(["schedule", verb], out)
        return code, out.getvalue()

    def test_a_daily_launchd_agent_is_written_and_not_loaded(self):
        with mock.patch.object(subprocess, "run") as run:
            code, out = self.run_cli("install", "darwin")
        run.assert_not_called()
        self.assertEqual(code, 0)
        import plistlib
        plist = plistlib.loads((self.base / "agents" / "local.fleetwatch.plugins-sweep.plist").read_bytes())
        self.assertEqual(plist["StartInterval"], 86400)
        self.assertEqual(plist["ProgramArguments"][-3:], ["fleetwatch", "plugins", "sweep"])
        self.assertTrue(plist["StandardOutPath"].endswith("plugins-sweep.log"))
        self.assertIn("not loaded", out)
        self.assertIn(": installed", self.run_cli("status", "darwin")[1])
        self.assertIn("removed", self.run_cli("remove", "darwin")[1])

    def test_linux_writes_a_daily_timer_and_a_valid_cron_line(self):
        code, out = self.run_cli("install", "linux")
        timer = (self.base / "systemd" / "fleetwatch-plugins-sweep.timer").read_text()
        self.assertIn("OnUnitActiveSec=1440min", timer)
        self.assertIn("every day", timer)
        cron = [x for x in out.splitlines() if x.startswith("or use cron")][0]
        self.assertRegex(cron, r"^or use cron: [0-9]+ [0-9]+ \* \* \* ")
        self.assertIn("plugins sweep", cron)

    def test_a_bad_verb_prints_usage(self):
        out = io.StringIO()
        with mock.patch.object(sys, "stderr", io.StringIO()):
            code = plugins.main(["schedule", "bogus"], out)
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
