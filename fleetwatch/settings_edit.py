"""The options the board's Settings tab may change, and a targeted settings.toml editor for them.

The editor changes one key and nothing else. It needs only the standard library: tomllib reads TOML but
never writes it, so the edit is made on the text itself, which keeps every comment, blank line and key
order. Each edit is checked by parsing the result again before anything is written: every other key and
value must be unchanged and the target key must hold exactly the new value, else nothing is written.
"""
import math
import os
import secrets
import tomllib
from dataclasses import dataclass
from typing import Any, Callable

from . import send, settings


class SettingsError(Exception):
    """An edit that was refused; the message says why, and nothing was written."""


@dataclass(frozen=True)
class Option:
    section: str
    key: str
    label: str
    description: str
    default: Any
    validator: Callable[[Any], Any]     # None when a value may be saved, else the reason it may not
    type: type = str
    preview: Callable[..., tuple] = None   # () -> (what the setting does now, a warning or None)
    preview_note: str = ""
    preview_names: bool = False         # the preview takes the session names on the board
    normalize: Callable[[Any], Any] = None   # the one spelling saved and compared: start_tab's lower case
    default_text: str = None            # how the default reads when its value is empty, such as "none"
    unset_text: str = "default"         # what the tab shows while the key is unset

    @property
    def name(self):
        return "[%s] %s" % (self.section, self.key)

    def check(self, value):
        """None when value may be saved, else the reason it may not."""
        if isinstance(self.type, tuple):       # more than one type may be saved: the validator decides
            return self.validator(value)
        if self.type is int and isinstance(value, bool) or not isinstance(value, self.type):
            return "is not text" if self.type is str else "is not a %s" % {
                int: "whole number", list: "list"}.get(self.type, self.type.__name__)
        if self.type is list and not settings.all_text(value):
            return "list entries must be text"
        return self.validator(value)

    def canon(self, value):
        """value as it is saved and compared: text trimmed, a list's words trimmed, then `normalize`."""
        if isinstance(value, str):
            value = value.strip()
        elif isinstance(value, list):
            value = [w.strip() if isinstance(w, str) else w for w in value]
        return self.normalize(value) if self.normalize and self.check(value) is None else value

    def parse(self, text):
        """(value, None) for the box's text, or (None, the reason it is not a value). A list takes one entry
        per line, blank lines ignored."""
        if self.type is int:
            try:
                return int(text.strip()), None
            except ValueError:
                return None, "is not a whole number"
        if self.type is list:
            return [w.strip() for w in text.split("\n") if w.strip()], None
        if isinstance(self.type, tuple):
            try:
                return int(text.strip()), None
            except ValueError:
                return self.canon(text), None
        return self.canon(text), None

    def problem(self, text):
        """The reason the box's text may not be saved, else None."""
        value, reason = self.parse(text)
        return reason or self.check(value)

    def text(self, value):
        """value as the box holds it: a list one entry per line."""
        return "\n".join(map(str, value)) if isinstance(value, list) else str(value)

    def shown(self, value):
        """value as the tab shows it."""
        if isinstance(value, list):
            return ", ".join(map(str, value)) if value else (self.default_text or "none")
        return str(value)

    def differs(self, value):
        """Whether a set value, once read the way the board reads it, is not the default."""
        return self.canon(value) != self.canon(self.default)


# The options the Settings tab lists and may write, in the order it lists them. An option joins only with
# a type and a validator that refuses every value the code that reads it would refuse.
#
# Constraint: nothing that names a path, a trust or protected group, a routing rule, a program fleetwatch
# runs, or anything else that widens what fleetwatch reads, writes, runs or shares is ever editable here.
# Those stay file-only (FILE_ONLY lists their sections), because a board keypress is too easy to make by
# mistake for a change that loosens a guard, and the board must not be a way around reading the file.
OPTIONS = (
    Option("jump", "review_message", "Review message (Ctrl-T)",
           "what Ctrl-T types into a session's prompt before jumping to it; one line",
           send.DEFAULT_REVIEW_MESSAGE, send.check_text, preview=send.review_message,
           preview_note="Ctrl-T types this into the session's prompt, then presses Return:"),
    Option("board", "start_tab", "Opening tab",
           "the tab the board opens on: %s; read when the board starts" % ", ".join(settings.BOARD_TABS),
           settings.DEFAULT_START_TAB, settings.check_start_tab, normalize=lambda v: v.casefold()),
    Option("board", "interval", "Refresh interval (seconds)",
           "seconds between refreshes, %d to %d; the --interval flag overrides it"
           % (settings.MIN_BOARD_INTERVAL_S, settings.MAX_BOARD_INTERVAL_S),
           settings.DEFAULT_BOARD_INTERVAL_S, settings.check_interval, type=int),
    Option("board", "horizon_days", "To-do look-ahead (days)",
           "Your to-dos hides dated to-dos due more than this many days out, %d to %d, or all; overdue, "
           "due-today and undated items always show; read on every refresh"
           % (settings.MIN_LOOK_AHEAD_DAYS, settings.MAX_LOOK_AHEAD_DAYS),
           settings.ALL_DAYS, settings.check_look_ahead, type=(int, str), unset_text="all",
           normalize=lambda v: v.casefold() if isinstance(v, str) else v),
    Option("board", "name_suffixes", "Name suffixes",
           "words hidden at the end of session names on Your to-dos and in --once timelines; "
           "display only; one word per line",
           [], settings.check_name_suffixes, type=list, preview_names=True,
           preview_note="How session names look on Your to-dos and in --once timelines with the saved words:"),
)
FILE_ONLY = frozenset({"paths", "groups", "routing", "send", "archive", "bulletin", "scanner", "docs",
                       "tagger", "transcripts", "iterm"})


def option(section, key):
    return next(o for o in OPTIONS if o.section == section and o.key == key)


def _path(path):
    return path or settings.settings_path()


def read(path=None):
    """(parsed dict, None) for a readable file, ({}, None) for a missing one, (None, reason) when the file
    is there but cannot be read or does not parse."""
    try:
        with open(_path(path), "rb") as fh:
            raw = fh.read()
    except FileNotFoundError:
        return {}, None
    except OSError as exc:
        return None, "cannot be read (%s)" % (exc.strerror or type(exc).__name__)
    try:
        return _parse(_decode(raw)), None
    except SettingsError as exc:
        return None, str(exc)


def current(opt, raw):
    """(value, problem) of an option in a parsed file: (None, None) when it is unset; problem is the reason
    a set value is not used, in which case the default applies."""
    table = raw.get(opt.section) if isinstance(raw, dict) else None
    if not isinstance(table, dict) or opt.key not in table:
        return None, None
    value = table[opt.key]
    return value, opt.check(value.strip() if isinstance(value, str) else value)


def changed(opt, raw):
    """Whether the file sets the option to a usable value other than its default; an unset key, an unusable
    value (the default applies) and a value equal to the default are not changes."""
    value, problem = current(opt, raw)
    return value is not None and problem is None and opt.differs(value)


def set_options(raw):
    """The options whose key the file holds, usable or not, in the tab's order."""
    return [o for o in OPTIONS if current(o, raw)[0] is not None]


def set_value(opt, value, path=None):
    """Write `value` to the option's key. True when the file changed. Raises SettingsError, writing
    nothing, when the value is not valid or the file cannot be edited safely."""
    value = opt.canon(value)
    reason = opt.check(value)
    if reason:
        raise SettingsError("not saved: %s" % reason)
    return _rewrite(_path(path), lambda text: edit_text(text, opt.section, opt.key, value))


def reset(opt, path=None):
    """Remove the option's key so its default applies. True when the file changed."""
    return _rewrite(_path(path), lambda text: edit_text(text, opt.section, opt.key, REMOVE))


def reset_all(path=None):
    """Remove every key the tab manages, in one write; every other line stays as it is. Returns
    (the options removed, the options left because an inline table holds them). Raises SettingsError,
    writing nothing, when any removal is refused."""
    done, left = [], []

    def edit(text):
        done.clear()
        left.clear()
        for opt in OPTIONS:
            if _inline(text, opt):
                if opt.key in _parse(text)[opt.section]:
                    left.append(opt)
                continue
            new = edit_text(text, opt.section, opt.key, REMOVE)
            if new != text:
                done.append(opt)
            text = new
        return text
    _rewrite(_path(path), edit)
    return list(done), list(left)


# ---- the text edit

REMOVE = object()
_BARE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")
_ESCAPES = {"\b": "\\b", "\t": "\\t", "\n": "\\n", "\f": "\\f", "\r": "\\r", '"': '\\"', "\\": "\\\\"}


def toml_string(value):
    """value as a TOML basic string. Control characters, DEL and the Unicode line and paragraph separators
    are escaped; other characters are written as themselves (the file is UTF-8)."""
    out = []
    for c in value:
        if c in _ESCAPES:
            out.append(_ESCAPES[c])
        elif ord(c) < 0x20 or ord(c) == 0x7F or c in "  ":
            out.append("\\u%04X" % ord(c))
        else:
            out.append(c)
    return '"%s"' % "".join(out)


def toml_value(value):
    """value as TOML: a string, a whole number or a list of those."""
    if isinstance(value, list):
        return "[%s]" % ", ".join(toml_value(v) for v in value)
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return toml_string(value)


def _toml_key(name):
    return name if name and set(name) <= _BARE else toml_string(name)


def _decode(raw):
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise SettingsError("settings.toml is not UTF-8 text, so it does not parse") from None


def _parse(text):
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise SettingsError("settings.toml does not parse: %s" % exc) from None


def inline_reason(key, table=None):
    """Why an inline table blocks an edit. `table` names the section when the key is not in it yet: the
    table is what is inline then, and the key is not set anywhere."""
    if table is not None:
        return "the [%s] table is inline; edit settings.toml by hand" % table
    return "%s is set inside an inline table; edit settings.toml by hand" % key


def inline_status(key, table=None):
    """inline_reason for the board's one-line status, short enough that "Nothing changed" shows at 80
    columns for the longest key."""
    if table is not None:
        return "the [%s] table is inline; edit it by hand. Nothing changed." % table
    return "%s is in an inline table; edit it by hand. Nothing changed." % key


def held_inline(text, section, key):
    """Whether `section.key` lives inside an inline table (`section = { key = ... }`), which this editor
    does not change: no line of its own holds the key. The text must parse."""
    stmts = _statements(text)
    if any(s.kind == "kv" and s.path == (section, key) for s in stmts):
        return False
    return (isinstance(_parse(text).get(section), dict)
            and any(s.kind == "kv" and s.path == (section,) for s in stmts))


def _inline(text, opt):
    try:
        return held_inline(text, opt.section, opt.key)
    except (IndexError, ValueError):
        return False        # a form the structure reader does not know: edit_text refuses it below


def inline_options(path=None):
    """The (section, key) of every option held inside an inline table in settings.toml; empty when the file
    is missing or unreadable (read() reports that)."""
    try:
        with open(_path(path), "rb") as fh:
            text = _decode(fh.read())
        _parse(text)
        return {(o.section, o.key) for o in OPTIONS if held_inline(text, o.section, o.key)}
    except (OSError, SettingsError, IndexError, ValueError):
        return set()


def edit_text(text, section, key, value):
    """The text with `section.key` set to value (or removed, for REMOVE), else SettingsError. The text
    must parse, and the result must parse to the same settings with only that key changed. A key held
    inside an inline table is refused for every edit."""
    old = _parse(text)
    try:
        inline = held_inline(text, section, key)
    except (IndexError, ValueError):
        inline = False      # a form the structure reader does not know: _splice refuses it below
    if inline:
        table = old.get(section)
        raise SettingsError(inline_reason(key, None if isinstance(table, dict) and key in table else section))
    try:
        new = _splice(text, section, key, value)
    except (IndexError, ValueError) as exc:     # a form the structure reader does not know: never guess
        raise SettingsError("settings.toml has a form this editor does not change (%s); edit it by hand"
                            % type(exc).__name__) from None
    if new != text:
        _verify(old, new, section, key, value)
    return new


def _splice(text, section, key, value):
    stmts = _statements(text)
    nl = "\r\n" if "\r\n" in text else "\n"
    hit = next((s for s in stmts if s.kind == "kv" and s.path == (section, key)), None)
    if value is REMOVE:
        return text if hit is None else text[:hit.start] + text[hit.end:]
    if hit is not None:
        if _holds_comment(text[hit.vstart:hit.vend]):
            raise SettingsError("%s holds comments inside its value, which an edit would lose; edit "
                                "settings.toml by hand" % key)
        return text[:hit.vstart] + toml_value(value) + text[hit.vend:]
    line = "%s = %s%s" % (_toml_key(key), toml_value(value), nl)
    at = next((i for i, s in enumerate(stmts) if s.kind == "table" and s.path == (section,)), None)
    if at is not None:
        # The end of the table: after its last key, so the comments that lead the next table stay with it.
        # A table with no keys yet takes the key under the comment lines that run on from its header.
        last, keys = stmts[at], False
        for s in stmts[at + 1:]:
            if s.kind in ("table", "array"):
                break
            if s.kind == "kv":
                last, keys = s, True
            elif not keys and last.end == s.start and text[s.start:s.end].lstrip(" \t").startswith("#"):
                last = s
        end = last.end
        lead = nl if end and text[end - 1] != "\n" else ""
        return text[:end] + lead + line + text[end:]
    body = text if not text or text.endswith("\n") else text + nl
    gap = nl if body.strip() else ""
    return body + gap + "[%s]%s" % (_toml_key(section), nl) + line


def _holds_comment(value_text):
    """Whether a value's text has a comment inside it (an array that spans lines)."""
    i = 0
    while i < len(value_text):
        c = value_text[i]
        if c in "\"'":
            i = _string_end(value_text, i)
            continue
        if c == "#":
            return True
        i += 1
    return False


def _verify(old, new_text, section, key, value):
    try:
        new = tomllib.loads(new_text)
    except tomllib.TOMLDecodeError as exc:
        raise SettingsError("settings.toml sets [%s] in a form this editor does not change (%s); edit it by "
                            "hand" % (section, exc)) from None
    if not _same(_without(old, section, key), _without(new, section, key)):
        raise SettingsError("the edit would change other settings, so nothing was written; edit it by hand")
    table = new.get(section)
    has = isinstance(table, dict) and key in table
    if value is REMOVE:
        ok = not has
    else:
        ok = has and type(table[key]) is type(value) and table[key] == value
    if not ok:
        raise SettingsError("the edit did not land on [%s] %s, so nothing was written; edit it by hand"
                            % (section, key))


def _without(raw, section, key):
    out = dict(raw)
    table = out.get(section)
    if isinstance(table, dict):
        table = {k: v for k, v in table.items() if k != key}
        if table:
            out[section] = table
        else:
            del out[section]
    return out


def _same(a, b):
    """Equal values of the same types: 1 and true differ, and NaN equals NaN."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    if isinstance(a, float) and math.isnan(a):
        return math.isnan(b)
    return a == b


# ---- reading the text's structure

@dataclass
class _Stmt:
    kind: str            # "kv", "table", "array" (an array-of-tables header) or "trivia" (blank or comment)
    start: int           # first character of its first line
    end: int             # just past the newline that ends it
    path: tuple = None   # kv: table path + key path (None inside an array of tables); headers: the table
    vstart: int = 0      # kv: the value's span
    vend: int = 0


def _statements(text):
    """The statements of a valid TOML text, each spanning whole lines. Strings, multi-line strings and
    arrays that cross lines are read as one statement, so text inside them is never taken for a header
    or a key. The text must already have parsed: this reads its structure and does not validate it."""
    out, i, n, table = [], 0, len(text), ()
    while i < n:
        j = _skip_blank(text, i)
        c = text[j] if j < n else "\n"
        if c in "\r\n#":
            end = _line_end(text, j)
            out.append(_Stmt("trivia", i, end))
        elif c == "[":
            close = _header_close(text, j)
            path, array = _header_path(text[j:close])
            table = None if array else path
            end = _line_end(text, close)
            out.append(_Stmt("array" if array else "table", i, end, path))
        else:
            eq = _key_close(text, j)
            keys = _key_path(text[j:eq])
            vstart = _skip_blank(text, eq + 1)
            vend = _value_end(text, vstart)
            end = _line_end(text, vend)
            out.append(_Stmt("kv", i, end, None if table is None else table + keys, vstart, vend))
        i = end
    return out


def _skip_blank(text, i):
    while i < len(text) and text[i] in " \t":
        i += 1
    return i


def _line_end(text, i):
    """Just past the next newline (what is left of the line is blank or a comment), or the end."""
    k = text.find("\n", i)
    return len(text) if k < 0 else k + 1


def _walk(parsed):
    """The key path a one-statement document defines, and what is at its end."""
    path, node = [], parsed
    while isinstance(node, dict) and len(node) == 1:
        (k, node), = node.items()
        path.append(k)
    return tuple(path), node


def _header_close(text, j):
    array = text.startswith("[[", j)
    k = j + (2 if array else 1)
    while text[k] != "]":
        k = _string_end(text, k) if text[k] in "\"'" else k + 1
    return k + (2 if array else 1)


def _header_path(header):
    path, node = _walk(tomllib.loads(header + "\n"))
    return path, isinstance(node, list)


def _key_close(text, j):
    k = j
    while text[k] != "=":
        k = _string_end(text, k) if text[k] in "\"'" else k + 1
    return k


def _key_path(keys):
    return _walk(tomllib.loads(keys + "= 0\n"))[0]


def _string_end(text, k):
    """Just past the string that starts at k: basic, literal, or either multi-line form."""
    q = text[k]
    if text.startswith(q * 3, k):
        m = k + 3
        while True:
            if q == '"' and text[m] == "\\":
                m += 2
            elif text[m] == q:
                run = 1
                while m + run < len(text) and text[m + run] == q:
                    run += 1
                if run >= 3:
                    return m + run      # up to two quotes just inside the delimiter belong to the string
                m += run
            else:
                m += 1
    m = k + 1
    while text[m] != q:
        m += 2 if q == '"' and text[m] == "\\" else 1
    return m + 1


def _value_end(text, k):
    c = text[k]
    if c in "\"'":
        return _string_end(text, k)
    if c in "[{":
        depth, m = 0, k
        while True:
            c = text[m]
            if c in "\"'":
                m = _string_end(text, m)
                continue
            if c == "#":
                m = _line_end(text, m)
                continue
            if c in "[{":
                depth += 1
            elif c in "]}":
                depth -= 1
                if depth == 0:
                    return m + 1
            m += 1
    m = k        # a number, a boolean or a date and time, which may hold a space but never a #
    while m < len(text) and text[m] not in "#\r\n":
        m += 1
    while m > k and text[m - 1] in " \t":
        m -= 1
    return m


# ---- writing

def _rewrite(path, edit):
    real = os.path.realpath(path)        # a symlinked settings.toml is edited where it lives
    try:
        with open(real, "rb") as fh:
            before = fh.read()
        mode = os.stat(real).st_mode & 0o7777
    except FileNotFoundError:
        before, mode = None, None
    except OSError as exc:
        raise SettingsError("settings.toml cannot be read (%s)" % (exc.strerror or type(exc).__name__)) from None
    text = _decode(before or b"")
    new = edit(text)
    if new == text:
        return False
    write_atomic(real, new.encode("utf-8"), mode, before)
    return True


def _read_now(path):
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except FileNotFoundError:
        return None


def write_atomic(path, data, mode=None, expect=None):
    """Write data to path through a temporary file in the same folder, synced, then renamed over it. A new
    file gets the mode the umask gives; an existing file keeps its mode. When the file no longer holds
    `expect` (None: no file) just before the rename, someone else saved it meanwhile: nothing is written."""
    folder = os.path.dirname(path) or "."
    try:
        os.makedirs(folder, exist_ok=True)
        tmp = os.path.join(folder, ".%s.%s.tmp" % (os.path.basename(path), secrets.token_hex(4)))
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    except OSError as exc:
        raise SettingsError("could not write settings.toml (%s)" % (exc.strerror or type(exc).__name__)) from None
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            if mode is not None:
                os.fchmod(fh.fileno(), mode)
            os.fsync(fh.fileno())
        if _read_now(path) != expect:
            raise SettingsError("settings.toml changed while it was being saved; nothing was written, try again")
        os.replace(tmp, path)
    except BaseException as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        if isinstance(exc, OSError):
            raise SettingsError("could not write settings.toml (%s)" % (exc.strerror or type(exc).__name__)) from None
        raise
    try:
        dfd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass
