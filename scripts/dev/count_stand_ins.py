"""Count executable stand-ins while running unittest discovery in this process.

Run with a temporary HOME. Pass test module filenames to limit discovery during
development; with no filenames this uses the normal ``discover -s tests`` suite.
"""

import argparse
import atexit
from collections import Counter
import fcntl
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import unittest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("modules", nargs="*", help="test module paths (default: all tests)")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root))
    sys.path.insert(0, str(root / "tests"))
    os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")
    counts = Counter()
    by_module = Counter()
    written = set()
    executables = set()
    owners = {}
    active = ["discovery"]
    temp_roots = {Path(folder).resolve() for folder in (tempfile.gettempdir(), "/tmp", "/var/tmp")}

    def temporary(path):
        return path is not None and any(path.is_relative_to(root) for root in temp_roots)

    def path_of(value, dir_fd=None, follow_symlink=True):
        try:
            if isinstance(value, int):
                return None
            path = Path(os.fsdecode(value))
            if not path.is_absolute() and dir_fd is not None and dir_fd >= 0:
                try:
                    parent = os.readlink("/dev/fd/%d" % dir_fd)
                except OSError:
                    parent = fcntl.fcntl(dir_fd, fcntl.F_GETPATH, b"\0" * 1024).split(b"\0", 1)[0]
                path = Path(os.fsdecode(parent)) / path
            if follow_symlink:
                return Path(os.path.realpath(path))
            return Path(os.path.realpath(path.parent)) / path.name
        except (TypeError, ValueError, OSError):
            return None

    def record(kind, module=None):
        counts[kind] += 1
        by_module[(module or active[0], kind)] += 1

    def hook(event, payload):
        if event == "open":
            path = path_of(payload[0])
            if path is None:
                return
            flags = payload[2]
            if isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
                written.add(path)
            # Python's open audit event has flags but no mode. An os.open call
            # with an executable creation mode is counted by the os.open wrapper.
        elif event == "os.chmod":
            path = path_of(payload[0])
            if (path is not None and payload[1] & 0o111 and path.is_file()
                    and not stat.S_IMODE(path.stat().st_mode) & 0o111):
                executables.add(path)
                owners[path] = active[0]
                record("executable")
        elif event == "subprocess.Popen":
            program = os.fsdecode(payload[0])
            env = payload[3] or os.environ
            if payload[2] and os.sep in program and not os.path.isabs(program):
                resolved = os.path.join(payload[2], program)
            elif not os.path.isabs(program):
                resolved = shutil.which(program, path=env.get("PATH"))
            else:
                resolved = program
            path = path_of(resolved)
            if path is not None and (path in written or temporary(path)):
                record("launch")
        elif event in ("os.exec", "os.posix_spawn"):
            path = path_of(payload[0])
            if path is not None and (path in written or temporary(path)):
                record("launch")
        elif event in ("os.remove", "os.unlink"):
            path = path_of(payload[0], payload[1] if len(payload) > 1 else None, follow_symlink=False)
            if path is not None and path in executables:
                record("delete", owners.get(path))
                executables.discard(path)

    real_open = os.open

    def tracked_open(path, flags, mode=0o777, *, dir_fd=None):
        resolved = path_of(path, dir_fd)
        existed = resolved is not None and resolved.exists()
        result = real_open(path, flags, mode, dir_fd=dir_fd)
        if flags & os.O_CREAT and mode & 0o111 and not existed:
            if resolved is not None:
                executables.add(resolved)
                owners[resolved] = active[0]
                record("executable")
        return result

    original_run = unittest.TestCase.run

    def tracked_run(test, result=None):
        active[0] = test.__class__.__module__
        try:
            return original_run(test, result)
        finally:
            active[0] = "discovery"

    sys.addaudithook(hook)
    os.open = tracked_open
    unittest.TestCase.run = tracked_run

    def report():
        print("stand-ins: executable=%d launch=%d delete=%d" %
              (counts["executable"], counts["launch"], counts["delete"]))
        print("top modules (executable, launch, delete):")
        modules = Counter()
        for (name, _kind), count in by_module.items():
            modules[name] += count
        for name, _ in modules.most_common(10):
            print("  %s: %d, %d, %d" %
                  (name, by_module[name, "executable"], by_module[name, "launch"], by_module[name, "delete"]))

    # Registered before test imports so their shared-fixture cleanup runs first.
    atexit.register(report)
    try:
        loader = unittest.TestLoader()
        if args.modules:
            suite = unittest.TestSuite(loader.loadTestsFromName(Path(m).stem) for m in args.modules)
        else:
            suite = loader.discover("tests", pattern="test*.py", top_level_dir=None)
        result = unittest.TextTestRunner(verbosity=1).run(suite)
    finally:
        unittest.TestCase.run = original_run
        os.open = real_open
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
