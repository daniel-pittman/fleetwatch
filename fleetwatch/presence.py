"""Local, uncached presence proof for an action on a trusted policy target.

Challenge v1 is UTF-8 JSON, with no whitespace, of this ordered array:
['fleetwatch-presence-v1', nonce hex, action, target, caller name,
 session id or terminal device, caller pid, kernel start seconds, UTC ISO-8601 time].
"""
import argparse
import base64
import ctypes
import datetime as dt
import hashlib
import importlib.resources
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys
import tempfile

from . import data, p256, procbind, runner

DEFAULT_DIR = Path("/Library/Application Support/fleetwatch")
EXIT_REASONS = {
    21: "authentication failed", 22: "user canceled", 23: "user chose fallback",
    24: "system canceled", 25: "passcode is not set", 26: "biometry unavailable",
    27: "biometry not enrolled", 28: "biometry locked out", 29: "app canceled",
    30: "invalid authentication context", 31: "watch unavailable",
    32: "authentication is not interactive", 40: "presence helper error",
}


class PresenceRefused(Exception):
    """Presence was unavailable or the proof did not verify."""


def _trusted_policy():
    from . import policy
    result = policy.load_trusted()
    if result is None:
        raise PresenceRefused("policy file is untrusted")
    if not result.public_key or not result.helper or not result.key_blob:
        raise PresenceRefused("no presence key is pinned in the trusted policy")
    return result


def _root_helper(path):
    try:
        info = os.lstat(path)
        return (stat.S_ISREG(info.st_mode) and info.st_uid == 0
                and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
                and bool(info.st_mode & stat.S_IXUSR))
    except OSError:
        return False


def _gui_session():
    if sys.platform != "darwin":
        return False
    try:
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cg.CGSessionCopyCurrentDictionary.restype = ctypes.c_void_p
        value = cg.CGSessionCopyCurrentDictionary()
        if value:
            cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
            cf.CFRelease.argtypes = [ctypes.c_void_p]
            cf.CFRelease(value)
        return bool(value)
    except (OSError, AttributeError):
        return False


def _configuration():
    if sys.platform != "darwin":
        raise PresenceRefused("presence requires macOS")
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        raise PresenceRefused("presence is unavailable over SSH")
    if not _gui_session():
        raise PresenceRefused("no local GUI session")
    try:
        values = _trusted_policy()
    except PresenceRefused:
        raise
    except Exception as error:
        raise PresenceRefused("policy file is untrusted") from error
    helper = values.helper
    blob = values.key_blob
    key = values.public_key
    if not isinstance(helper, str) or not os.path.isabs(helper) or not _root_helper(helper):
        raise PresenceRefused("presence helper is missing or is not root-owned")
    if not isinstance(blob, str) or not os.path.isabs(blob) or not os.path.isfile(blob):
        raise PresenceRefused("presence key blob is missing")
    if not isinstance(key, bytes) or len(key) != 64:
        raise PresenceRefused("pinned presence key is invalid")
    return helper, blob, key


def available():
    """Return whether a local prompt can run, plus a user-facing reason."""
    try:
        helper, _, _ = _configuration()
        result = runner.run([helper, "can-evaluate"], capture_output=True,
                                text=True, timeout=10, check=False)
        if result.returncode:
            return False, EXIT_REASONS.get(result.returncode, "presence helper failed")
        return True, "presence is available"
    except PresenceRefused as error:
        return False, str(error)
    except (OSError, subprocess.TimeoutExpired):
        return False, "presence helper could not be reached"


def _reason(action, target, name):
    clean = lambda value: " ".join(str(value).split())  # noqa: E731
    reason = f"{clean(data.clean(action))} {clean(data.clean(target))} for session '{clean(data.clean(name))}'"
    return reason[:147] + "..." if len(reason) > 150 else reason


def require(action, target, caller):
    """Prompt once, verify one signature, and refuse every failure."""
    helper, blob, public = _configuration()
    session = getattr(caller, "session", None)
    if getattr(caller, "kind", None) == "owner":
        try:
            terminal = os.ttyname(sys.stdin.fileno())
        except (OSError, ValueError, AttributeError):
            terminal = ""
        session = ("owner at terminal", terminal)
        reason = " ".join(("%s %s from your terminal" % (action, target)).split())[:150]
    elif isinstance(session, tuple) and len(session) == 2:
        reason = _reason(action, target, session[0])
    else:
        raise PresenceRefused("caller has no bound session")
    pid = os.getpid()
    started = procbind.start_time(pid)
    if started is None:
        raise PresenceRefused("caller process start time is unavailable")
    challenge = json.dumps(["fleetwatch-presence-v1", secrets.token_hex(32),
                            str(action), str(target), str(session[0]), str(session[1]),
                            pid, started, dt.datetime.now(dt.timezone.utc).isoformat()],
                           separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    try:
        result = runner.run([helper, "sign", "--reason", reason,
                                 "--challenge", challenge.hex(), "--key", blob],
                                capture_output=True, text=True, timeout=60, check=False)
    except subprocess.TimeoutExpired as error:
        raise PresenceRefused("presence prompt timed out") from error
    except OSError as error:
        raise PresenceRefused("presence helper could not be reached") from error
    if result.returncode:
        raise PresenceRefused(EXIT_REASONS.get(result.returncode, "presence helper failed"))
    try:
        signature = bytes.fromhex(result.stdout.strip())
    except ValueError as error:
        raise PresenceRefused("presence helper returned an invalid signature") from error
    if not p256.verify(public, challenge, signature):
        raise PresenceRefused("presence signature did not match the pinned key")


def setup(directory=DEFAULT_DIR):
    """Build, generate, root-install, and pin a new presence key on this Mac."""
    if sys.platform != "darwin":
        raise PresenceRefused("presence setup requires macOS")
    if os.geteuid() == 0:
        raise PresenceRefused("run fleetwatch as your user, not root")
    from . import policy
    directory = Path(directory).absolute()
    if directory != policy._presence_dir():
        raise PresenceRefused("presence setup directory is not an approved install path")
    helper_path = directory / "fleetwatch-presence"
    blob_path = directory / "presence.key"
    source = importlib.resources.files("fleetwatch").joinpath("helper/fleetwatch_presence.swift")
    with tempfile.TemporaryDirectory(prefix="fleetwatch-presence-") as folder:
        built = Path(folder) / "fleetwatch-presence"
        blob = Path(folder) / "presence.key"
        runner.run(["swiftc", "-O", str(source), "-o", str(built)], check=True)
        result = runner.run([str(built), "keygen", "--out", str(blob)],
                                capture_output=True, text=True, check=True)
        public = result.stdout.strip()
        key = bytes.fromhex(public)
        if len(key) != 64:
            raise PresenceRefused("helper generated an invalid public key")
        helper_bytes = built.read_bytes()
        blob_bytes = blob.read_bytes()
        for mode, content, destination in (("0755", helper_bytes, helper_path),
                                           ("0644", blob_bytes, blob_path)):
            policy.install_bytes(content, destination, mode)
    policy.propose_and_install({"presence": {"helper": str(helper_path),
                                             "key_blob": str(blob_path),
                                             "public_key": base64.b64encode(key).decode("ascii")}})
    print("Presence key fingerprint: " + hashlib.sha256(key).hexdigest()[:16])
    print("Set up presence only on a machine you trust right now.")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="fleetwatch presence")
    parser.add_argument("verb", choices=["setup"])
    parser.add_argument("--dir", default=str(DEFAULT_DIR))
    args = parser.parse_args(argv)
    try:
        setup(args.dir)
        return 0
    except OSError as error:
        print(f"fleetwatch presence: {error}", file=sys.stderr)
        return 1
    except (PresenceRefused, subprocess.CalledProcessError, ValueError) as error:
        print(f"fleetwatch presence: {error}", file=sys.stderr)
        return 2
