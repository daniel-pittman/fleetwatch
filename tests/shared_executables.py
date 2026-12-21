"""Executable fixtures shared by process-boundary tests for one test run."""

import atexit
import os
from pathlib import Path
import shutil
import tempfile

_root = None
_scripts = {}


def script(name, body):
    """Return one stable executable path for a fixed script body."""
    global _root
    if _root is None:
        _root = Path(os.path.realpath(tempfile.mkdtemp(prefix="fleetwatch-stand-ins-")))
        # Tests reap children before process exit; the folder must outlive them.
        atexit.register(shutil.rmtree, _root)
    if name in _scripts:
        path, previous = _scripts[name]
        if previous != body:
            raise ValueError("stand-in body changed for " + name)
        return path
    path = _root / name
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o700)
    _scripts[name] = path, body
    return path


def link(bin_dir, command, name, body):
    """Expose a shared executable on a test's isolated PATH without copying it."""
    target = script(name, body)
    link_path = Path(bin_dir) / command
    link_path.symlink_to(target)
    return link_path


def set_mode(path, mode):
    """Change permissions only on a shared script for module trust tests."""
    target = Path(path)
    if _root is None or target not in (item[0] for item in _scripts.values()):
        raise ValueError("mode changes require a shared stand-in")
    target.chmod(mode)
