"""Run person-registered persona modules and compare their committed snapshots."""
import argparse
import contextlib
import fcntl
import grp
import hashlib
import json
import os
import pwd
import re
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone

from . import runner, settings

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
ITEM = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/#@+=-]{0,119}\Z")
ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]{0,63}\Z")
DIGEST = re.compile(r"[0-9a-f]{16}\Z")
STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\Z")
TERMINAL_ESCAPE = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)"
    r"|(?:\x1b[P^_X]|[\x90\x98\x9e\x9f])[^\x1b\x9c]*(?:\x1b\\|\x9c)"
    r"|\x1b[ -/]*[0-~]"
)
CHECK_RECORD = "last-check.json"
CHECK_FAILURE_LIMIT = 33
CHECK_REASON_LIMIT = 120
CHECK_FUTURE_S = 5 * 60
LINE_LIMIT = 500
DEFAULT_PATH = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]
REFUSED = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "IFS", "ENV", "BASH_ENV", "CDPATH"}
PROCESSES = set()
PROCESS_LOCK = threading.Lock()


class PersonaError(Exception):
    pass


class _StatePathError(PersonaError):
    pass


@dataclass(frozen=True)
class _PathProblem:
    path: str
    cause: str
    remedy: str

    def __str__(self):
        return f"{self.path}: {self.cause}; {self.remedy}"


class _ConfigPathError(PersonaError):
    def __init__(self, message, path, cause):
        super().__init__(message)
        self.path = path
        self.cause = cause


def clean(value):
    """Make an untrusted field safe on one physical terminal line."""
    s = "".join(" " if unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} else c for c in str(value))
    return " ".join(s.split())


def _health_reason(value):
    return clean(TERMINAL_ESCAPE.sub("", str(value)))[:CHECK_REASON_LIMIT].rstrip()


def _board_path_reason(path, cause):
    cause = _health_reason(cause)
    path = clean(TERMINAL_ESCAPE.sub("", path))
    tail = "/".join(path.rsplit("/", 2)[-2:])
    if tail != path:
        tail = "…/" + tail
    room = 60 - len(cause) - len(" ()")
    if room < 2:
        return cause[:60].rstrip()
    if len(tail) > room:
        tail = "…" + tail[-(room - 1):]
    return f"{cause} ({tail})"


def emit(out, verb, module, *fields):
    print(" ".join([verb, clean(module)] + [clean(x) for x in fields])[:LINE_LIMIT].rstrip(), file=out)


def fail(out, kind, message, limit=None):
    reason = clean(message)
    emit(out, "FAIL", kind, "(" + (reason[:limit] if limit is not None else reason) + ")")
    return 2


def trust_problem(path, is_module=False):
    """Return the first path trust problem, or None."""
    problem = _path_trust_problem(path, is_module)
    return str(problem) if problem else None


def _path_trust_problem(path, is_module=False):
    try:
        resolved = os.path.realpath(path)
        if resolved != path:
            return _PathProblem(path, "symbolic link or noncanonical path", f"use {resolved}")
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            return _PathProblem(path, "not a regular file", "use a regular file")
        if st.st_uid not in (os.geteuid(), 0):
            return _PathProblem(path, "wrong owner", "use your own or root-owned file")
        if st.st_mode & 0o022:
            return _PathProblem(path, "group or world writable", "remove write permission")
        if is_module and not st.st_mode & stat.S_IXUSR:
            return _PathProblem(path, "not executable by owner", "add owner execute permission")
        parent = os.path.dirname(path)
        while True:
            st = os.lstat(parent)
            if not stat.S_ISDIR(st.st_mode):
                return _PathProblem(parent, "not a directory", "use a directory")
            if st.st_uid not in (os.geteuid(), 0):
                return _PathProblem(parent, "wrong owner", "use your own or root-owned directory")
            if st.st_mode & 0o022 and not (st.st_mode & stat.S_ISVTX and st.st_mode & stat.S_IWOTH):
                return _PathProblem(parent, "group or world writable", "remove write permission")
            if parent == "/":
                break
            parent = os.path.dirname(parent)
    except OSError as exc:
        return _PathProblem(path, exc.strerror, "check the path")
    return None


def _timeout(value, what):
    if type(value) is not int or not 1 <= value <= 600:
        raise PersonaError(f"{what} must be an integer from 1 to 600")
    return value


def _strings(value, what, limit, size):
    if not isinstance(value, list) or len(value) > limit or any(not isinstance(x, str) or len(x) > size or "\0" in x for x in value):
        raise PersonaError(f"{what} must be a list of at most {limit} strings of at most {size} characters")
    return value


def _expand_home(path):
    if path == "~" or path.startswith("~/"):
        try:
            home = pwd.getpwuid(os.getuid()).pw_dir
        except KeyError:
            raise PersonaError("user has no password database entry") from None
        return home + path[1:]
    return path


def load_config(name):
    if not NAME.fullmatch(name):
        raise PersonaError("invalid persona name")
    path = os.path.join(settings.config_dir(), "persona", name + ".toml")
    if not os.path.lexists(path):
        raise _ConfigPathError(f"no persona config at {path}", path, "no persona config")
    problem = _path_trust_problem(path)
    if problem:
        raise _ConfigPathError(f"trust config {problem}", problem.path, problem.cause)
    try:
        with open(path, "rb") as fh:
            content = fh.read(65537)
        if len(content) > 65536:
            raise PersonaError("config file exceeds 64 KiB")
        raw = tomllib.loads(content.decode("utf-8"))
    except OSError as exc:
        raise _ConfigPathError(str(exc), path, exc.strerror or str(exc)) from None
    except (ValueError, RecursionError) as exc:
        raise PersonaError(str(exc)) from None
    if set(raw) - {"timeout_s", "path", "module"}:
        raise PersonaError("unknown top-level key: " + ", ".join(sorted(set(raw) - {"timeout_s", "path", "module"})))
    timeout = _timeout(raw.get("timeout_s", 60), "timeout_s")
    paths = [_expand_home(x) for x in _strings(raw.get("path", DEFAULT_PATH), "path", 256, 4096)]
    if any(not x or not os.path.isabs(x) or os.pathsep in x or "~" in x or "$" in x for x in paths):
        raise PersonaError("path entries must be absolute literal directories")
    modules = raw.get("module")
    if not isinstance(modules, list) or not 1 <= len(modules) <= 32:
        raise PersonaError("module must have 1 to 32 entries")
    seen = set()
    normalized = []
    for mod in modules:
        if not isinstance(mod, dict) or set(mod) - {"id", "path", "args", "timeout_s", "report_gone", "env_pass"}:
            raise PersonaError("unknown module key or invalid module")
        ident = mod.get("id")
        if not isinstance(ident, str) or not NAME.fullmatch(ident) or ident.casefold() in seen:
            raise PersonaError("invalid or duplicate module id")
        seen.add(ident.casefold())
        target = mod.get("path")
        if isinstance(target, str):
            target = _expand_home(target)
        if not isinstance(target, str) or "\0" in target or not os.path.isabs(target) or "~" in target or "$" in target:
            raise PersonaError(f"{ident}: path must be absolute and literal")
        args = _strings(mod.get("args", []), "args", 32, 1024)
        env_pass = _strings(mod.get("env_pass", []), "env_pass", 256, 64)
        for key in env_pass:
            if not ENV_NAME.fullmatch(key) or key in REFUSED or key.startswith(("LD_", "DYLD_", "PYTHON", "FLEETWATCH_")):
                raise PersonaError(f"{ident}: refused env_pass name {key}")
        gone = mod.get("report_gone", True)
        if type(gone) is not bool:
            raise PersonaError(f"{ident}: report_gone must be boolean")
        normalized.append({"id": ident, "path": target, "args": args, "env_pass": env_pass,
                           "timeout_s": _timeout(mod.get("timeout_s", timeout), "timeout_s"), "report_gone": gone})
    return {"name": name, "config_path": path, "path": paths, "modules": normalized}


def _trust_all(cfg):
    if os.geteuid() == 0:
        return None, "refusing to run modules as root"
    for mod in cfg["modules"]:
        problem = _path_trust_problem(mod["path"], True)
        if problem:
            return mod["id"], problem
    return None


def _state_dir(name):
    return os.path.abspath(os.path.join(settings.state_dir(), "persona", name))


def _state_writable_by_others(st, ancestor):
    mode = st.st_mode
    if not ancestor:
        return bool(mode & (stat.S_IWGRP | stat.S_IWOTH))
    if mode & stat.S_IWOTH and not mode & stat.S_ISVTX:
        return True
    if not mode & stat.S_IWGRP or mode & stat.S_IWOTH:
        return False
    try:
        user = pwd.getpwuid(os.geteuid())
        group = grp.getgrgid(st.st_gid)
        members = set(group.gr_mem)
        members.update(pw.pw_name for pw in pwd.getpwall() if pw.pw_gid == st.st_gid)
        if user.pw_gid == st.st_gid:
            members.add(user.pw_name)
    except (KeyError, OSError):
        return True
    return bool(members - {user.pw_name}) or not (members or group.gr_name == user.pw_name)


def _check_state_entry(path, st, *, directory=False, ancestor=False):
    if stat.S_ISLNK(st.st_mode):
        cause = "symbolic link"
    elif directory and not stat.S_ISDIR(st.st_mode):
        cause = "not a directory"
    elif not directory and not stat.S_ISREG(st.st_mode):
        cause = "not a regular file"
    elif st.st_uid != os.geteuid() and not (ancestor and st.st_uid == 0):
        cause = "wrong owner"
    elif _state_writable_by_others(st, ancestor):
        cause = "group or world writable"
    else:
        return
    raise _StatePathError(f"{cause}: persona state path {path}")


def _state_directory(path, create=False):
    root = os.path.abspath(settings.state_dir())

    def check(folder):
        parent = os.path.dirname(folder)
        if parent != folder:
            check(parent)
        try:
            st = os.lstat(folder)
        except FileNotFoundError:
            if not create:
                raise
            with contextlib.suppress(FileExistsError):
                os.mkdir(folder, 0o700)
            st = os.lstat(folder)
        managed = folder == root or folder.startswith(root + os.sep)
        if not managed and stat.S_ISLNK(st.st_mode) and st.st_uid in (os.geteuid(), 0):
            # Check the resolved ancestors too, since the link can lead outside the original tree.
            check(os.path.realpath(folder, strict=True))
        else:
            _check_state_entry(folder, st, directory=True, ancestor=not managed)

    check(os.path.abspath(path))


def _mkdir(path):
    _state_directory(path, create=True)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _check_state_entry(path, os.fstat(fd), directory=True)
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def _state_path(folder, mod, kind):
    return os.path.join(folder, mod["id"] + "." + kind + ".json")


def _check_state_file(path):
    _state_directory(os.path.dirname(path))
    with contextlib.suppress(FileNotFoundError):
        _check_state_entry(path, os.lstat(path))


def _atomic(path, value):
    _check_state_file(path)
    fd, temp = tempfile.mkstemp(prefix=".persona-", dir=os.path.dirname(path))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(value, fh, separators=(",", ":"))
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def _read_state_json(path, limit=None):
    def open_regular(path, flags):
        return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    _check_state_file(path)
    with open(path, "rb", opener=open_regular) as fh:
        _check_state_entry(path, os.fstat(fh.fileno()))
        content = fh.read() if limit is None else fh.read(limit + 1)
    if limit is not None and len(content) > limit:
        raise ValueError("state file exceeds size limit")
    return json.loads(content.decode("utf-8"))


def _load(path, pending=False, *, limit=None):
    try:
        value = _read_state_json(path, limit)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, UnicodeError, RecursionError) as exc:
        raise PersonaError(f"unreadable; move {path} aside ({exc})") from None
    keys = {"v", "checked_at", "items"} | ({"mark"} if pending else set())
    if (not isinstance(value, dict) or set(value) - keys or set(value) < {"v", "checked_at", "items"}
            or type(value["v"]) is not int or value["v"] != 1 or not isinstance(value["checked_at"], str)
            or not STAMP.fullmatch(value["checked_at"]) or not isinstance(value["items"], dict)
            or len(value["items"]) > 500 or any(not isinstance(k, str) or not ITEM.fullmatch(k)
            or not isinstance(v, str) or not DIGEST.fullmatch(v) for k, v in value["items"].items())
            or ("mark" in value and (not pending or not isinstance(value["mark"], str) or not 1 <= len(value["mark"]) <= 512
                or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value["mark"])))):
        raise PersonaError(f"unreadable; move {path} aside")
    return value


def _record_check(folder, result, failures=()):
    value = {
        "v": 1,
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "result": result,
        "failed": [{"module": ident, "reason": _health_reason(reason)}
                   for ident, reason in failures[:CHECK_FAILURE_LIMIT]],
    }
    with contextlib.suppress(OSError):
        _atomic(os.path.join(folder, CHECK_RECORD), value)


def _read_check(folder):
    value = _read_state_json(os.path.join(folder, CHECK_RECORD), 64 * 1024)
    if (not isinstance(value, dict) or set(value) != {"v", "at", "result", "failed"}
            or type(value["v"]) is not int or value["v"] != 1
            or not isinstance(value["at"], str) or not STAMP.fullmatch(value["at"])
            or value["result"] not in ("quiet", "changes", "failed")
            or not isinstance(value["failed"], list) or len(value["failed"]) > CHECK_FAILURE_LIMIT
            or bool(value["failed"]) != (value["result"] == "failed")):
        raise ValueError("invalid check record")
    failed = []
    for entry in value["failed"]:
        if (not isinstance(entry, dict) or set(entry) != {"module", "reason"}
                or not isinstance(entry["module"], str) or not NAME.fullmatch(entry["module"])
                or not isinstance(entry["reason"], str) or len(entry["reason"]) > CHECK_REASON_LIMIT):
            raise ValueError("invalid check failure")
        failed.append((clean(entry["module"]), _health_reason(entry["reason"])))
    return datetime.fromisoformat(value["at"]).timestamp(), failed


def _newest_baseline(folder, modules, latest):
    stamps = []
    future = False
    for mod in modules:
        try:
            # The biggest baseline written by _atomic has 500 ASCII IDs of up to 120 characters.
            base = _load(_state_path(folder, mod, "baseline"), limit=128 * 1024)
            if base is not None:
                checked = datetime.fromisoformat(base["checked_at"]).timestamp()
                if checked <= latest:
                    stamps.append(checked)
                else:
                    future = True
        except (PersonaError, OSError, ValueError, OverflowError, RecursionError):
            continue
    return max(stamps, default=None), future


def _config_names():
    folder = os.path.join(settings.config_dir(), "persona")
    return sorted(x[:-5] for x in os.listdir(folder) if x.endswith(".toml") and NAME.fullmatch(x[:-5]))


def board_health(now):
    """Read persona health without running modules. Timestamps are absolute epoch seconds."""
    try:
        names = _config_names()
    except (OSError, ValueError, RecursionError):
        return {}
    health = {}
    latest = now + CHECK_FUTURE_S
    for name in names:
        modules = None
        problem = None
        try:
            cfg = load_config(name)
            modules = cfg["modules"]
            refusal = _trust_all(cfg)
            if refusal:
                _, reason = refusal
                problem = (_board_path_reason(reason.path, reason.cause) if isinstance(reason, _PathProblem)
                           else _health_reason(reason))
        except _ConfigPathError as exc:
            problem = _board_path_reason(exc.path, exc.cause)
        except (PersonaError, OSError, ValueError, RecursionError) as exc:
            problem = _health_reason(exc)
        checked, source, failed, bad_record = None, None, [], False
        folder = None
        try:
            folder = _state_dir(name)
            at, failures = _read_check(folder)
            if at > latest:
                bad_record = True
            else:
                checked, failed, source = at, failures, "record"
        except FileNotFoundError:
            pass
        except (PersonaError, OSError, ValueError, OverflowError, RecursionError):
            bad_record = True
        if source is None and folder is not None and modules is not None:
            checked, future = _newest_baseline(folder, modules, latest)
            bad_record = bad_record or future
            if checked is not None:
                source = "baseline"
        health[name] = {"modules": len(modules) if modules is not None else None, "problem": problem,
                        "checked": checked, "source": source, "failed": failed, "bad_record": bad_record}
    return health


def _load_summaries(path, checked_at):
    # 500 summaries of 300 characters fit even when JSON escapes each character as a surrogate pair.
    limit = 2 * 1024 * 1024
    try:
        value = _read_state_json(path, limit)
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(value, dict) or value.get("checked_at") != checked_at:
        return {}
    items = value.get("items")
    if not isinstance(items, dict) or len(items) > 500:
        return {}
    for ident, item in items.items():
        if (not ITEM.fullmatch(ident) or not isinstance(item, dict) or set(item) != {"key", "summary"}
                or not isinstance(item["key"], str) or not DIGEST.fullmatch(item["key"])
                or not isinstance(item["summary"], str)
                or any(0xd800 <= ord(c) <= 0xdfff for c in item["summary"])):
            return {}
    return items


def _digest(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def build_env(cfg, mod, action, folder, since="", mark=None, read_ids=()):
    try:
        pw = pwd.getpwuid(os.geteuid())
    except KeyError:
        raise PersonaError("effective user has no password database entry") from None
    env = {"PATH": os.pathsep.join(cfg["path"]), "HOME": pw.pw_dir, "USER": pw.pw_name, "LOGNAME": pw.pw_name}
    for key in ("LANG", "LC_ALL", "LC_CTYPE", "TZ"):
        value = os.environ.get(key)
        if value is not None and len(value) <= 64 and all(32 <= ord(c) <= 126 for c in value):
            env[key] = value
    for key in mod["env_pass"]:
        if key in os.environ:
            env[key] = os.environ[key]
    env.update(FLEETWATCH_ACTION=action, FLEETWATCH_PERSONA=cfg["name"], FLEETWATCH_MODULE=mod["id"],
               FLEETWATCH_STATE_DIR=folder, FLEETWATCH_SINCE=since)
    if mark is not None:
        env["FLEETWATCH_MARK"] = mark
    if action == "ack":
        env["FLEETWATCH_READ"] = ",".join(read_ids)
    return env


def _stop_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + 2
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass
    remaining = deadline - time.monotonic()
    if remaining > 0:
        time.sleep(remaining)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _interrupt(signum, frame):
    with PROCESS_LOCK:
        procs = list(PROCESSES)
    for proc in procs:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    time.sleep(2)
    for proc in procs:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    raise SystemExit(128 + signum)


def run_module(cfg, mod, action, folder, since="", mark=None, read_ids=()):
    env = build_env(cfg, mod, action, folder, since, mark, read_ids)
    try:
        proc = runner.popen([mod["path"], *mod["args"]], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=folder,
                                env=env, start_new_session=True, close_fds=True)
    except (OSError, ValueError, UnicodeError) as exc:
        raise PersonaError(str(exc)) from None
    with PROCESS_LOCK:
        PROCESSES.add(proc)
    stdout, stderr = bytearray(), bytearray()
    selector = selectors.DefaultSelector()
    for pipe in (proc.stdout, proc.stderr):
        os.set_blocking(pipe.fileno(), False)
        selector.register(pipe, selectors.EVENT_READ)
    deadline = time.monotonic() + mod["timeout_s"]
    try:
        while selector.get_map() or proc.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _stop_group(proc)
                raise PersonaError(f"timed out after {mod['timeout_s']}s")
            for key, _ in selector.select(min(remaining, 0.1)):
                allowance = 1048577 - len(stdout) if key.fileobj is proc.stdout else 65536
                data = os.read(key.fileobj.fileno(), min(65536, allowance))
                if not data:
                    selector.unregister(key.fileobj)
                    key.fileobj.close()
                elif key.fileobj is proc.stdout:
                    if len(stdout) + len(data) > 1048576:
                        _stop_group(proc)
                        raise PersonaError("stdout exceeds 1 MiB")
                    stdout.extend(data)
                elif len(stderr) < 8192:
                    stderr.extend(data[:8192 - len(stderr)])
        code = proc.wait()
        if code:
            first = next((x for x in stderr.decode("utf-8", "replace").splitlines() if x.strip()), "")
            raise PersonaError(f"{'signal ' + str(-code) if code < 0 else 'exit ' + str(code)}: {_health_reason(first)}")
        return bytes(stdout)
    finally:
        selector.close()
        for pipe in (proc.stdout, proc.stderr):
            if not pipe.closed:
                pipe.close()
        with PROCESS_LOCK:
            PROCESSES.discard(proc)


def parse_output(data):
    try:
        lines = data.decode("utf-8").split("\n")
    except UnicodeDecodeError:
        raise PersonaError("invalid UTF-8") from None
    items, mark = [], None
    seen = set()
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except (ValueError, RecursionError):
            raise PersonaError(f"line {number}: invalid JSON") from None
        if not isinstance(value, dict):
            raise PersonaError(f"line {number}: not an object")
        if set(value) == {"mark"}:
            token = value["mark"]
            if isinstance(token, str) and any(0xd800 <= ord(c) <= 0xdfff for c in token):
                raise PersonaError(f"line {number}: invalid text")
            if mark is not None or not isinstance(token, str) or not 1 <= len(token) <= 512 or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in token):
                raise PersonaError(f"line {number}: invalid or second mark")
            mark = token
            continue
        if not {"id"} <= set(value) <= {"id", "key", "summary"}:
            raise PersonaError(f"line {number}: unknown or missing field")
        ident, item_key, summary = value["id"], value.get("key", ""), value.get("summary", value["id"])
        if not isinstance(ident, str) or not ITEM.fullmatch(ident) or ident in seen:
            raise PersonaError(f"line {number}: invalid or duplicate id")
        if not isinstance(item_key, str) or len(item_key) > 200 or not isinstance(summary, str):
            raise PersonaError(f"line {number}: invalid key or summary")
        if any(0xd800 <= ord(c) <= 0xdfff for c in summary):
            raise PersonaError(f"line {number}: invalid text")
        seen.add(ident)
        try:
            digest = _digest(item_key)
        except UnicodeEncodeError:
            raise PersonaError(f"line {number}: invalid key encoding") from None
        items.append((ident, digest, clean(summary)[:300]))
        if len(items) > 500:
            raise PersonaError(f"line {number}: more than 500 items")
    return items, mark


@contextlib.contextmanager
def _locked(folder):
    _mkdir(os.path.dirname(folder))
    _mkdir(folder)
    _check_state_file(os.path.join(folder, CHECK_RECORD))
    path = os.path.join(folder, "lock")
    _check_state_file(path)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        _check_state_entry(path, os.fstat(fd))
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise PersonaError("lock (another persona command is running)") from None
        yield
    finally:
        os.close(fd)


def _discard_pending(path):
    with contextlib.suppress(_StatePathError, OSError):
        _check_state_file(path)
        os.unlink(path)


def cmd_check(cfg, out):
    folder = _state_dir(cfg["name"])
    with _locked(folder):
        baselines = {}
        failures = []
        for mod in cfg["modules"]:
            path = _state_path(folder, mod, "baseline")
            try:
                baselines[mod["id"]] = _load(path)
            except _StatePathError as exc:
                failures.append((mod["id"], str(exc)))
            except PersonaError:
                failures.append((mod["id"], f"baseline unreadable; move {path} aside"))
        def read(mod):
            base = baselines[mod["id"]]
            own = os.path.join(folder, "modules", mod["id"])
            _mkdir(os.path.dirname(own))
            _mkdir(own)
            return parse_output(run_module(cfg, mod, "read", own, base["checked_at"] if base else ""))
        with ThreadPoolExecutor(max_workers=min(8, len(cfg["modules"]))) as pool:
            futures = {mod["id"]: pool.submit(read, mod) for mod in cfg["modules"] if mod["id"] not in {x[0] for x in failures}}
            results = {}
            for mod in cfg["modules"]:
                ident = mod["id"]
                if ident in futures:
                    try:
                        results[ident] = futures[ident].result()
                    except (PersonaError, OSError) as exc:
                        failures.append((ident, str(exc)))
        changes = []
        for mod in cfg["modules"]:
            ident = mod["id"]
            if ident not in results:
                continue
            items, mark = results[ident]
            base = baselines[ident]
            old = base["items"] if base else {}
            try:
                old_summaries = _load_summaries(_state_path(folder, mod, "summaries"), base["checked_at"]) if base else {}
            except _StatePathError as exc:
                failures.append((ident, str(exc)))
                continue
            fresh = {item: digest for item, digest, _ in items}
            for item, digest, summary in items:
                if item not in old:
                    changes.append(("NEW", ident, item, summary))
                elif old[item] != digest:
                    prior = old_summaries.get(item)
                    previous = clean(prior["summary"])[:300] if prior is not None and prior["key"] == old[item] else ""
                    if previous:
                        room = LINE_LIMIT - len(f"CHANGED {ident} {item} ") - len(" (was: )")
                        summary = summary[:room - 1].rstrip()
                        previous = previous[:room - len(summary)].rstrip()
                        summary += f" (was: {previous})"
                    changes.append(("CHANGED", ident, item, summary))
            if mod["report_gone"]:
                for item in sorted(old.keys() - fresh.keys()):
                    changes.append(("GONE", ident, item))
            pending = {"v": 1, "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "items": fresh}
            if mark is not None:
                pending["mark"] = mark
            summaries = {item: {"key": digest, "summary": summary} for item, digest, summary in items}
            summary_path = _state_path(folder, mod, "pending-summaries")
            try:
                _atomic(summary_path, {"checked_at": pending["checked_at"], "items": summaries})
            except _StatePathError as exc:
                failures.append((ident, str(exc)))
                continue
            except OSError:
                _discard_pending(summary_path)
            try:
                _atomic(_state_path(folder, mod, "pending"), pending)
            except (_StatePathError, OSError) as exc:
                failures.append((ident, "cannot write pending: " + str(exc)))
        for ident, reason in failures:
            mod = {"id": ident}
            _discard_pending(_state_path(folder, mod, "pending"))
            _discard_pending(_state_path(folder, mod, "pending-summaries"))
            emit(out, "FAIL", ident, "(" + clean(reason)[:120] + ")")
        failed_modules = {ident for ident, _ in failures}
        for change in changes:
            if change[1] not in failed_modules:
                emit(out, *change)
        if failures:
            _record_check(folder, "failed", failures)
            return 2
        if changes:
            _record_check(folder, "changes")
            return 10
        times = [x["checked_at"] for x in baselines.values() if x]
        emit(out, "QUIET", cfg["name"], "since", min(times) if times else "first run")
        _record_check(folder, "quiet")
        return 0


def cmd_commit(cfg, names, out, read_ids=()):
    known = {mod["id"] for mod in cfg["modules"]}
    unknown = [name for name in names if name not in known]
    if unknown:
        return fail(out, "config", "unknown module " + unknown[0])
    folder = _state_dir(cfg["name"])
    with _locked(folder):
        read_by_module = {}
        if read_ids:
            found = set()
            for mod in cfg["modules"]:
                if names and mod["id"] not in names:
                    continue
                try:
                    pending = _load(_state_path(folder, mod, "pending"), pending=True)
                except PersonaError as exc:
                    return fail(out, "pending " + mod["id"], exc)
                try:
                    baseline = _load(_state_path(folder, mod, "baseline"))
                except PersonaError as exc:
                    return fail(out, "baseline " + mod["id"], exc)
                found.update(baseline["items"] if baseline is not None else ())
                if pending is not None:
                    found.update(pending["items"])
                    own_ids = [ident for ident in read_ids if ident in pending["items"]]
                    if sum(map(len, own_ids)) + max(0, len(own_ids) - 1) > 64 * 1024:
                        return fail(out, "usage", "FLEETWATCH_READ exceeds 64 KiB for " + mod["id"])
                    read_by_module[mod["id"]] = own_ids
            for ident in read_ids:
                if ident not in found:
                    return fail(out, "usage", "unknown read id " + ident)
        had_pending = False
        failed = []
        for mod in cfg["modules"]:
            if names and mod["id"] not in names:
                continue
            path = _state_path(folder, mod, "pending")
            try:
                pending = _load(path, pending=True)
                if pending is not None:
                    for kind in ("baseline", "pending-summaries", "summaries"):
                        _check_state_file(_state_path(folder, mod, kind))
            except PersonaError as exc:
                emit(out, "FAIL", mod["id"], "(pending " + clean(exc)[:120] + ")")
                failed.append(mod["id"])
                continue
            if pending is None:
                emit(out, "KEPT", mod["id"], "(no clean read to commit)")
                continue
            had_pending = True
            if "mark" in pending:
                own = os.path.join(folder, "modules", mod["id"])
                _mkdir(os.path.dirname(own))
                _mkdir(own)
                try:
                    base = _load(_state_path(folder, mod, "baseline"))
                    own_ids = read_by_module.get(mod["id"], [])
                    run_module(cfg, mod, "ack", own, base["checked_at"] if base else "", pending["mark"], own_ids)
                except PersonaError as exc:
                    emit(out, "FAIL", "ack", mod["id"], "(" + clean(exc)[:120] + ")")
                    failed.append(mod["id"])
                    continue
                pending = {key: value for key, value in pending.items() if key != "mark"}
                _atomic(path, pending)
            with contextlib.suppress(OSError):
                os.replace(_state_path(folder, mod, "pending-summaries"), _state_path(folder, mod, "summaries"))
            os.replace(path, _state_path(folder, mod, "baseline"))
            emit(out, "COMMITTED", mod["id"], pending["checked_at"])
        if failed:
            emit(out, "FAIL", "commit", f"{len(failed)} module(s) not committed: {','.join(failed)}")
        elif not had_pending:
            fail(out, "commit", "nothing pending")
        return 2 if failed or not had_pending else 0


def cmd_show(name, out):
    if name is None:
        try:
            names = _config_names()
        except FileNotFoundError:
            names = []
        except OSError as exc:
            return fail(out, "config", str(exc))
        for item in names:
            emit(out, "PERSONA", item)
        return 0
    try:
        cfg = load_config(name)
    except PersonaError as exc:
        message = str(exc)
        if message.startswith("trust config "):
            return fail(out, "trust config", message.removeprefix("trust config "))
        return fail(out, "config", message)
    emit(out, "CONFIG", name, cfg["config_path"])
    failed = False
    for mod in cfg["modules"]:
        problem = trust_problem(mod["path"], True)
        path = _state_path(_state_dir(cfg["name"]), mod, "baseline")
        try:
            base = _load(path)
            stamp = base["checked_at"] if base else "none"
        except _StatePathError as exc:
            fail(out, "state", exc)
            stamp = "unreadable"
            failed = True
        except PersonaError:
            stamp = "unreadable"
            failed = True
        emit(out, "MODULE", mod["id"], mod["path"], "args", len(mod["args"]), "timeout", mod["timeout_s"],
             "report_gone", str(mod["report_gone"]).lower(), "env_pass", ",".join(mod["env_pass"]) or "none",
             "baseline", stamp, "trust", "ok" if problem is None else problem)
        failed |= problem is not None
    if os.geteuid() == 0:
        fail(out, "trust", "refusing to run modules as root")
        failed = True
    if failed and not any(line.startswith("FAIL ") for line in getattr(out, "getvalue", lambda: "")().splitlines()):
        fail(out, "trust", "module or baseline failed trust checks")
    return 2 if failed else 0


def main(argv, out=None, err=None):
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    parser = argparse.ArgumentParser(prog="fleetwatch persona", add_help=False)
    parser.add_argument("action", nargs="?")
    parser.add_argument("name", nargs="?")
    parser.add_argument("modules", nargs="*")
    parser.add_argument("--read", action="append", default=[])
    parser.add_argument("-h", "--help", action="store_true")
    try:
        args = parser.parse_intermixed_args(argv)
    except SystemExit:
        return fail(out, "usage", "invalid arguments")
    if args.help:
        print("usage: fleetwatch persona check NAME | commit NAME [MODULE..] [--read ID[,ID...]]... | show [NAME]", file=out)
        return 0
    if (args.action not in ("check", "commit", "show") or (args.action != "show" and not args.name)
            or (args.action != "commit" and (args.modules or args.read))):
        print("usage: fleetwatch persona check NAME | commit NAME [MODULE..] [--read ID[,ID...]]... | show [NAME]", file=err)
        return fail(out, "usage", "invalid arguments")
    read_ids = list(dict.fromkeys(ident for group in args.read for ident in group.split(",")))
    if any(not ITEM.fullmatch(ident) for ident in read_ids):
        return fail(out, "usage", "invalid read id")
    if args.action == "show":
        return cmd_show(args.name, out)
    if os.geteuid() == 0:
        return fail(out, "trust", "refusing to run modules as root")
    try:
        cfg = load_config(args.name)
        problem = _trust_all(cfg)
        if problem:
            ident, reason = problem
            if args.action == "check" and ident is not None:
                folder = _state_dir(cfg["name"])
                with contextlib.suppress(PersonaError, OSError), _locked(folder):
                    _record_check(folder, "failed", [("trust", f"{reason.cause}: {reason.path}; {reason.remedy}")])
            return fail(out, "trust " + ident if ident else "trust", reason)
        old_int = signal.signal(signal.SIGINT, _interrupt)
        old_term = signal.signal(signal.SIGTERM, _interrupt)
        try:
            return cmd_check(cfg, out) if args.action == "check" else cmd_commit(cfg, args.modules, out, read_ids)
        finally:
            signal.signal(signal.SIGINT, old_int)
            signal.signal(signal.SIGTERM, old_term)
    except _StatePathError as exc:
        return fail(out, "state", exc)
    except PersonaError as exc:
        message = str(exc)
        if message.startswith("trust config "):
            return fail(out, "trust config", message.removeprefix("trust config "))
        if message.startswith("lock "):
            return fail(out, "lock", message.removeprefix("lock "))
        return fail(out, "config", message)
    except OSError as exc:
        return fail(out, "state", str(exc))
