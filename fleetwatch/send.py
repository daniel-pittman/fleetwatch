"""Type a message into a running session's Claude Code prompt from the board.

The text reaches Claude as input typed at its own terminal, so it carries the owner's authority; a
message between sessions never does. That makes the target the whole safety question: text typed into
another session is an instruction to the wrong one, text typed into a shell runs as a command, text typed
into an editor runs as editor commands, and text typed into a permission prompt answers it.

Two things keep it on target. The board hands this module one session ID, the one its row's own data
carries (views.Node.tell), with the process and terminal the last refresh saw for it. Then every check
here runs at send time against fresh reads, the terminal's processes and the registry, never against that
refresh: the registry must still say this session ID is this process, and that process must hold the
terminal alone. A check that cannot tell refuses. fleetwatch never stores or logs the message.
"""
import os
import re
import shlex
import subprocess
import time
import unicodedata

from . import data, iterm, settings

MAX_LEN = 2000
CLAUDE_COMM = "claude"

# Registry states in which Claude Code itself is reading its prompt. `shell` is Claude with a background
# shell running: that shell is in its own session and process group, off the terminal's foreground.
# Anything else, a missing or unknown state included, is refused.
SAFE_STATES = {"idle", "busy", "shell"}

# What may share Claude Code's foreground process group besides Claude itself. A name qualifies only when
# Claude Code runs it there as a helper that talks over pipes and never reads the terminal: caffeinate
# (keeps the machine awake), the runtimes MCP servers run on, and a server named for MCP. Names are the
# executable's own (ps `ucomm`), which a process title cannot change. Python is matched in any case and
# version: a framework build on macOS names its executable `Python`, other builds `python3.11`. Anything
# else in the group refuses, so an editor opened with Ctrl-G refuses whatever it is named, unless it runs
# on one of these runtimes (README, Limits). settings.toml `[send] helpers` adds names (send_helpers()).
HELPERS = {"caffeinate", "node", "uv", "dart"}
_HELPER_RE = re.compile(r"(?i:python[0-9.]*)|.*mcp.*")
# A shell is never a helper, whatever its arguments: nothing in an argv proves that a shell, or the
# command it runs, will not read the terminal. A shell named in `[send] helpers` stays refused, and
# these names also choose the wording of the refusal.
SHELLS = {"bash", "zsh", "sh", "dash", "ksh", "fish", "csh", "tcsh"}

# The pause between typing the text and sending the return: Claude Code reads one `write text` as a
# paste, and a return that arrives before the paste ends is taken into the box instead of submitting it.
SETTLE_S = 0.2

TYPED = "typed but not submitted"
ONE_LINE = "one line only: no newline, tab or other control character"

# Cc covers newline, tab, escape (which could end a bracketed paste) and DEL; Zl and Zp are the Unicode
# line and paragraph separators, which break a line the way a newline does.
_BREAKS = {"Cc", "Zl", "Zp"}

# What Ctrl-T on a session types when settings.toml `[jump] review_message` is unset or unusable.
DEFAULT_REVIEW_MESSAGE = ("Please go through your pending questions and only the to-dos that are overdue or due "
                          "today with me, one at a time, using the AskUserQuestion tool, and give me the context "
                          "for each. Leave to-dos due later for another time.")

# fresh_state's answer when the registry does not settle which session the process is.
AMBIGUOUS = object()


def check_text(text):
    """None when text may be sent, else the reason it may not."""
    if has_break(text):
        return ONE_LINE
    if not text.strip():
        return "type a message first"
    if len(text) > MAX_LEN:
        return "too long: %d of %d characters" % (len(text), MAX_LEN)
    return None


def review_message(raw=None):
    """(text, warning): the `[jump] review_message` setting, read each time, else the default. A value that
    is not one sendable line of text gives the default and a warning that names the key and the problem."""
    if raw is None:
        raw, error = settings.load_with_error()
        if error is not None:
            return DEFAULT_REVIEW_MESSAGE, "settings.toml could not be read (%s); using the default" % type(error).__name__
    table = raw.get("jump")
    if not isinstance(table, dict) or "review_message" not in table:
        return DEFAULT_REVIEW_MESSAGE, None
    value = table["review_message"]
    if not isinstance(value, str):
        problem = "is not text"
    else:
        value = value.strip()
        problem = check_text(value)
        problem = "is empty" if not value else ("is not usable (%s)" % problem if problem else None)
    if problem:
        return DEFAULT_REVIEW_MESSAGE, "settings.toml [jump] review_message %s; using the default" % problem
    return value, None


def has_break(text):
    return any(unicodedata.category(c) in _BREAKS for c in text)


def parse_terminal(text):
    """What `ps -o pid=,pgid=,tpgid=,stat=,ucomm=,args= -t TTY` says about a terminal: {"pids": every pid
    on it, "fg": the foreground group or None, "bad": a line that did not parse}. The group is {"leader",
    "stat", "command", "members"}: command is the leader's argv, members are (pid, ucomm, argv) for the
    group's other processes. fg is None when the terminal has no foreground group or no process leads it.
    The argv may hold spaces."""
    rows, bad = [], False
    for line in text.splitlines():
        parts = line.split(None, 5)
        if len(parts) == 6 and parts[0].isdigit() and parts[1].isdigit() and parts[2].isdigit():
            rows.append((int(parts[0]), int(parts[1]), int(parts[2]), parts[3], parts[4], parts[5].strip()))
        elif line.strip():
            bad = True
    out = {"pids": {r[0] for r in rows}, "fg": None, "bad": bad}
    for pid, _pgid, tpgid, stat, _ucomm, args in rows:
        if pid == tpgid != 0:
            members = [(p, u, a) for p, g, _t, _s, u, a in rows if g == tpgid and p != pid]
            out["fg"] = {"leader": pid, "stat": stat, "command": args, "members": members}
            break
    return out


def read_terminal(tty):
    """parse_terminal for a tty, or None when it cannot be read."""
    cmd = shlex.split(os.environ.get("FLEETWATCH_FG_CMD", "ps -o pid=,pgid=,tpgid=,stat=,ucomm=,args= -t"))
    try:
        out = subprocess.run(cmd + [tty[len("/dev/"):]], capture_output=True, text=True, timeout=10)
    except Exception:
        return None
    return parse_terminal(out.stdout) if out.returncode == 0 else None


def _program(args):
    """The program name an argv stands for: the basename of its first word, without a login shell's -."""
    words = args.split()
    return os.path.basename(words[0]).lstrip("-") if words else ""


def foreign_member(members, extra=frozenset()):
    """The executable name of the first group member that is not a known helper, else None. `extra`
    holds more helper names (settings); a shell among them is not a helper."""
    for _pid, ucomm, args in members:
        if ucomm in HELPERS or _HELPER_RE.fullmatch(ucomm) or (ucomm in extra and ucomm not in SHELLS):
            continue
        return data.clean(ucomm or _program(args)) or "a program"
    return None


def terminal_problem(name, pid, tty):
    """None when the session's own Claude Code holds the terminal and nothing it started reads it."""
    term = read_terminal(tty)
    if term is None or pid not in term["pids"]:
        return "%s is no longer on that terminal" % name
    if term["bad"]:
        return "cannot read what is running on %s's terminal" % name
    fg = term["fg"]
    if fg is None:
        return "nothing is running in the foreground of %s's terminal" % name
    if _program(fg["command"]) != CLAUDE_COMM:
        shown = data.clean(_program(fg["command"]))
        return "%s's terminal is running %s, not Claude Code" % (name, shown or "something else")
    if fg["leader"] != pid:
        return "%s's terminal is running another Claude Code, not this session" % name
    if "T" in fg["stat"]:
        return "%s's Claude Code is stopped" % name
    if "Z" in fg["stat"]:
        return "%s's Claude Code has exited" % name
    program = foreign_member(fg["members"], settings.send_helpers())
    if program in SHELLS:
        return "%s is running a command; try again when it finishes" % name
    if program:
        return "%s is running in %s; finish there first" % (program, name)
    return None


def fresh_state(paths, pid, sid):
    """What the registry says, now, about session `sid` in process `pid`: its status ("" when the
    registry gives none), None when the registry does not say that session is that process, or AMBIGUOUS
    when the registry does not settle which session the process is.

    The registry must tie the two together both ways. Every row on the process must carry this session
    ID: a second session's row there, or a row with no ID, means the text could be read by a session
    other than the one picked. And no other running process may carry the ID. A row the session left
    behind on a process that has ended is not a reader and does not count. Rows that agree on both but
    not on the status give no status. The status is not filled in from `claude agents`: that read is
    slow and older than the terminal checks it would follow."""
    rows = data.read_registry(paths["sessions"])
    here = [r for r in rows if r["pid"] == pid]
    if not any(r["sessionId"] == sid for r in here):
        return None
    elsewhere = [r for r in rows if r["sessionId"] == sid and r["pid"] != pid and data.pid_alive(r["pid"])]
    if elsewhere or any(r["sessionId"] != sid for r in here):
        return AMBIGUOUS
    states = {r["status"] or "" for r in here}
    return states.pop() if len(states) == 1 else ""


STATE_CHANGED = "the session state changed; pick again"


def state_problem(name, paths, pid, sid, expected_state=None):
    state = fresh_state(paths, pid, sid)
    if expected_state is not None and state != expected_state:
        return STATE_CHANGED
    if state is None:
        return "%s is no longer registered as running" % name
    if state is AMBIGUOUS:
        return "cannot tell which session is in %s's terminal: the registry lists more than one" % name
    if not state:
        return "cannot tell whether %s is at a prompt: its status is unknown; check its tab" % name
    if state in data.NEEDS_STATES:
        return "%s is at a prompt; answer it in its tab" % name
    if state not in SAFE_STATES:
        return "cannot tell whether %s is at a prompt (state %s); check its tab" % (name, data.clean(state)[:20])
    return None


def parked_terminal_problem(name, paths, pid, sid, terminal_pid, job_id):
    """Refuse a parked send unless the live registry still joins this job to this terminal owner."""
    rows = data.read_registry(paths["sessions"])
    job = [r for r in rows if r["pid"] == pid and r["sessionId"] == sid
           and r["kind"] in ("bg", "background") and r.get("jobId") == job_id]
    live_jobs = [r for r in rows if r.get("jobId") == job_id and r["kind"] in ("bg", "background")
                 and data.pid_alive(r["pid"])]
    holders = [r for r in rows if r.get("parkedJobId") == job_id and data.pid_alive(r["pid"])
               and r["kind"] == "interactive"]
    on_terminal = [r for r in rows if r["pid"] == terminal_pid]
    if (len(job) != 1 or len(live_jobs) != 1 or len(holders) != 1 or holders[0]["pid"] != terminal_pid
            or not data.pid_alive(pid) or not data.pid_alive(terminal_pid)
            or any(r["sessionId"] != holders[0]["sessionId"] for r in on_terminal)):
        return "%s's parked job or terminal changed; pick again" % name
    return state_problem(name, paths, terminal_pid, holders[0]["sessionId"])


def deliver(name, pid, sid, tty, text, paths, *, expected_state=None, terminal_pid=None, job_id=None):
    """(ok, reason). Types text into the tab of session `sid`, then sends the return, each only while
    the registry says that session is process `pid` and its Claude Code terminal owner holds `tty`
    alone and is not at a prompt. A parked job also needs a live registry link to that owner. The prompt
    state is read last, just before each write. When the check between the two writes fails, the text
    stays typed in the box and the reason starts with TYPED.

    `sid` is required: a session that cannot be named by its ID is never typed into. `name` is only for
    the wording of a refusal. A picker can also require the registry state it showed before typing."""
    name = data.clean(name)
    problem = check_text(text)
    if problem:
        return False, problem
    if not isinstance(sid, str) or not sid or not isinstance(pid, int) or isinstance(pid, bool):
        return False, "cannot tell which session this is"
    if not iterm.valid_tty(tty):
        return False, "not a terminal device"
    owner = terminal_pid if terminal_pid is not None else pid

    def check(state=None):
        return ((parked_terminal_problem(name, paths, pid, sid, owner, job_id)
                 if terminal_pid is not None else None)
                or terminal_problem(name, owner, tty) or state_problem(name, paths, pid, sid, state))

    problem = check(expected_state)
    if problem:
        return False, problem
    ok, reason = iterm.type_into_tty(tty, text)
    if not ok:
        if reason == iterm.TIMED_OUT:
            # The text may have landed before the stall; another Enter would type it a second time.
            return False, "%s: %s; check its tab" % (TYPED, reason)
        return False, reason
    time.sleep(SETTLE_S)
    problem = check()
    if not problem:
        ok, reason = iterm.submit_tty(tty)
        if ok:
            return True, ""
        problem = reason
    return False, "%s: %s; check its tab" % (TYPED, problem)
