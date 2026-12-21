"""fleetwatch iTerm2 tab map, jump and send. The tty and the message reach AppleScript as argv only."""
import os
import re
import shlex
import subprocess
import threading
from time import monotonic

from .data import clean, trunc
from . import runner

TTY_RE = re.compile(r"/dev/ttys[0-9]+")
TIMED_OUT = "timed out talking to iTerm2"
LIST_TTL_SECONDS = 60
_list_lock = threading.Lock()
_list_cache = None

# The tty arrives as argv item 1, never in the script text. `is running` is checked
# outside any `tell` so that a closed iTerm2 is reported rather than launched. The list
# script reads every tty in one bulk Apple event; a per-session loop takes seconds.
ITERM_LIST_SCRIPT = """on run argv
    if application "iTerm2" is not running then error "iTerm2 is not running"
    tell application "iTerm2" to set ttyLists to tty of sessions of tabs of windows
    set AppleScript's text item delimiters to linefeed
    set out to ""
    repeat with perWindow in ttyLists
        repeat with perTab in perWindow
            set out to out & (perTab as text) & linefeed
        end repeat
    end repeat
    return out
end run
"""

ITERM_JUMP_SCRIPT = """on run argv
    set target to item 1 of argv
    if application "iTerm2" is not running then error "iTerm2 is not running"
    tell application "iTerm2"
        repeat with w in windows
            repeat with t in tabs of w
                repeat with s in sessions of t
                    if (tty of s) is target then
                        select w
                        select t
                        select s
                        activate
                        return "ok"
                    end if
                end repeat
            end repeat
        end repeat
    end tell
    error "no iTerm2 session on that terminal"
end run
"""

# The send scripts find the window and tab that hold the terminal by reading ttys, then address the write
# to "the session of that tab whose tty is the target": iTerm2 resolves that when it handles the write
# itself, so the text goes to the session on that terminal or the write fails. A session found first and
# written to afterwards by its place (window 2, tab 1) could be another session by then, since windows
# reorder as focus moves. Windows are addressed by ID for the same reason. The tty and the message arrive
# as argv, never in the script text: the message is untrusted text that may hold quotes, backslashes or
# AppleScript source. The text and the return are two scripts, so send.py can check the session again
# between them; the text goes in with `newline no`, since Claude Code reads one `write text` as a paste
# and the return that ends a paste lands inside the box instead of submitting it. Nothing is selected or
# activated, so the board keeps focus, and nothing is created: a terminal with no session refuses.
_SEND_FIND = """on run argv
    set target to item 1 of argv
    if application "iTerm2" is not running then error "iTerm2 is not running"
    tell application "iTerm2"
        repeat with windowRef in (get id of windows)
            set wid to windowRef as integer
            set perWindow to tty of sessions of tabs of window id wid
            if class of perWindow is not list then set perWindow to {perWindow}
            repeat with t from 1 to count of perWindow
                set perTab to item t of perWindow
                if class of perTab is not list then set perTab to {perTab}
                repeat with ttyRef in perTab
                    if (ttyRef as text) is target then
"""
_SEND_END = """                        return "ok"
                    end if
                end repeat
            end repeat
        end repeat
    end tell
    error "no iTerm2 session on that terminal"
end run
"""
_SEND_TO = "                        tell (first session of tab t of window id wid whose tty is target) to write text "
ITERM_TYPE_SCRIPT = _SEND_FIND + _SEND_TO + "(item 2 of argv) newline no\n" + _SEND_END
ITERM_SUBMIT_SCRIPT = _SEND_FIND + _SEND_TO + "(character id 13) newline no\n" + _SEND_END
SEND_SCRIPTS = (ITERM_TYPE_SCRIPT, ITERM_SUBMIT_SCRIPT)

# The command arrives as argv item 1, never in the script text. It runs as the window's process rather
# than through `write text`: typed text races the shell's startup and any key pressed as the window
# takes focus, so one stray character turned `cd ... && claude` into a command that does not exist.
ITERM_OPEN_SCRIPT = """on run argv
    tell application "iTerm2"
        activate
        set w to (create window with default profile command (item 1 of argv))
        return id of w
    end tell
end run
"""


def valid_tty(value):
    return isinstance(value, str) and bool(TTY_RE.fullmatch(value))


def parse_tty_table(text):
    """pid -> /dev/ttysNNN from `ps -axo pid=,tty=` output; sessions without a tty are left out."""
    table = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and valid_tty("/dev/" + parts[1]):
            table[int(parts[0])] = "/dev/" + parts[1]
    return table


def read_ttys():
    try:
        out = runner.run(shlex.split(os.environ.get("FLEETWATCH_TTY_CMD", "ps -axo pid=,tty=")),
                             capture_output=True, text=True, timeout=10)
        return parse_tty_table(out.stdout) if out.returncode == 0 else {}
    except Exception:
        return {}


def osascript(script, args=()):
    """(ok, output or short reason). The script goes in on stdin and arguments as argv."""
    argv = shlex.split(os.environ.get("FLEETWATCH_OSASCRIPT", "osascript")) + ["-"] + list(args)
    try:
        out = runner.run(argv, input=script, capture_output=True, text=True, timeout=10)
    except subprocess.TimeoutExpired:
        # Not str(exc): it quotes the command line, and a send's command line holds the message.
        return False, TIMED_OUT
    except Exception as exc:
        return False, clean(str(exc))[:80] or "osascript failed"
    if out.returncode != 0:
        lines = [ln for ln in clean(out.stderr).split("\n") if ln.strip()]
        reason = lines[-1].strip() if lines else "exit %d" % out.returncode
        return False, trunc(re.sub(r"^\d+:\d+: (execution error: )?", "", reason), 90, True)
    return True, out.stdout


def read_iterm():
    """(set of iTerm2 session ttys or None, reason when None)."""
    ok, out = osascript(ITERM_LIST_SCRIPT)
    if not ok:
        return None, out
    return {ln.strip() for ln in out.splitlines() if valid_tty(ln.strip())}, None


def jump_to_tty(tty):
    """(ok, reason). Raises nothing; an invalid tty never reaches osascript."""
    global _list_cache
    if not valid_tty(tty):
        return False, "not a terminal device"
    ok, out = osascript(ITERM_JUMP_SCRIPT, [tty])
    if ok:
        return True, ""
    # A different application may have taken the tty without changing the device set.
    with _list_lock:
        _list_cache = None
    return False, out


def type_into_tty(tty, text):
    """(ok, reason). Types text, without a return, into the iTerm2 session on tty. The caller has already
    checked what is running there (see send.py); this only delivers."""
    if not valid_tty(tty):
        return False, "not a terminal device"
    ok, out = osascript(ITERM_TYPE_SCRIPT, [tty, text])
    return (True, "") if ok else (False, out)


def submit_tty(tty):
    """(ok, reason). Sends a return to the iTerm2 session on tty."""
    if not valid_tty(tty):
        return False, "not a terminal device"
    ok, out = osascript(ITERM_SUBMIT_SCRIPT, [tty])
    return (True, "") if ok else (False, out)


def open_window(command):
    """(ok, window id or reason). Opens one new iTerm2 window running command; it closes when that ends."""
    ok, out = osascript(ITERM_OPEN_SCRIPT, [command])
    return ok, out.strip()


def _session_list(devices, use_cache):
    global _list_cache
    # Keep only the most recent set. An intervening change invalidates even a matching
    # set, and a failed lookup must retain its reason instead of serving old tabs.
    with _list_lock:
        if use_cache and _list_cache is not None:
            previous, expires, result = _list_cache
            if devices == previous and monotonic() < expires:
                return result
        iterm, err = read_iterm()
        result = (None if iterm is None else frozenset(iterm), err)
        _list_cache = devices, monotonic() + LIST_TTL_SECONDS, result
        return result


def jump_context(*, use_cache=False):
    """Always refresh pid ownership. Only snapshots may reuse the last tab lookup."""
    ttys = read_ttys()
    iterm, err = _session_list(frozenset(ttys.values()), use_cache)
    return {"ttys": ttys, "iterm": iterm, "err": err}
