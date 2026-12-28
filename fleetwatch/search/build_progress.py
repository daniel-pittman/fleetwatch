"""How a running build tells the refresh that started it that it is advancing.

The refresh creates an empty file and names it in PROGRESS_ENV; the build makes that file longer
each time it finishes a stage or a batch of embedded windows, and the refresh watches its size. An
encoder running under another interpreter loads this file by path, so it imports nothing but os.
"""
import os

PROGRESS_ENV = "FLEETWATCH_BUILD_PROGRESS"


def report():
    """Record one advance. Does nothing when no refresh is watching, and never fails a build."""
    path = os.environ.get(PROGRESS_ENV)
    if not path:
        return
    try:
        # Without O_CREAT: a file its refresh has already removed is not left behind again.
        fd = os.open(path, os.O_WRONLY | os.O_APPEND)
    except OSError:
        return
    try:
        os.write(fd, b".")
    except OSError:
        pass
    finally:
        os.close(fd)


def advances(path):
    """How many advances the file at `path` records."""
    try:
        return os.stat(path).st_size
    except OSError:
        return 0
