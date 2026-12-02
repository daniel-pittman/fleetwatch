"""`fleetwatch plugins sweep`: remove the plugin updater's leftover temporary clones from the plugin cache.

Claude Code's plugin updater clones a marketplace plugin into a `temp_*` folder under
~/.claude/plugins/cache and never removes it; nothing reads them. This sweep deletes folders, so every
target must pass every guard, and a target that fails one is left alone:

- it is an entry directly under the cache folder (the cache is listed once; nothing is searched for below it);
- its whole name matches TEMP_NAME (a full match, not a search);
- lstat says it is a real directory: never a symbolic link, a file or anything else;
- its own last-modified time is more than MIN_AGE_S ago, so a clone being written now is never touched;
- it is removed by its own full path with shutil.rmtree, which does not follow links inside the folder and
  refuses a link at the top, after one more lstat right before the delete.

The cache folder is ~/.claude/plugins/cache under the current home folder. A caller may name another folder
(the tests do); the sweep refuses to run unless that folder resolves to a place strictly inside the home
folder. `fleetwatch plugins schedule install|remove|status` manages the daily job.
"""
import argparse
import inspect
import os
import re
import shutil
import stat
import sys
import time
from pathlib import Path

# Both pieces are ASCII-only and fullmatch is used, so a trailing newline or a Unicode digit never matches.
TEMP_NAME = re.compile(r"temp_(git|subdir)_[0-9]{13}_[a-z0-9]{6}(\.clone)?")
MIN_AGE_S = 24 * 3600

_SUPPORTS_PINNED_DIR = (
    hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "O_DIRECTORY")
    and os.listdir in os.supports_fd
    and os.stat in os.supports_dir_fd
    and os.stat in os.supports_follow_symlinks
    and os.open in os.supports_dir_fd
    and os.scandir in os.supports_fd
    and getattr(shutil.rmtree, "avoids_symlink_attacks", False)
    and "dir_fd" in inspect.signature(shutil.rmtree).parameters
)


def cache_dir():
    return Path.home() / ".claude" / "plugins" / "cache"


def inside_home(path):
    """True when `path` resolves (links followed) to a place strictly inside the home folder."""
    home = os.path.realpath(Path.home())
    real = os.path.realpath(path)
    try:
        return real != home and os.path.commonpath([real, home]) == home
    except ValueError:
        return False


def _tree_bytes_fd(name, dir_fd):
    """The bytes under a real directory `name` relative to `dir_fd`, following no link."""
    try:
        root_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except OSError:
        return 0
    total, seen, stack = 0, set(), [root_fd]
    try:
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    entries = list(it)
                for e in entries:
                    try:
                        st = e.stat(follow_symlinks=False)
                        if stat.S_ISDIR(st.st_mode):
                            try:
                                sub = os.open(e.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur)
                                stack.append(sub)
                            except OSError:
                                continue
                            continue
                        key = (st.st_dev, st.st_ino)
                        if st.st_nlink > 1 and key in seen:
                            continue
                        seen.add(key)
                        total += st.st_size
                    except OSError:
                        continue
            except OSError:
                pass
            finally:
                os.close(cur)
    finally:
        for fd in stack:
            os.close(fd)
    return total


def tree_bytes(path, dir_fd=None):
    """The bytes under a real directory, counting each hard-linked file once and following no link."""
    if dir_fd is not None:
        return _tree_bytes_fd(path, dir_fd)
    total, seen, stack = 0, set(), [path]
    while stack:
        try:
            entries = list(os.scandir(stack.pop()))
        except OSError:
            continue
        for e in entries:
            try:
                st = e.stat(follow_symlinks=False)
                if stat.S_ISDIR(st.st_mode):
                    stack.append(e.path)
                    continue
                key = (st.st_dev, st.st_ino)
                if st.st_nlink > 1 and key in seen:
                    continue
                seen.add(key)
                total += st.st_size
            except OSError:
                continue
    return total


def _real_dir(path, dir_fd=None):
    """The stat of `path` (not following links) when it is a real directory, else None."""
    try:
        st = os.stat(path, dir_fd=dir_fd, follow_symlinks=False) if dir_fd is not None else os.lstat(path)
    except OSError:
        return None
    return st if stat.S_ISDIR(st.st_mode) else None


def targets(root, now, dir_fd=None):
    """(name, path) for each entry directly under `root` that passes every guard, sorted by name."""
    found = []
    names = os.listdir(dir_fd) if dir_fd is not None else os.listdir(root)
    for name in sorted(names):
        if not TEMP_NAME.fullmatch(name):
            continue
        path = os.path.join(root, name)
        st = _real_dir(name, dir_fd=dir_fd) if dir_fd is not None else _real_dir(path)
        if st is None or now - st.st_mtime <= MIN_AGE_S:
            continue
        found.append((name, path))
    return found


def size_label(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" if unit == "B" else "%.1f %s") % (n, unit)
        n /= 1024.0


def _plural(n, word):
    return "%d %s%s" % (n, word, "" if n == 1 else "s")


def sweep(out, dry_run=False, cache=None, now=None):
    """Remove (or with dry_run list) the leftover clones. Returns 0, or 1 when the cache cannot be swept
    safely or a folder could not be removed."""
    cache = Path(cache) if cache is not None else cache_dir()
    if not os.path.lexists(cache):
        print("no plugin cache at %s; nothing to do" % cache, file=out)
        return 0
    if not inside_home(cache):
        print("refusing to sweep %s: it resolves outside the home folder" % cache, file=out)
        return 1
    root = os.path.realpath(cache)
    now = time.time() if now is None else now
    dir_fd = None
    try:
        if _SUPPORTS_PINNED_DIR:
            try:
                dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            except OSError as e:
                print("could not read %s: %s" % (cache, e), file=out)
                return 1
        try:
            found = targets(root, now, dir_fd=dir_fd)
        except OSError as e:
            print("could not read %s: %s" % (cache, e), file=out)
            return 1
        count = freed = failed = 0
        verb = "would remove" if dry_run else "removed"
        for name, path in found:
            if dry_run:
                size = tree_bytes(name, dir_fd=dir_fd) if dir_fd is not None else tree_bytes(path)
                print("would remove %s (%s)" % (name, size_label(size)), file=out)
                count, freed = count + 1, freed + size
                continue
            try:
                if dir_fd is not None:
                    if _real_dir(name, dir_fd=dir_fd) is None:
                        print("skipped %s: it is no longer a real folder directly in the cache" % name, file=out)
                        continue
                    size = tree_bytes(name, dir_fd=dir_fd)
                    shutil.rmtree(name, dir_fd=dir_fd)
                else:
                    if os.path.dirname(os.path.realpath(path)) != root or not inside_home(path) or _real_dir(path) is None:
                        print("skipped %s: it is no longer a real folder directly in the cache" % name, file=out)
                        continue
                    size = tree_bytes(path)
                    shutil.rmtree(path)
            except OSError as e:
                failed += 1
                print("could not remove %s: %s" % (name, e), file=out)
                continue
            count, freed = count + 1, freed + size
            print("removed %s (%s)" % (name, size_label(size)), file=out)
    finally:
        if dir_fd is not None:
            os.close(dir_fd)
    print("plugin cache sweep%s: %s %s, %s %s%s"
          % (" (dry run)" if dry_run else "", verb, _plural(count, "folder"),
             "would free" if dry_run else "freed", size_label(freed),
             "; %d could not be removed" % failed if failed else ""), file=out)
    return 1 if failed else 0


def build_parser():
    p = argparse.ArgumentParser(
        prog="fleetwatch plugins",
        description="Housekeeping for Claude Code's plugin cache. sweep: remove the plugin updater's leftover "
                    "temp_git_* and temp_subdir_* clones (directly under ~/.claude/plugins/cache, real "
                    "folders, last modified over 24 hours ago). schedule: run the sweep daily.")
    p.add_argument("verb", choices=("sweep", "schedule"))
    p.add_argument("--dry-run", action="store_true", help="sweep: print what would be removed and change nothing")
    return p


def main(argv, out=None, cache=None, now=None):
    out = out or sys.stdout
    if argv[:1] == ["schedule"]:
        from . import schedule
        return schedule.main(argv[1:], out, schedule.PLUGINS)
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else 2
    return sweep(out, args.dry_run, cache, now)
