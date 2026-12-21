"""Root-owned boundary policy and its privileged stdin writer."""
import argparse
import base64
import difflib
import json
import os
import stat
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Policy:
    trusted: bool = False
    enforced: frozenset[str] = frozenset()
    grants: dict = field(default_factory=dict)
    public_key: bytes | None = None
    helper: str | None = None
    key_blob: str | None = None
    problems: list[str] = field(default_factory=list)
    enforced_indexes: dict = field(default_factory=dict)


def _system_path() -> Path:
    return Path("/Library/Application Support/fleetwatch/policy.toml" if sys.platform == "darwin"
                else "/etc/fleetwatch/policy.toml")


def default_path() -> Path:
    return _system_path()


def _owned_by_root(st) -> bool:
    return st.st_uid == 0


def _safe_mode(st) -> bool:
    return not st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)


def _parent_problems(file: Path) -> list[str]:
    problems = []
    parent = file.parent
    while True:
        try:
            st = parent.lstat()
            if not stat.S_ISDIR(st.st_mode):
                problems.append("parent %s is not a directory" % parent)
            if not _owned_by_root(st):
                problems.append("parent %s is not root-owned" % parent)
            if not _safe_mode(st):
                problems.append("parent %s is group- or world-writable" % parent)
        except OSError as exc:
            problems.append("cannot inspect parent %s: %s" % (parent, exc.strerror))
        if parent == parent.parent:
            break
        parent = parent.parent
    return problems


def _strings(value) -> list[str]:
    return [x for x in value if isinstance(x, str)] if isinstance(value, list) else []


def _key(value):
    if not isinstance(value, str):
        return None
    try:
        return base64.b64decode(value, validate=True)
    except (ValueError, base64.binascii.Error):
        return None


def _symlink_enforced(file: Path) -> frozenset[str]:
    """A symlink can only add restrictions; never trust anything read through it."""
    try:
        fd = os.open(file, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return frozenset()
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            return frozenset()
        doc = tomllib.loads(raw.decode("utf-8"))
        return frozenset(_strings(doc.get("enforced")))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        return frozenset()


def _load_file(file: Path) -> Policy:
    try:
        st = file.lstat()
    except FileNotFoundError:
        return Policy()
    except OSError as exc:
        return Policy(problems=["cannot inspect policy: %s" % exc.strerror])
    problems = []
    if not stat.S_ISREG(st.st_mode):
        problems.append("policy is not a regular file or is a symlink")
        return Policy(enforced=_symlink_enforced(file) if stat.S_ISLNK(st.st_mode) else frozenset(),
                      problems=problems)
    try:
        fd = os.open(file, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(stream.fileno())
            raw = stream.read()
    except OSError as exc:
        return Policy(problems=["cannot open policy without following links: %s" % exc.strerror])
    if not stat.S_ISREG(opened.st_mode):
        problems.append("policy is not a regular file")
    if not _owned_by_root(opened):
        problems.append("policy is not root-owned")
    if not _safe_mode(opened):
        problems.append("policy is group- or world-writable")
    problems += _parent_problems(file)
    try:
        doc = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError) as exc:
        return Policy(problems=problems + ["invalid TOML: %s" % exc])
    enforced = frozenset(_strings(doc.get("enforced")))
    raw_pins = doc.get("enforced_indexes")
    pins = {group: _strings(names) for group, names in raw_pins.items()} if isinstance(raw_pins, dict) else {}
    if problems:
        return Policy(enforced=enforced, enforced_indexes=pins, problems=problems)
    grants = {}
    raw_grants = doc.get("grants")
    for group, value in (raw_grants if isinstance(raw_grants, dict) else {}).items():
        if isinstance(value, dict):
            extra = value.get("extra_readers") or {}
            grants[group] = {"readers": _strings(value.get("readers")),
                             "extra_readers": {k: _strings(v) for k, v in extra.items()}
                             if isinstance(extra, dict) else {}}
    return Policy(trusted=True, enforced=enforced, enforced_indexes=pins, grants=grants,
                  public_key=_key(doc.get("public_key")),
                  helper=doc.get("helper") if isinstance(doc.get("helper"), str) else None,
                  key_blob=doc.get("key_blob") if isinstance(doc.get("key_blob"), str) else None)


def load() -> Policy:
    """The system file is authoritative; an override can only add restrictions."""
    system = _load_file(_system_path())
    override = os.environ.get("FLEETWATCH_POLICY_FILE")
    if not override or Path(override).absolute() == _system_path():
        return system
    extra = _load_file(Path(override).absolute())
    pins = {group: list(names) for group, names in system.enforced_indexes.items()}
    for group, names in extra.enforced_indexes.items():
        pins[group] = sorted(set(pins.get(group, ())) | set(names))
    return Policy(trusted=system.trusted, enforced=system.enforced | extra.enforced,
                  enforced_indexes=pins, grants=system.grants, public_key=system.public_key,
                  helper=system.helper, key_blob=system.key_blob, problems=system.problems)


def is_enforced(index_name: str, registry_group: str | None) -> bool:
    rules = load()
    return bool(registry_group in rules.enforced or
                any(index_name in names for names in rules.enforced_indexes.values()))


def unpinned_group_index(index_name: str, registry_group: str | None, rules: Policy | None = None) -> bool:
    """Whether a trusted enforced group has an index absent from every pinned-name list."""
    rules = load() if rules is None else rules
    return bool(rules.trusted and registry_group in rules.enforced and
                not any(index_name in names for names in rules.enforced_indexes.values()))


def unpinned_group_warning(index_name: str, group: str) -> str:
    return ("index %s is not yet protected; run fleetwatch presence enforce %s to pin it"
            % (index_name, group))


def load_trusted() -> Policy | None:
    """Return the usable policy, or None when its ownership or contents are untrusted."""
    result = load()
    return result if result.trusted else None


def _toml_string(value):
    return json.dumps(value, ensure_ascii=False)


def _serialize(doc):
    lines = ["enforced = [%s]" % ", ".join(map(_toml_string, sorted(doc["enforced"]))) ]
    for name in ("public_key", "helper", "key_blob"):
        if doc.get(name):
            lines.append("%s = %s" % (name, _toml_string(doc[name])))
    if doc["enforced_indexes"]:
        lines += ["", "[enforced_indexes]"]
        for group, names in sorted(doc["enforced_indexes"].items()):
            lines.append("%s = [%s]" % (_toml_string(group), ", ".join(map(_toml_string, sorted(names)))))
    for group, grant in sorted(doc["grants"].items()):
        lines += ["", "[grants.%s]" % _toml_string(group),
                  "readers = [%s]" % ", ".join(map(_toml_string, grant["readers"]))]
        if grant["extra_readers"]:
            lines += ["", "[grants.%s.extra_readers]" % _toml_string(group)]
            for index, sessions in sorted(grant["extra_readers"].items()):
                lines.append("%s = [%s]" % (_toml_string(index), ", ".join(map(_toml_string, sessions))))
    return ("\n".join(lines) + "\n").encode()


_INSTALL_SCRIPT = '''set -eu
dest=$1
mode=$2
dir=${dest%/*}
mkdir -p "$dir"
chown 0:0 "$dir"
chmod 0755 "$dir"
if [ "$mode" = remove ]; then
    rm -f "$dest"
    exit 0
fi
tmp=$(mktemp "$dir/.fleetwatch.XXXXXXXX")
trap 'rm -f "$tmp"' EXIT
cat > "$tmp"
chown 0:0 "$tmp"
chmod "$mode" "$tmp"
mv -f "$tmp" "$dest"
'''


def _presence_dir() -> Path:
    from .presence import DEFAULT_DIR
    return DEFAULT_DIR


def _allowed_destinations() -> dict[Path, str]:
    directory = _presence_dir()
    return {_system_path(): "0644", directory / "fleetwatch-presence": "0755",
            directory / "presence.key": "0644"}


def _sudo_install(content: bytes, destination: Path, mode: str):
    destination = Path(destination).absolute()
    if _allowed_destinations().get(destination) != mode and not (
            mode == "remove" and destination in _allowed_destinations()):
        raise ValueError("destination or mode is not allowed")
    subprocess.run(["sudo", "/bin/sh", "-c", _INSTALL_SCRIPT, "fleetwatch-install",
                    str(destination), mode], input=content, check=True)


def install_bytes(content: bytes, destination: Path, mode: str, *, writer=None):
    """Install approved bytes, checking and restoring the prior contents on mismatch."""
    destination = Path(destination).absolute()
    old = destination.read_bytes() if destination.exists() else None
    write = writer or _sudo_install
    write(content, destination, mode)
    try:
        installed = destination.read_bytes()
    except OSError:
        installed = None
    if installed != content:
        if old is None:
            write(b"", destination, "remove")
        else:
            write(old, destination, mode)
        raise OSError("install mismatch; previous bytes restored")


def _document(current):
    return {"enforced": set(current.enforced),
            "enforced_indexes": {group: list(names) for group, names in current.enforced_indexes.items()},
            "grants": {
        group: {"readers": list(grant["readers"]),
                "extra_readers": {index: list(sessions) for index, sessions in grant["extra_readers"].items()}}
        for group, grant in current.grants.items()},
        "public_key": base64.b64encode(current.public_key).decode() if current.public_key else None,
        "helper": current.helper, "key_blob": current.key_blob}


def _write_proposal(doc, current, *, out=None, err=None, install=None, dry_run=False):
    out, err = out or sys.stdout, err or sys.stderr
    destination = default_path()
    old = destination.read_bytes() if destination.exists() else b""
    proposed = _serialize(doc)
    print("".join(difflib.unified_diff(old.decode().splitlines(keepends=True),
                                       proposed.decode().splitlines(keepends=True),
                                       fromfile=str(destination) + ("" if current.trusted else " (untrusted)"),
                                       tofile=str(destination) + " (proposed)")),
          end="", file=out)
    if dry_run:
        return 0
    try:
        install_bytes(proposed, destination, "0644", writer=install)
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        print("policy install failed: %s" % exc, file=err)
        return 1
    return 0


def propose_and_install(changes, *, out=None, err=None, install=None):
    """Pin setup's key and paths through the same diff, sudo copy, and byte check as the CLI."""
    if os.geteuid() == 0:
        raise ValueError("run as yourself; fleetwatch asks sudo only for the copy")
    values = changes["presence"]
    key = base64.b64decode(values["public_key"], validate=True)
    if len(key) != 64:
        raise ValueError("pinned presence key is invalid")
    if not all(isinstance(values[name], str) and os.path.isabs(values[name])
               for name in ("helper", "key_blob")):
        raise ValueError("presence helper and key blob need absolute paths")
    current = load()
    doc = _document(current)
    doc.update({name: values[name] for name in ("public_key", "helper", "key_blob")})
    if _write_proposal(doc, current, out=out, err=err, install=install):
        raise OSError("boundary policy could not be installed")


def main(argv=None, out=None, err=None, install=None):
    out, err = out or sys.stdout, err or sys.stderr
    parser = argparse.ArgumentParser(prog="fleetwatch presence")
    parser.add_argument("action", choices=("setup", "enforce", "release", "grant", "revoke"))
    parser.add_argument("group", nargs="?")
    parser.add_argument("--index", metavar="NAME")
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--reader")
    choice.add_argument("--extra-reader")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if os.geteuid() == 0:
        print("run as yourself; fleetwatch asks sudo only for the copy", file=err)
        return 1
    if args.action in ("grant", "revoke") and not (args.reader or args.extra_reader):
        parser.error("grant and revoke require --reader or --extra-reader")
    if args.action in ("enforce", "release") and (args.reader or args.extra_reader):
        parser.error("reader options apply only to grant and revoke")
    if args.index and (args.action not in ("enforce", "release") or args.group):
        parser.error("--index requires enforce or release without a group")
    if not args.index and not args.group:
        parser.error("a group is required")
    if args.action == "enforce" and sys.platform != "darwin":
        print("presence enforce requires macOS local presence", file=err)
        return 1
    current = load()
    doc = _document(current)
    if args.index:
        from . import indexes
        entry = indexes.load_registry().get("indexes", {}).get(args.index)
        if entry is None and args.action == "enforce":
            parser.error("index is not registered")
        if args.action == "release":
            for group, names in list(doc["enforced_indexes"].items()):
                doc["enforced_indexes"][group] = [name for name in names if name != args.index]
                if not doc["enforced_indexes"][group]:
                    del doc["enforced_indexes"][group]
        else:
            group = entry.get("group") or ""
            pins = doc["enforced_indexes"].setdefault(group, [])
            if args.index not in pins:
                pins.append(args.index)
    elif args.action == "enforce":
        from . import indexes
        names = [name for name, entry in indexes.load_registry().get("indexes", {}).items()
                 if entry.get("group") == args.group]
        doc["enforced"].add(args.group)
        pinned = sorted(set(doc["enforced_indexes"].get(args.group, ())) | set(names))
        if pinned:
            doc["enforced_indexes"][args.group] = pinned
    elif args.action == "release":
        doc["enforced"].discard(args.group)
        doc["enforced_indexes"].pop(args.group, None)
    else:
        grant = doc["grants"].setdefault(args.group, {"readers": [], "extra_readers": {}})
        if args.reader:
            entries, item = grant["readers"], args.reader
        else:
            if "=" not in args.extra_reader:
                parser.error("--extra-reader must be INDEX=SESSION")
            index, item = args.extra_reader.split("=", 1)
            if not index or not item:
                parser.error("--extra-reader must be INDEX=SESSION")
            entries = grant["extra_readers"].setdefault(index, [])
        if args.action == "grant" and item not in entries:
            entries.append(item)
        if args.action == "revoke" and item in entries:
            entries.remove(item)
    result = _write_proposal(doc, current, out=out, err=err, install=install, dry_run=args.dry_run)
    if not result and not args.dry_run and args.action == "enforce" and not args.index:
        print("Indexes added to this group later need fleetwatch presence enforce %s again."
              % args.group, file=err)
    return result
