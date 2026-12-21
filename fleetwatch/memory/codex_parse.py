"""Codex CLI session logs as a transcript source: the same exchange records session_parse
emits, so scrubbing, tagging, rendering and search treat both providers alike.

Codex writes one rollout per session under <root>/YYYY/MM/DD/: rollout-<local time>-<id>.jsonl
while the session runs, and rollout-<local time>-<id>.jsonl.zst once it is compressed.
Each line is {"timestamp", "type", "payload"}. The first line is a session_meta record that
names the session id and the working folder. Conversation text sits in response_item records
whose payload is a message (role user, assistant or developer) or an agent_message from a
sub-agent; function_call and custom_tool_call records name the tools used.

One record per EXCHANGE, as in session_parse: one incoming message plus every assistant text
message until the next incoming message, with the names of the tools used in between. Tool
inputs and outputs, reasoning, developer messages, event_msg records and the context Codex
injects as user-role messages (AGENTS.md, environment context, plugin lists) stay out.

Plain files keep a byte cursor and are read incrementally, as Claude transcripts are. A
compressed file never changes, so it is streamed through `zstd -dc` once and its cursor says
so. A session that exists both plain and compressed is indexed once, from the plain file.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from .session_parse import DEFAULT_OPTS, DEFAULT_RULES, SKIP_AUTOMATED_PREFIX, index_kind, iso_pair

PROVIDER = "codex"
ROLLOUT_RE = re.compile(r"rollout-(?P<ts>\d{4}-\d{2}-\d{2}T[\d-]+)-(?P<sid>[0-9a-f]{8}-[0-9a-f]{4}-"
                        r"[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl(?P<zst>\.zst)?")

# User-role messages Codex writes itself: project instructions, the environment block, the
# plugin list, shell and sub-agent notices, and the wrappers around attached images. Anything
# else in a user message is the person's own text. A harness block not listed here is kept as
# text and goes through the same scrubbing as any prompt.
INJECTED_PREFIXES = ("<environment_context", "<recommended_plugins", "<user_instructions",
                     "<user_shell_command", "<subagent_notification", "<turn_aborted",
                     "<apps_instructions", "<skill", "<image", "</image",
                     "# AGENTS.md instructions")
TOOL_RECORDS = ("function_call", "custom_tool_call")
# Tool output and reasoning records are large; their lines are passed over undecoded.
OUTPUT_MARKERS = (b'"type":"function_call_output"', b'"type":"custom_tool_call_output"',
                  b'"type":"reasoning"')
HEAD = 400
SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


class ZstdError(RuntimeError):
    """A compressed rollout could not be decompressed."""


class ZstdMissing(ZstdError):
    """The zstd command is not installed, so no compressed rollout can be read."""


def zstd_path():
    path = shutil.which("zstd")
    if not path:
        raise ZstdMissing("zstd is not installed, and the Codex sessions folder holds .jsonl.zst "
                          "files that need it (macOS: brew install zstd)")
    return path


def replace_surrogates(text):
    """Replace lone surrogates JSON can decode but UTF-8 cannot encode."""
    return SURROGATE_RE.sub("\ufffd", text)


def short_home(path):
    """`path` with the home folder written as ~, so the stored folder names no account."""
    home = str(Path.home())
    path = " ".join(replace_surrogates(str(path or "")).split())
    return "~" + path[len(home):] if path == home or path.startswith(home + os.sep) else path


def text_blocks(content, kind):
    """The text of every `kind` block in a message's content; anything that is not a list of
    blocks with string text yields nothing."""
    if not isinstance(content, list):
        return []
    return [replace_surrogates(b["text"]) for b in content
            if isinstance(b, dict) and b.get("type") == kind and isinstance(b.get("text"), str)
            and b["text"].strip()]


def valid_stamp(ts, tz=None):
    """True when `ts` is a timestamp the renderer can read."""
    if not isinstance(ts, str):
        return False
    try:
        iso_pair(ts, tz)
    except (ValueError, OverflowError):
        return False
    return True


def user_text(content):
    """The person's own text in a user message: the input_text blocks that are not injected
    context, joined; "" when the message is all injected context."""
    keep = [t for t in text_blocks(content, "input_text")
            if not t.lstrip().startswith(INJECTED_PREFIXES)]
    return "\n\n".join(t.strip() for t in keep).strip()


class Rollout:
    """A rollout file opened for reading lines, plain or through zstd."""

    def __init__(self, path, partial=False):
        """`partial`: the caller reads only the start, so stopping zstd early is not a failure."""
        self.path, self.zst, self.partial = Path(path), str(path).endswith(".zst"), partial
        self.proc = None

    def __enter__(self):
        if self.zst:
            self.proc = subprocess.Popen([zstd_path(), "-dc", "--", str(self.path)],
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.fh = self.proc.stdout
        else:
            self.fh = open(self.path, "rb")
        return self

    def __exit__(self, exc_type, *_):
        self.fh.close()
        if self.proc:
            if exc_type or self.partial:
                self.proc.kill()
            err = self.proc.stderr.read().decode("utf-8", "replace").strip()
            self.proc.stderr.close()
            code = self.proc.wait()
            if code and not exc_type and not self.partial:
                raise ZstdError("zstd could not read %s: %s" % (self.path.name, err or code))


def first_user_text(path):
    """Read until the first user prompt, ignoring injected context."""
    with Rollout(path, partial=True) as r:
        for line in r.fh:
            if b'"response_item"' not in line[:HEAD]:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            p = d.get("payload") if isinstance(d, dict) and d.get("type") == "response_item" else None
            if isinstance(p, dict) and p.get("type") == "message" and p.get("role") == "user":
                body = user_text(p.get("content"))
                if body:
                    return body
    return ""


def read_meta(path):
    """The session_meta payload of a rollout (its first line); {} when it is not one."""
    with Rollout(path, partial=True) as r:
        line = r.fh.readline()
    try:
        d = json.loads(line)
    except ValueError:
        return {}
    if not isinstance(d, dict) or d.get("type") != "session_meta":
        return {}
    return d["payload"] if isinstance(d.get("payload"), dict) else {}


def parse(path, offset, line_no, next_n, opts=None, rules=DEFAULT_RULES, counts=None):
    """Stream one rollout from a byte offset. Returns (records, cursor); the last record is
    still open (it may receive more assistant text on the next refresh). A compressed
    rollout is complete, so its last line counts even without a newline; a plain one counts
    an unterminated last line only when it is complete JSON, and otherwise waits for the
    rest. The cursor's `size` is the number of bytes read, never a later size of the file, so
    a line appended during the read is read next time. A line or message that is not in the
    rollout format is skipped and added to counts["lines_skipped"]. The working folder comes
    from the file's own session_meta line on every parse, unscrubbed: the scan that follows
    must see the raw value, and no scrubbed copy is ever fed back in."""
    opts = opts or DEFAULT_OPTS
    counts = counts if counts is not None else {}
    records, cur = [], None
    complete = str(path).endswith(".zst")
    cwd = short_home(read_meta(path).get("cwd")) if offset else ""
    owner = index_kind(opts, rules.owner_kind, rules)
    subagent = index_kind(opts, "subagent", rules)

    def skip():
        counts["lines_skipped"] = counts.get("lines_skipped", 0) + 1

    def start(kind, canon, name, body, ts, pos, ln):
        nonlocal next_n
        rec = dict(n=next_n, ex="EX", start_offset=pos, start_line=ln, end_line=ln,
                   sender_kind=kind, sender_canon=canon, sender_name=name, ts=ts, user_text=body,
                   assistant=[], tools={}, interrupted=False, seen=[], provider=PROVIDER)
        if cwd:
            rec["cwd"] = cwd
        next_n += 1
        return rec

    with Rollout(path) as f:
        if offset:
            if f.zst:
                raise ValueError("a compressed rollout is always read from the start")
            f.fh.seek(offset)
        pos = offset
        while True:
            line = f.fh.readline()
            if not line:
                break
            if not line.endswith(b"\n") and not complete:
                try:
                    json.loads(line)
                except ValueError:
                    pos += len(line)        # cut off mid-write: counted as read, reread on growth
                    break
            at, pos = pos, pos + len(line)
            line_no += 1
            stripped = line.removeprefix(b"\xef\xbb\xbf").lstrip()
            if not stripped:
                continue
            if not stripped.startswith(b"{"):
                skip()
                if cur:
                    cur["end_line"] = line_no
                continue
            head = line[:HEAD]
            if b'"response_item"' in head:
                if any(m in head for m in OUTPUT_MARKERS):
                    if cur:
                        cur["end_line"] = line_no
                    continue
            elif not (b'"session_meta"' in head or (b'"event_msg"' in head
                                                   and b'"turn_aborted"' in line)):
                if cur:
                    cur["end_line"] = line_no
                continue
            try:
                d = json.loads(line)
            except ValueError:
                skip()
                continue
            p = d.get("payload") if isinstance(d, dict) else None
            if not isinstance(p, dict):
                skip()
                continue
            ts = d.get("timestamp")
            typ, ptype = d.get("type"), p.get("type")
            prev_end = cur["end_line"] if cur is not None else None
            if cur is not None:
                cur["end_line"] = line_no
            if typ == "session_meta":
                cwd = cwd or short_home(p.get("cwd"))
            elif typ == "event_msg":
                if ptype == "turn_aborted" and cur is not None:
                    cur["interrupted"] = True
            elif typ == "response_item" and ptype == "message":
                role = p.get("role")
                if role == "user":
                    body = user_text(p.get("content"))
                    if body:
                        if cur is not None:
                            cur["end_line"] = prev_end
                            records.append(cur)
                        if not valid_stamp(ts, rules.tz):
                            cur = None
                            skip()
                            continue
                        cur = start(owner, rules.owner_kind, rules.owner_name, body, ts, at, line_no)
                elif role == "assistant" and cur is not None:
                    cur["assistant"] += [t.strip() for t in text_blocks(p.get("content"),
                                                                        "output_text")]
            elif typ == "response_item" and ptype == "agent_message":
                body = "\n\n".join(t.strip() for t in text_blocks(p.get("content"), "input_text"))
                if body:
                    if cur is not None:
                        cur["end_line"] = prev_end
                        records.append(cur)
                    if not valid_stamp(ts, rules.tz):
                        cur = None
                        skip()
                        continue
                    name = replace_surrogates(str(p.get("author") or "agent")[:80])
                    cur = start(subagent, "subagent", name, body, ts, at, line_no)
            elif typ == "response_item" and ptype in TOOL_RECORDS and cur is not None:
                name = replace_surrogates(str(p.get("name") or "?"))
                cur["tools"][name] = cur["tools"].get(name, 0) + 1
    if cur is not None:
        records.append(cur)
    return records, dict(next_n=next_n, next_aq=1, cron_seen={}, size=pos,
                         source="zst" if complete else "plain")


class CodexSource:
    """The transcript source for `transcripts: {source: codex, path: <sessions folder>}`.
    One instance serves one refresh; its counters report what the refresh read."""

    provider = PROVIDER
    default_path = "~/.codex/sessions"
    keep_empty = True       # a session with no exchange still gets a cursor, so it is not reread

    def __init__(self):
        self.read = {"plain": 0, "zst": 0}
        self.failed = []
        self.vanished = []
        self.zst_skipped = 0
        self.counts = {}

    def run_meta(self, path):
        """(working folder, start time) from a rollout's session_meta line, or (None, None)."""
        self.transient_failure = False
        try:
            with Rollout(path, partial=True) as r:
                line = r.fh.readline()
            d = json.loads(line)
        except ZstdMissing:
            self.transient_failure = True
            return None, None
        except (OSError, ValueError, ZstdError):
            return None, None
        if not isinstance(d, dict) or d.get("type") != "session_meta":
            return None, None
        p = d.get("payload") if isinstance(d.get("payload"), dict) else {}
        raw_cwd = p.get("cwd")
        cwd = replace_surrogates(raw_cwd.strip()) or None if isinstance(raw_cwd, str) else None
        ts = p.get("timestamp") if valid_stamp(p.get("timestamp")) else (
            d.get("timestamp") if valid_stamp(d.get("timestamp")) else None)
        return cwd, ts

    def id_stem(self, sid):
        """Codex session ids are UUIDv7: the first characters are a timestamp, so sessions
        started within hours of each other share them. Ten of the random tail (40 bits)
        tell them apart; six would clash across the many sessions one index holds."""
        return sid[-10:]

    def stats(self):
        return dict(files_read=dict(self.read), files_failed=list(self.failed),
                    files_vanished=list(self.vanished), zst_skipped=self.zst_skipped,
                    lines_skipped=self.counts.get("lines_skipped", 0))

    def list(self, project_dir, state_dir, automated_prefixes, sessions, exclude_automated):
        """(keep, skipped): every session in the folders as (sort key, session id, path),
        oldest first. A session in both forms is listed once, as its plain file. When
        enabled, exclude sessions whose first prompt starts with a configured automated prefix."""
        found = {}
        for d in (project_dir if isinstance(project_dir, (list, tuple)) else [project_dir]):
            for p in sorted(Path(d).rglob("rollout-*.jsonl*")):
                m = ROLLOUT_RE.fullmatch(p.name)
                if not m:
                    continue
                sid = m.group("sid")
                if sessions != "all" and sid not in sessions:
                    continue
                if sid not in found or (found[sid][2].name.endswith(".zst") and not m.group("zst")):
                    found[sid] = (m.group("ts"), sid, p)
        ordered = sorted(found.values())
        if not exclude_automated or not automated_prefixes:
            return ordered, {}
        prefixes = tuple(automated_prefixes)
        prefixes_hash = hashlib.sha1(json.dumps(list(prefixes)).encode("utf-8")).hexdigest()[:16]
        cache_path = Path(state_dir) / "codex-prefix-cache.json" if state_dir is not None else None
        entries = {}
        dirty = False
        if cache_path is not None and cache_path.exists():
            try:
                raw = json.loads(cache_path.read_text())
                if isinstance(raw, dict) and raw.get("prefixes_hash") == prefixes_hash \
                        and isinstance(raw.get("entries"), dict):
                    entries = raw["entries"]
                else:
                    dirty = True
            except (OSError, ValueError):
                dirty = True
        keep, skipped = [], {}
        for entry in ordered:
            _, sid, path = entry
            try:
                st = path.stat()
                is_zst = path.name.endswith(".zst")
                cached = entries.get(sid)
                if (isinstance(cached, dict)
                        and cached.get("size") == st.st_size
                        and cached.get("mtime_ns") == st.st_mtime_ns
                        and cached.get("zst") is is_zst
                        and isinstance(cached.get("automated"), bool)):
                    automated = cached["automated"]
                else:
                    automated = first_user_text(path).startswith(prefixes)
                    entries[sid] = dict(size=st.st_size, mtime_ns=st.st_mtime_ns,
                                        zst=is_zst, automated=automated)
                    dirty = True
                if automated:
                    skipped[sid] = dict(size=st.st_size, reason=SKIP_AUTOMATED_PREFIX)
                    continue
            except (OSError, ZstdError):
                pass      # leave read failures for parse to report or retry
            keep.append(entry)
        if sessions == "all":
            stale = [sid for sid in entries if sid not in found]
            for sid in stale:
                del entries[sid]
                dirty = True
        if dirty and cache_path is not None:
            try:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = cache_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(dict(prefixes_hash=prefixes_hash, entries=entries),
                                          indent=1))
                os.replace(tmp, cache_path)
            except OSError:
                pass
        return keep, skipped

    def present(self, dirs, sid):
        return [str(d) for d in dirs if any(d.rglob("rollout-*-%s.jsonl*" % sid))]

    def newest_mtime(self, dirs):
        newest = 0
        for d in dirs:
            for f in d.rglob("rollout-*.jsonl*"):
                try:
                    newest = max(newest, f.stat().st_mtime)
                except OSError:
                    pass            # compressed away while listing
        return newest

    def parse(self, path, cursor, old, opts, rules):
        """(new records, cursor, old records kept). A cursor from the other form of the file
        is not trusted for reading, but the stored cursor and records stay in place until the
        new read succeeds. A compressed file already read is not opened. A file that cannot be
        read, or that vanished because Codex compressed it after it was listed, is reported
        and left for the next refresh, with its stored records untouched. Without zstd, a
        compressed file is skipped and counted the same way, and plain files still read; the
        hint to install it is printed once per refresh."""
        stored = (cursor, old)
        old = list(old)
        kind = "zst" if path.name.endswith(".zst") else "plain"
        if cursor and cursor.get("source") != kind:
            cursor, old = None, []
        try:
            if cursor and (kind == "zst" or cursor["size"] == path.stat().st_size):
                return [], cursor, old
            if cursor and old:
                tail = old.pop()
                nx = 1 + max([r["n"] for r in old] or [0])
                recs, cur = parse(path, tail["start_offset"], tail["start_line"] - 1, nx, opts,
                                  rules, self.counts)
            else:
                old = []
                recs, cur = parse(path, 0, 0, 1, opts, rules, self.counts)
        except FileNotFoundError:
            self.vanished.append(path.name)
            return [], stored[0], stored[1]
        except ZstdMissing as e:
            if not self.zst_skipped:
                print("codex: skipping compressed rollouts: %s" % e, file=sys.stderr)
            self.zst_skipped += 1
            return [], stored[0], stored[1]
        except Exception as e:
            self.failed.append(path.name)
            print("codex: skipped %s: %s: %s" % (path.name, type(e).__name__, e)
                  if not isinstance(e, ZstdError) else "codex: skipped %s: %s" % (path.name, e),
                  file=sys.stderr)
            return [], stored[0], stored[1]
        self.read[kind] += 1
        return recs, cur, old
