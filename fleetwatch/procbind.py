"""Bind a Claude session record to its live macOS process and caller ancestry."""
import ctypes
import ctypes.util
import datetime as dt
import os
import re
import sys

from . import data


class _BSDInfo(ctypes.Structure):
    # macOS SDK sys/proc_info.h, struct proc_bsdinfo (MAXCOMLEN=16).
    _fields_ = [(name, ctypes.c_uint32) for name in (
        "flags", "status", "xstatus", "pid", "ppid", "uid", "gid", "ruid",
        "rgid", "svuid", "svgid", "reserved")]
    _fields_ += [("comm", ctypes.c_char * 16), ("name", ctypes.c_char * 32)]
    _fields_ += [(name, ctypes.c_uint32) for name in (
        "nfiles", "pgid", "pjobc", "e_tdev", "e_tpgid", "nice")]
    _fields_ += [("start_sec", ctypes.c_uint64), ("start_usec", ctypes.c_uint64)]


assert ctypes.sizeof(_BSDInfo) == 136
assert _BSDInfo.start_sec.offset == 120


def start_time(pid):
    """Kernel start time as epoch seconds, or None when unavailable."""
    if sys.platform != "darwin" or not isinstance(pid, int) or pid <= 0:
        return None
    try:
        lib = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib")
        function = lib.proc_pidinfo
        function.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                             ctypes.c_void_p, ctypes.c_int]
        function.restype = ctypes.c_int
        info = _BSDInfo()
        if function(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info)) != ctypes.sizeof(info):
            return None
        if info.pid != pid or not info.start_sec or info.start_usec >= 1_000_000:
            return None
        return info.start_sec + info.start_usec / 1_000_000
    except (OSError, AttributeError, TypeError, ValueError):
        return None


def _record_time(value):
    # Claude Code's procStart is UTC ctime text, with one-second precision.
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.strptime(value, "%a %b %d %H:%M:%S %Y")
        return parsed.replace(tzinfo=dt.timezone.utc).timestamp()
    except ValueError:
        return None


def bound(record, caller_pid, *, ancestry=None, environ=None):
    """Return (trusted, reason); every lookup failure refuses the binding."""
    if not isinstance(record, dict):
        return False, "invalid session record"
    pid = record.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return False, "invalid session pid"
    if sys.platform != "darwin":
        return False, "process binding is not available on this platform"
    started = start_time(pid)
    expected = _record_time(record.get("procStart"))
    if started is None:
        return False, "session process is not live or its start time is unavailable"
    if expected is None or abs(started - expected) > 2:
        return False, "session process start time does not match"
    ancestry = ancestry if ancestry is not None else data.Ancestry()
    environ = os.environ if environ is None else environ
    seen = set()
    current = caller_pid
    try:
        while isinstance(current, int) and current > 1 and current not in seen and len(seen) < 512:
            seen.add(current)
            if current == pid:
                name = ancestry.process_name(pid) if hasattr(ancestry, "process_name") else None
                from .indexes import _hosted_claude, JS_HOSTS
                executable = os.path.basename(name).lower() if name else ""
                args = (ancestry.process_args(pid) if executable in JS_HOSTS and
                        hasattr(ancestry, "process_args") else None)
                if not (re.match(r"^claude(?:$|[- .])", executable) or
                        executable in JS_HOSTS and args and _hosted_claude(args)):
                    return False, "session ancestor is not a Claude process"
                marker = environ.get("CLAUDE_PID")
                if marker is not None and marker != str(pid):
                    return False, "CLAUDE_PID does not match session process"
                marker = environ.get("CLAUDE_CODE_SESSION_ID")
                if marker is not None and marker != record.get("sessionId"):
                    return False, "CLAUDE_CODE_SESSION_ID does not match session record"
                return True, "bound to live session process"
            current = ancestry.get(current)
    except (OSError, ValueError, TypeError, AttributeError):
        return False, "process ancestry is unavailable"
    return False, "session process is not an ancestor of caller"
