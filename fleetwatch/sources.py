"""Source-watch validation, fetch, comparison, version history, and single-file refresh.

The watch state holds labels, states, timestamps, hashes, sizes, counts, keys, and resolved
follow target URLs only. Fetched text and page titles never enter it. Board-facing fields
on each source entry (and optional ``child`` entry) are ``label``, ``state``, ``changed_at``,
``fetched_at``, ``due`` (bool), and ``flag`` (new, changed, gone, blocked, needs-signin,
stale, due, failed, invalid, retargeted, collision, or null); the board reads only ``label``
and ``flag``. History lives under the state folder, outside index roots; sensitive sources
keep neither history copies nor diffs.
"""
import csv
import difflib
import hashlib
import hmac
import html
from html.parser import HTMLParser
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

from . import __version__, data, runner, settings

INTERVAL = re.compile(r"^(\d+)([mhd])$")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")
EXPECT = {"html", "pdf", "docx", "xlsx", "csv", "text"}
CHALLENGE = re.compile(r"captcha|cf-chl|Just a moment|Access Denied|aws-waf|Request blocked|Attention Required", re.I)
USER_AGENT = "fleetwatch/%s (+https://github.com/daniel-pittman/fleetwatch)" % __version__


def interval(w):
    m = INTERVAL.fullmatch(str(w.get("every", "1d")))
    if not m:
        raise ValueError("every must be 15m through 30d, for example 1d")
    seconds = int(m[1]) * {"m": 60, "h": 3600, "d": 86400}[m[2]]
    if not 900 <= seconds <= 30 * 86400:
        raise ValueError("every must be 15m through 30d, for example 1d")
    return seconds


def _path(path, label):
    if not isinstance(path, str) or not os.path.isabs(path) or path == os.path.sep:
        raise ValueError("%s must be an absolute file path in the session's folders" % label)
    if os.path.isdir(path):
        raise ValueError("%s must name a file, not a folder" % label)
    canonical = os.path.realpath(path)
    if any(part.startswith(".") for candidate in (path, canonical)
           for part in Path(candidate).parts if part not in (".", "..")):
        raise ValueError("%s cannot contain a dotfile or dot-folder component" % label)
    forbidden = [settings.config_dir(), settings.state_dir(), settings.data_dir(),
                 os.path.join(os.path.expanduser("~"), ".claude")]
    if any(_within(canonical, root) for root in forbidden):
        raise ValueError("%s cannot be inside fleetwatch or Claude folders" % label)


def _never(path):
    from .memory import doc_corpus
    from . import index_cli
    return doc_corpus.never_index_hit(Path(path).parts, index_cli._private_path_re())


def _within(path, root, *, refusal=False):
    path, root = os.path.realpath(path), os.path.realpath(root)
    if refusal and sys.platform in ("darwin", "win32"):
        path, root = path.casefold(), root.casefold()
    return path == root or path.startswith(root + os.sep)


def _symlink_aliases(canonical, selection, case_sensitive):
    """Yield in-root folder-symlink aliases for `canonical` that can satisfy `selection`."""
    from .memory import doc_corpus
    globs = []
    for g in selection.file_includes:
        parts = g.split("/")
        last = parts[-1]
        if last == "**" or doc_corpus.glob_regex(last, case_sensitive=case_sensitive).match(canonical.name):
            if "**" in parts or len(parts) > 1:
                globs.append((parts, [None if p == "**" else doc_corpus.glob_regex(p, case_sensitive=case_sensitive)
                                      for p in parts]))
    if not globs:
        return
    root = selection.root
    root_str = str(root)
    for folder, dirs, _files in os.walk(root, followlinks=False):
        rel_folder = Path() if folder == root_str else Path(folder).relative_to(root)
        depth = len(rel_folder.parts)
        keep = []
        for name in dirs:
            if name in doc_corpus.SKIP_DIRS or name.startswith("."):
                continue
            rel_dir = rel_folder / name
            if (doc_corpus.excluded_by(rel_dir, selection.exclude_res) or
                    doc_corpus.never_index_hit(selection.base.absolute().parts + rel_dir.parts,
                                               selection.private_re, is_file=False, allow=selection.allow)):
                continue
            can_link = False
            can_descend = False
            for parts, part_res in globs:
                if "**" in parts[:depth + 1]:
                    can_link = True
                    can_descend = True
                    break
                if depth < len(parts) - 1 and part_res[depth].match(name):
                    can_link = True
                    if "**" in parts[depth + 1:] or depth < len(parts) - 2:
                        can_descend = True
            if not can_link:
                continue
            link = Path(folder) / name
            if link.is_symlink():
                target = Path(os.path.realpath(link))
                if _within(canonical, target, refusal=True):
                    suffix = str(canonical)[len(str(target)):].lstrip(os.sep)
                    yield link / suffix
            elif can_descend:
                keep.append(name)
        dirs[:] = keep


def _listed_paths(canonical, selection, case_sensitive):
    """Include paths listed through existing in-root folder symlinks."""
    yield canonical
    yield from _symlink_aliases(canonical, selection, case_sensitive)


def _selected_by(path, name, entry):
    from .memory import doc_corpus
    from . import index_cli
    canonical = Path(os.path.realpath(path))
    case_sensitive = sys.platform not in ("darwin", "win32")
    if entry.get("kind") == "plain":
        import glob
        for pattern in entry.get("sources") or []:
            expanded = os.path.expanduser(pattern)
            prefix = re.split(r"[*?\[]", expanded, 1)[0]
            canonical_pattern = (os.path.realpath(prefix.rstrip(os.sep)) +
                                 (os.sep if prefix.endswith(os.sep) else "") + expanded[len(prefix):])
            match = (_within(canonical, expanded, refusal=True) if not glob.has_magic(expanded) else
                     any(doc_corpus.glob_regex(canonical_pattern, case_sensitive=case_sensitive).match(
                         str(candidate).lstrip(os.sep)) for candidate in (canonical, *canonical.parents)))
            if match and not any(part in entry.get("skip_dirs", []) for part in canonical.parts):
                return name
        return None
    for spec in entry.get("docs") or []:
        if not isinstance(spec, dict) or not spec.get("path"):
            continue
        selection = doc_corpus._DocSelection(spec, index_cli._private_path_re())
        if not _within(canonical, selection.root, refusal=True):
            continue
        opts = dict(doc_corpus.DEFAULT_OPTS, **(entry.get("doc_options") or {}))
        if canonical.suffix.lower() not in doc_corpus.supported_exts(opts):
            continue
        include_res = [doc_corpus.glob_regex(g, case_sensitive=case_sensitive) for g in selection.file_includes]
        for listed in _listed_paths(canonical, selection, case_sensitive):
            rel = Path(str(listed)[len(str(selection.root)) + 1:])
            if (selection.never_hit(rel, canonical) or
                    any(part in doc_corpus.SKIP_DIRS or part.startswith(".") for part in rel.parts) or
                    doc_corpus.excluded_by(rel, selection.exclude_res)):
                continue
            if any(rx.match(rel.as_posix()) for rx in include_res):
                return name
    return None


def _registry_check(w, sid=None, session_name=None):
    from . import indexes
    try:
        reg = indexes.load_registry()
        protected = indexes.refresh().SETTINGS.protected_groups
    except (OSError, indexes.IndexesError, ImportError) as e:
        raise ValueError("cannot verify index registry: %s" % e) from e
    dests = [w["dest"]] + ([w["text"]] if w.get("text") else [])
    if w.get("follow"):
        dests += [w["follow"]["dest"]] + ([w["follow"]["text"]] if w["follow"].get("text") else [])
    entries = indexes.all_entries(reg)
    own_roots = []
    owned = set(indexes.owned_by(reg, session_name, sid)) if sid else set()
    if sid:
        for name in owned:
            entry = entries.get(name) or {}
            for d in entry.get("docs") or []:
                if isinstance(d, dict) and d.get("path"):
                    root = os.path.realpath(os.path.expanduser(d["path"]))
                    own_roots.append(root)
    if sid and (not own_roots or any(not any(_within(p, root) for root in own_roots)
                                    for p in dests)):
        raise ValueError("source files must be inside this session's own folders")
    for name, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        if name in owned and indexes.is_protected(entry.get("group"), protected):
            raise ValueError("sources cannot be declared by a protected-group session")
        docs = [os.path.realpath(os.path.expanduser(d.get("path", ""))) for d in entry.get("docs", [])
                if isinstance(d, dict) and d.get("path")]
        history_root = os.path.realpath(os.path.join(settings.state_dir(), "sources"))
        if any(_within(history_root, root, refusal=True) or _within(root, history_root, refusal=True)
               for root in docs):
            raise ValueError("source history state folder overlaps an index folder")
        plain_roots = []
        for pattern in entry.get("sources") or []:
            expanded = os.path.expanduser(pattern)
            prefix = re.split(r"[*?\[]", expanded, 1)[0]
            plain_roots.append(os.path.dirname(prefix) if prefix != expanded else prefix)
        if any(_within(history_root, root, refusal=True) or _within(root, history_root, refusal=True)
               for root in plain_roots):
            raise ValueError("source history state folder overlaps a plain index source")
        in_docs = (any(_within(p, root, refusal=True) for p in dests for root in docs) or
                   entry.get("kind") == "plain" and any(_selected_by(p, name, entry) for p in dests))
        if in_docs and indexes.is_protected(entry.get("group"), protected):
            raise ValueError("source files cannot be in a protected group's index folders")
        if in_docs and sid and name not in owned:
            raise ValueError("source files must be in this session's own folders")
        if (w.get("index") is False or w.get("sensitive")) and any(_selected_by(p, name, entry) for p in dests):
            raise ValueError("source path would be indexed by %s" % name)
    if w.get("index", True):
        targets = [w.get("text") or w["dest"]]
        if w.get("follow"):
            targets.append(w["follow"].get("text") or w["follow"]["dest"])
        for target in targets:
            if not any(_selected_by(target, name, entry) for name, entry in entries.items()
                       if isinstance(entry, dict)):
                raise ValueError("no index includes %s; set index: false or add an include" % target)


def validate(w, sid=None, session_name=None):
    """Reject malformed or unsafe declarations with format guidance."""
    try:
        if not isinstance(w.get("label"), str) or not LABEL.fullmatch(w["label"]):
            raise ValueError("label must be a unique name using letters, digits, _ or -")
        u = urlparse(w.get("url", ""))
        if (u.scheme not in ("http", "https") or not u.netloc or u.username or u.password or
                any(c.isspace() or ord(c) < 32 for c in w["url"])):
            raise ValueError("url must be an http(s) URL")
        interval(w)
        method = w.get("method", "curl")
        if method not in ("curl", "browser"):
            if not isinstance(method, str) or not re.fullmatch(r"script:[A-Za-z0-9_-]+", method):
                raise ValueError("method must be curl, browser, or script:NAME from settings.toml [watch.fetchers]")
            if sid:
                fetchers = (settings.load().get("watch") or {}).get("fetchers") or {}
                path = fetchers.get(method[7:]) if isinstance(fetchers, dict) else None
                if not isinstance(path, str) or not os.path.isabs(path):
                    raise ValueError("script:NAME must resolve to an absolute path in settings.toml [watch.fetchers]")
        for key in ("dest", "text"):
            if key == "dest" or w.get(key) is not None:
                _path(w.get(key), key)
        if w.get("dest") == w.get("text"):
            raise ValueError("text must be a different path from dest")
        if w.get("expect", "html") not in EXPECT:
            raise ValueError("expect must be html, pdf, docx, xlsx, csv, or text")
        if w.get("extract") is not None and not (w["extract"] in ("main", "article", "body") or
                                                   re.fullmatch(r"#[A-Za-z][A-Za-z0-9_-]*", str(w["extract"]))):
            raise ValueError("extract must be main, article, body, or #id")
        if w.get("ignore") is not None:
            if not isinstance(w["ignore"], list) or not all(isinstance(x, str) for x in w["ignore"]):
                raise ValueError("ignore must be a list of regex strings")
            for x in w["ignore"]:
                re.compile(x)
        for key in ("index", "sensitive"):
            if key in w and not isinstance(w[key], bool):
                raise ValueError("%s must be true or false" % key)
        if w.get("sensitive") and w.get("index", True):
            raise ValueError("sensitive sources require index: false")
        if w.get("sensitive") and w.get("text"):
            raise ValueError("sensitive sources store a copy only at dest; omit text")
        if "downloads_approved" in w:
            raise ValueError("downloads_approved belongs in settings.toml [watch.downloads], keyed by label and URL")
        for key in ("from", "until"):
            if w.get(key) is not None:
                datetime.strptime(w[key], "%Y-%m-%d")
        if w.get("from") and w.get("until") and w["from"] > w["until"]:
            raise ValueError("from must be on or before until")
        if w.get("hours") is not None and not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d-(?:[01]\d|2[0-3]):[0-5]\d", str(w["hours"])):
            raise ValueError("hours must be HH:MM-HH:MM")
        if w.get("hours") and w["hours"].split("-")[0] >= w["hours"].split("-")[1]:
            raise ValueError("hours must start before they end")
        if w.get("days") is not None and w["days"] not in ("mon-fri", "all"):
            raise ValueError("days must be mon-fri or all")
        if w.get("rows_key") is not None and (w.get("expect") not in ("csv", "xlsx") or not isinstance(w["rows_key"], str)):
            raise ValueError("rows_key requires expect: csv or xlsx and a column name or letter")
        if w.get("sheet") is not None and not isinstance(w["sheet"], str):
            raise ValueError("sheet must be a tab name")
        if w.get("sheet") is not None and w.get("expect") != "xlsx":
            raise ValueError("sheet requires expect: xlsx")
        follow = w.get("follow")
        if w.get("sensitive") and follow:
            raise ValueError("sensitive sources cannot follow links; store a copy only at dest")
        if follow is not None:
            if not isinstance(follow, dict) or set(follow) - {"link", "dest", "text", "exclude"} or not isinstance(follow.get("link"), str):
                raise ValueError("follow must be {link: REGEX, dest: PATH, text: PATH, exclude: REGEX or [REGEX]}")
            try:
                re.compile(follow["link"])
            except re.error as e:
                raise ValueError("follow.link must be a valid regex: %s" % e) from None
            exclude = follow.get("exclude")
            if exclude is not None:
                if isinstance(exclude, str):
                    exclude_pats = [exclude]
                elif isinstance(exclude, list) and all(isinstance(x, str) for x in exclude):
                    exclude_pats = exclude
                else:
                    raise ValueError("follow.exclude must be a regex string or list of regex strings")
                for x in exclude_pats:
                    if not x:
                        raise ValueError("follow.exclude must be a non-empty regex string or list of non-empty regex strings")
                    try:
                        re.compile(x)
                    except re.error as e:
                        raise ValueError("follow.exclude must be a valid regex: %s" % e) from None
            _path(follow.get("dest"), "follow.dest")
            if follow.get("text") is not None:
                _path(follow["text"], "follow.text")
            if len(set([w["dest"], *([w["text"]] if w.get("text") else []), follow["dest"],
                        *([follow["text"]] if follow.get("text") else [])])) != (2 + bool(w.get("text")) + bool(follow.get("text"))):
                raise ValueError("follow paths must be different from dest and text")
        for p in [w["dest"]] + ([w["text"]] if w.get("text") else []):
            if sid and w.get("index", True) and _never(p):
                raise ValueError("index: true cannot write into a never-index folder or file")
        if sid and follow and w.get("index", True):
            for p in [follow["dest"]] + ([follow["text"]] if follow.get("text") else []):
                if _never(p):
                    raise ValueError("index: true cannot write follow into a never-index folder or file")
        if sid:
            _registry_check(w, sid, session_name)
    except (TypeError, KeyError, re.error) as e:
        raise ValueError("source needs label, http(s) url, and absolute dest; check source keys: %s" % e) from None
    except ValueError as e:
        raise ValueError("bad source: %s" % e) from None
    except Exception as e:
        raise ValueError("bad source: validation unavailable (%s: %s)" % (type(e).__name__, e)) from None


class Region(HTMLParser):
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param",
            "source", "track", "wbr"}
    HIDDEN = {"script", "style", "template", "noscript"}
    BLOCK = {"article", "blockquote", "br", "div", "h1", "h2", "h3", "h4", "h5", "h6", "hr",
             "li", "main", "ol", "p", "section", "table", "td", "th", "tr", "ul", "dt", "dd"}
    IMPLIED = {"p": {"p"}, "li": {"li"}, "dt": {"dt", "dd"}, "dd": {"dt", "dd"},
               "option": {"option"}, "tr": {"tr"}, "td": {"td", "th"}, "th": {"td", "th"},
               "thead": {"thead", "tbody"}, "tbody": {"thead", "tbody"}}

    def __init__(self, wanted):
        super().__init__(convert_charrefs=True)
        self.wanted = wanted
        self.stack = []
        self.parts = []
        self.found = False
        self.hidden = 0

    def _break(self):
        if self.parts and self.parts[-1] != "\n":
            self.parts.append("\n")

    def _close(self, tag):
        if tag in self.BLOCK and self.stack and not self.hidden:
            self._break()
        if tag in self.HIDDEN:
            self.hidden -= 1

    def handle_starttag(self, tag, attrs):
        if self.stack:
            close = self.IMPLIED.get(tag, set())
            for i in range(len(self.stack) - 1, 0, -1):
                if self.stack[i] in close:
                    while len(self.stack) > i:
                        self._close(self.stack.pop())
                    break
            if tag in self.BLOCK and not self.hidden:
                self._break()
            if tag not in self.VOID:
                self.stack.append(tag)
                if tag in self.HIDDEN:
                    self.hidden += 1
            elif tag == "br":
                self._break()
        elif (tag == self.wanted or (self.wanted.startswith("#") and dict(attrs).get("id") == self.wanted[1:])) and not self.found:
            self.found = True
            self.stack = [tag]

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in self.stack:
            while self.stack:
                popped = self.stack.pop()
                self._close(popped)
                if popped == tag:
                    break

    def handle_data(self, text):
        if self.stack and not self.hidden:
            self.parts.append(text)

    def value(self):
        return html.unescape("".join(self.parts)).strip()


def extract(raw, w):
    expect = w.get("expect", "html")
    if expect == "html":
        page = raw.decode("utf-8", "replace")
        choices = [w["extract"]] if w.get("extract") else ["main", "article", "body"]
        for wanted in choices:
            p = Region(wanted)
            p.feed(page)
            if p.found:
                return p.value()
        raise ValueError("expected html region is missing")
    if expect in ("pdf", "docx", "xlsx"):
        marker = b"%PDF-" if expect == "pdf" else b"PK"
        if not raw.startswith(marker):
            raise ValueError("expected %s marker is missing" % expect)
        from .memory import doc_corpus
        suffix = "." + expect
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ("source" + suffix)
            path.write_bytes(raw)
            return doc_corpus.to_markdown(path)
    if expect == "csv" and raw.lstrip().lower().startswith((b"<html", b"<!doctype")):
        raise ValueError("expected csv marker is missing")
    return raw.decode("utf-8", "replace")


def normalize(text, w):
    text = re.sub(r'data-cfemail\s*=\s*["\'][^"\']*["\']', "", text, flags=re.I)
    text = re.sub(r'/cdn-cgi/l/email-protection#[^\s"\']+', "", text, flags=re.I)
    text = re.sub(r'\b(?:nonce|_wpnonce)\s*=\s*["\']?[^\s"\'&>]+', "", text, flags=re.I)
    text = re.sub(r'([?&])(?:ver|v|cb|cache|cachebuster|cachebust|t|ts|timestamp|rnd|random|_)=([^\s&"\']+)', r'\1', text, flags=re.I)
    text = re.sub(r'([?&])(?:sid|session|sessionid)=([^\s&"\']+)', r'\1', text, flags=re.I)
    for pat in w.get("ignore") or []:
        text = re.sub(pat, "", text)
    return "\n".join(" ".join(line.split()) for line in text.splitlines() if line.strip())


def fetch(w, fetcher=None):
    """Return (HTTP status, bytes), using a test fetcher when supplied."""
    if fetcher:
        return fetcher(w["url"])
    method = w.get("method", "curl")
    header_path = None
    if method.startswith("script:"):
        path = (settings.load().get("watch") or {}).get("fetchers", {})[method[7:]]
        cmd = [path, w["url"]]
    elif shutil.which("curl"):
        fd, header_path = tempfile.mkstemp(prefix="fleetwatch-headers-")
        os.close(fd)
        cmd = ["curl", "-L", "--max-redirs", "5", "--fail-with-body", "-sS", "--max-time", "90",
               "-A", USER_AGENT, "-D", header_path,
               "-w", "\n%{http_code} %{size_download} %{url_effective}", w["url"]]
    elif shutil.which("wget"):
        cmd = ["wget", "--server-response", "-O", "-", "--timeout=90",
               "--user-agent=" + USER_AGENT, w["url"]]
    else:
        raise OSError("curl and wget are unavailable")
    try:
        result = runner.run(cmd, capture_output=True, timeout=90, stdin=subprocess.DEVNULL)
        headers = Path(header_path).read_bytes() if header_path else b""
    finally:
        if header_path:
            os.unlink(header_path)
    if result.returncode and method.startswith("script:"):
        raise OSError("registered fetcher failed")
    if cmd[0] == "curl":
        body, sep, trailer = result.stdout.rpartition(b"\n")
        fields = trailer.split(b" ", 2)
        if not sep or not fields[0].isdigit():
            raise OSError("curl did not return an HTTP status")
        code = int(fields[0])
        if code in (403, 404, 410, 429):
            return code, b""
        if result.returncode:
            raise OSError("curl transfer failed (exit %d)" % result.returncode)
        if len(fields) > 1 and int(float(fields[1])) != len(body):
            raise OSError("curl byte count differs from downloaded body")
        blocks = re.split(rb"\r?\n\r?\n", headers)
        final = next((block for block in reversed(blocks) if block.startswith(b"HTTP/")), b"")
        lengths = re.findall(rb"(?im)^content-length:\s*(\d+)\s*$", final)
        if lengths and int(lengths[-1]) != len(body):
            raise OSError("Content-Length differs from downloaded body")
        if len(fields) > 2 and w.get("_follow_host") and urlparse(fields[2].decode()).netloc != w["_follow_host"]:
            raise RedirectedOffHost("redirected off host")
        return code, body
    if cmd[0] == "wget":
        codes = re.findall(rb"\bHTTP/\S+\s+(\d{3})\b", result.stderr or b"")
        if codes:
            code = int(codes[-1])
            if code in (403, 404, 410, 429):
                return code, b""
            if result.returncode:
                raise OSError("wget transfer failed (exit %d)" % result.returncode)
            return code, result.stdout
    if result.returncode:
        raise OSError("fetch failed")
    return 200, result.stdout


class RedirectedOffHost(OSError):
    pass


def due(w, ws, now, force=False):
    if ws.get("state") == "needs-signin":
        return False
    if force:
        return True
    if now < (data.to_epoch(ws.get("retry_at")) or 0):
        return False
    day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    if w.get("from") and day < w["from"] or w.get("until") and day > w["until"]:
        return False
    if w.get("days") == "mon-fri" and datetime.fromtimestamp(now).weekday() >= 5:
        return False
    if w.get("hours"):
        start, end = w["hours"].split("-")
        hour = datetime.fromtimestamp(now).strftime("%H:%M")
        if not start <= hour <= end:
            return False
    child = ws.get("child") if isinstance(ws.get("child"), dict) else None
    if w.get("follow") and child:
        if child.get("retarget_pending") and now >= (data.to_epoch(child.get("retry_at")) or 0):
            return True
        if child.get("flag") == "collision" and ws.get("follow_spec_hash") != _follow_spec_hash(w):
            return True
    return now - (data.to_epoch(ws.get("fetched_at")) or 0) >= interval(w)


def download_approved(w):
    try:
        table = (settings.load().get("watch") or {}).get("downloads") or {}
    except (OSError, ValueError):
        return False
    return isinstance(table, dict) and table.get(w["label"]) == w["url"]


def _atomic_bytes(path, content):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=p.parent, prefix=".fleetwatch-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
        if p.exists():
            os.chmod(name, p.stat().st_mode & 0o777)
        os.replace(name, p)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _publish_outputs(w, raw, text):
    outputs = [(Path(w["dest"]), raw)]
    if w.get("text"):
        outputs.append((Path(w["text"]), text.encode()))
    stages = []
    originals = [(path.read_bytes(), path.stat().st_mode & 0o777) if path.exists() else None
                 for path, _ in outputs]
    try:
        for (path, content), original in zip(outputs, originals):
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, stage = tempfile.mkstemp(dir=path.parent, prefix=".fleetwatch-")
            with os.fdopen(fd, "wb") as fh:
                fh.write(content)
            if original:
                os.chmod(stage, original[1])
            stages.append(stage)
        published = 0
        try:
            for (path, _), stage in zip(outputs, stages):
                os.replace(stage, path)
                published += 1
        except OSError:
            for (path, _), original in zip(outputs[:published], originals[:published]):
                if original:
                    _atomic_bytes(path, original[0])
                    os.chmod(path, original[1])
                else:
                    path.unlink(missing_ok=True)
            raise
    finally:
        for stage in stages:
            if os.path.exists(stage):
                os.unlink(stage)


def _history_dir(sid, label):
    from . import watches
    if not isinstance(sid, str) or not watches.SID.fullmatch(sid) or \
            not isinstance(label, str) or not LABEL.fullmatch(label):
        raise ValueError("history needs a session id and source label")
    return Path(settings.state_dir()) / "sources" / sid / label


def _log(history, row):
    history.mkdir(parents=True, exist_ok=True)
    with (history / "changes.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")


def _rows(raw, w):
    if not w.get("rows_key"):
        return None
    if w.get("expect") == "csv":
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig", "replace")))
        head = list(reader.fieldnames or [])
        rows = list(reader)
    else:
        from openpyxl import load_workbook
        book = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        sheet = book[w["sheet"]] if w.get("sheet") else book.active
        values = sheet.values
        head = [str(v or "") for v in next(values)]
        rows = [dict(zip(head, row)) for row in values]
        book.close()
    key = w["rows_key"]
    if len(key) == 1 and key.isalpha() and key not in head:
        col = ord(key.upper()) - 65
        key = head[col] if col < len(head) else key
    if key not in head:
        raise ValueError("rows_key column is missing")
    keys = [str(row.get(key, "")) for row in rows if row.get(key) not in (None, "")]
    if len(keys) != len(set(keys)):
        raise ValueError("rows_key values must be unique")
    return keys


def _cursor_secret():
    folder = Path(settings.state_dir())
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "source-cursor.key"
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(os.urandom(32))
        except FileExistsError:
            pass
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        if os.fstat(fd).st_mode & 0o077:
            raise OSError("source cursor key has unsafe permissions")
        secret = os.read(fd, 64)
        if len(secret) != 32:
            raise OSError("source cursor key is incomplete")
        return secret
    finally:
        os.close(fd)


def _cursor(key):
    return hmac.new(_cursor_secret(), key.encode(), hashlib.sha256).hexdigest()


def _refresh_file(target, sid, indexer, session_name=None, ws=None):
    if indexer:
        indexer(target)
        return True
    from . import indexes
    reg = indexes.load_registry()
    names = [name for name, entry in indexes.all_entries(reg).items()
             if _selected_by(target, name, entry)]
    if not names:
        raise ValueError("no index selects the stored source file")
    for name in names:
        marker = indexes.refresh().ROOT / name / "state" / "refresh_requested"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    if ws is not None:
        ws["refresh_requested"] = names
    return False


def process(w, ws, sid, now, raw=None, status=200, fetcher=None, indexer=None, session_name=None,
            capture=None, hold_on_change=False):
    """Run the same validation and storage pipeline for a fetch or a browser hand-off."""
    from . import watches
    if session_name is not None:
        validate(w, sid, session_name)
    reason = None
    if raw is None:
        try:
            status, raw = fetch(w, fetcher)
        except RedirectedOffHost:
            status, raw = 403, b""
            reason = "redirected off host"
        except (OSError, subprocess.TimeoutExpired) as e:
            status, raw = 0, b""
            reason = str(e) or "fetch failed"
    if capture is not None:
        capture.append(raw)
    outcome = "gone" if status in (404, 410) else "blocked" if status in (403, 429) else "failed" if status != 200 else None
    if outcome is None and w.get("expect", "html") == "html":
        page = raw.decode("utf-8", "replace")
        choices = [w["extract"]] if w.get("extract") else ["main", "article"]
        region_present = False
        for wanted in choices:
            region = Region(wanted)
            region.feed(page)
            region_present |= region.found
        if not region_present:
            title = re.search(r"<title\b[^>]*>(.*?)</title>", page, re.I | re.S)
            visible = Region("body")
            visible.feed(page)
            first = visible.value()[:500] if visible.found else re.sub(r"<[^>]+>", " ", page)[:500]
            if CHALLENGE.search((title.group(1) if title else "") + " " + first):
                outcome = "blocked"
    try:
        if outcome is None:
            text = extract(raw, w)
            normalized = normalize(text, w)
    except Exception as e:
        outcome = "invalid"
        reason = str(e) or "invalid source content"
    if outcome:
        ws["state"] = outcome
        ws["flag"] = outcome
        if reason:
            ws["reason"] = reason
        else:
            ws.pop("reason", None)
        ws["retry_at"] = watches.iso(now + min(interval(w), 3600))
        if outcome in ("gone", "blocked"):
            ws["fetched_at"] = watches.iso(now)
        if isinstance(ws.get("child"), dict):
            ws["child"].pop("retarget_pending", None)
        return outcome
    try:
        keys = _rows(raw, w)
    except Exception as e:
        ws["state"] = "invalid"
        ws["flag"] = "invalid"
        ws["reason"] = str(e) or "rows unavailable"
        ws["retry_at"] = watches.iso(now + min(interval(w), 3600))
        if isinstance(ws.get("child"), dict):
            ws["child"].pop("retarget_pending", None)
        return "invalid"
    cursors = [_cursor(key) for key in keys] if keys is not None else None
    prior_cursor = ws.get("last_cursor")
    new_keys = (cursors[cursors.index(prior_cursor) + 1:] if prior_cursor in cursors else cursors) if cursors is not None else None
    digest = hashlib.sha256(("\n".join(cursors) if cursors is not None else normalized).encode()).hexdigest()
    previous = Path(w["dest"]).read_bytes() if Path(w["dest"]).is_file() else None
    old_hash = ws.get("hash")
    if old_hash is None and previous is not None:
        try:
            prior_keys = _rows(previous, w)
            basis = "\n".join(_cursor(key) for key in prior_keys) if prior_keys is not None else \
                normalize(extract(previous, w), w)
            old_hash = hashlib.sha256(basis.encode()).hexdigest()
        except (ValueError, OSError, RuntimeError, ImportError, KeyError, StopIteration):
            old_hash = None
    outputs_exist = all(Path(p).is_file() for p in [w["dest"]] + ([w["text"]] if w.get("text") else []))
    same = old_hash == digest and not new_keys
    if hold_on_change and not same:
        return "retargeted"
    ws.pop("reason", None)
    def mark_success():
        ws["fetched_at"] = watches.iso(now)
        ws["due"] = False
        ws.pop("due_since", None)
        ws.pop("overdue", None)
        ws.pop("retry_at", None)
    if w.get("sensitive"):
        existing_history = _history_dir(sid, w["label"])
        if existing_history.exists():
            shutil.rmtree(existing_history)
    ws.pop("last_key", None)
    ws.pop("rows_past", None)
    state = "unchanged" if same else "changed" if old_hash else "new"
    if state == "unchanged":
        restored = not outputs_exist
        if restored:
            if session_name is not None:
                validate(w, sid, session_name)
            try:
                _publish_outputs(w, raw, text)
            except OSError as e:
                ws.update(state="failed", flag="failed", reason="could not publish source outputs: %s" % e)
                ws["retry_at"] = watches.iso(now + min(interval(w), 3600))
                if isinstance(ws.get("child"), dict):
                    ws["child"].pop("retarget_pending", None)
                return "failed"
        mark_success()
        ws["state"] = state
        ws["hash"] = digest
        ws["size"] = len(raw)
        # A fresh good copy ends the standing problems, but a change the owner has not acked stays flagged.
        if ws.get("flag") not in ("new", "changed"):
            ws["flag"] = None
        ws["rows_new"] = 0
        if w.get("index", True) and (restored or ws.get("index_pending")):
            if restored:
                ws["index_pending"] = True
            try:
                if restored or indexer:
                    ws["index_pending"] = not _refresh_file(w.get("text") or w["dest"], sid, indexer,
                                                             session_name, ws)
                elif ws.get("refresh_requested"):
                    from . import indexes
                    ws["index_pending"] = any((indexes.refresh().ROOT / name / "state" /
                                               "refresh_requested").exists() for name in ws["refresh_requested"])
                if not ws.get("index_pending"):
                    ws.pop("refresh_requested", None)
            except (OSError, ValueError, RuntimeError, ImportError, SystemExit):
                pass
        return state
    old_raw = previous
    try:
        old_text = normalize(extract(old_raw, w), w) if old_raw is not None else ""
    except (ValueError, OSError, RuntimeError):
        old_text = ""
    if session_name is not None:
        validate(w, sid, session_name)
    try:
        _publish_outputs(w, raw, text)
    except OSError as e:
        ws.update(state="failed", flag="failed", reason="could not publish source outputs: %s" % e)
        ws["retry_at"] = watches.iso(now + min(interval(w), 3600))
        if isinstance(ws.get("child"), dict):
            ws["child"].pop("retarget_pending", None)
        return "failed"
    mark_success()
    history = _history_dir(sid, w["label"])
    if not w.get("sensitive"):
        if old_raw is not None and old_hash:
            stamp = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H%M%S")
            stem = stamp + "-" + old_hash[:8]
            raw_ext = Path(w["dest"]).suffix or ".raw"
            if raw_ext.lower() in (".txt", ".diff"):
                raw_ext = ".raw" + raw_ext
            _atomic_bytes(history / (stem + raw_ext), old_raw)
            _atomic_bytes(history / (stem + ".txt"), old_text.encode())
            diff = ("%d new rows since the last fetch\n" % len(new_keys)
                    if keys is not None else
                    "".join(difflib.unified_diff((old_text + "\n").splitlines(True),
                                                (normalized + "\n").splitlines(True),
                                                fromfile="previous", tofile="current")))
            _atomic_bytes(history / (stem + ".diff"), diff.encode())
        _log(history, {"time": watches.iso(now), "state": state, "hash": digest, "size": len(raw)})
    if keys is not None:
        ws["rows_new"] = len(new_keys)
        ws["last_cursor"] = cursors[-1] if cursors else prior_cursor
    ws.update(state=state, flag=state, changed_at=watches.iso(now), hash=digest, size=len(raw))
    ws.setdefault("events", []).append({"state": state, "time": watches.iso(now), "hash": digest,
                                          **({"rows_new": len(new_keys)} if keys is not None else {})})
    ws["events"] = ws["events"][-50:]
    if w.get("index", True):
        target = w.get("text") or w["dest"]
        ws["index_pending"] = True
        try:
            ws["index_pending"] = not _refresh_file(target, sid, indexer, session_name, ws)
        except (OSError, ValueError, RuntimeError, ImportError, SystemExit):
            pass
    return state


def child_watch(parent, url=None):
    """The fixed destination and inherited method for a landing page's linked child."""
    spec = parent["follow"]
    ext = Path(spec["dest"]).suffix.lower().lstrip(".")
    child = {"kind": "source", "label": parent["label"][:92] + "-follow",
             "url": url or parent["url"], "dest": spec["dest"],
             "expect": ext if ext in EXPECT else parent.get("expect", "text"),
             "index": parent.get("index", True),
             "method": parent.get("method", "curl"), "sensitive": parent.get("sensitive", False)}
    if parent.get("_follow_host"):
        child["_follow_host"] = parent["_follow_host"]
    if spec.get("text"):
        child["text"] = spec["text"]
    return child


def _follow_excludes(spec):
    exclude = spec.get("exclude")
    if exclude is None:
        return []
    return [exclude] if isinstance(exclude, str) else list(exclude)


def _follow_spec_hash(w):
    spec = w.get("follow")
    if not spec:
        return None
    payload = json.dumps({"link": spec.get("link"), "exclude": _follow_excludes(spec)}, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def follow_candidate(w, page):
    """Return the first matching same-host URL from a landing page."""
    spec = w.get("follow")
    if not spec:
        return None
    page_text = (page.decode("utf-8", "replace") if isinstance(page, bytes) else
                 Path(w["dest"]).read_text(encoding="utf-8", errors="replace"))
    links = re.findall(r'<a\b[^>]*href=["\']([^"\']+)["\']', page_text, re.I)
    origin = urlparse(w["url"])
    excludes = _follow_excludes(spec)
    for raw_href in links:
        href = html.unescape(raw_href)
        resolved = urljoin(w["url"], href)
        parsed = urlparse(resolved)
        if parsed.netloc != origin.netloc or parsed.scheme not in ("http", "https"):
            continue
        path_query = parsed.path + ("?" + parsed.query if parsed.query else "")
        if any(re.search(pat, href) or re.search(pat, path_query) or ("://" in pat and re.search(pat, resolved))
               for pat in excludes):
            continue
        if re.search(spec["link"], href):
            return resolved
    return None


# Query keys a site stamps on a link per render. They name the same document, so a change in them is not a new
# follow target; leaving them in would hold every run at `retargeted`. `v` and `ver` are kept: on a document link
# they can select a different version.
_LINK_NOISE_KEYS = {"cb", "cache", "cachebuster", "cachebust", "t", "ts", "timestamp", "rnd", "random", "_",
                    "sid", "session", "sessionid"}


def _link_identity(link):
    parsed = urlparse(link)
    query = urlencode([(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
                       if k.lower() not in _LINK_NOISE_KEYS])
    return urlunparse(parsed._replace(query=query, fragment=""))


def _url_filename(url):
    parsed = urlparse(url)
    name = os.path.basename(parsed.path.rstrip("/"))
    return data.clean(name or parsed.path or url).strip()


def _target_names(new_url, old_url):
    new_name = _url_filename(new_url)
    if not old_url:
        return new_name, "previous target"
    old_name = _url_filename(old_url)
    if new_name != old_name:
        return new_name, old_name
    new_p, old_p = urlparse(new_url), urlparse(old_url)
    new_path = data.clean(new_p.path + ("?" + new_p.query if new_p.query else "")).strip()
    old_path = data.clean(old_p.path + ("?" + old_p.query if old_p.query else "")).strip()
    if new_path != old_path:
        return new_path, old_path
    return data.clean(new_url).strip(), data.clean(old_url).strip()


def _link_hash(link):
    return hashlib.sha256(_link_identity(link).encode()).hexdigest()


def _target_accepted(child_state, link):
    accepted = child_state.get("accepted_target_url")
    return isinstance(accepted, str) and bool(accepted) and _link_hash(accepted) == _link_hash(link)


def _flag_retargeted(w, child_state, link):
    old_url = child_state.get("target_url")
    new_name, old_name = _target_names(link, old_url)
    reason = ("now links %s, was %s: run fleetwatch watch ack %s to accept the new target"
              % (new_name, old_name, w["label"]))
    child_state.update(state="retargeted", flag="retargeted", reason=reason,
                       pending_target_url=link, due=False)
    if w.get("method") == "browser":
        child_state["method"] = "browser"
    else:
        child_state.pop("method", None)
    child_state.pop("accepted_target_url", None)
    child_state.pop("retarget_pending", None)
    return "retargeted"


def is_retargeted(ws, link):
    """Whether link resolves to a different target than the child's stored or accepted target."""
    if not link or not isinstance(ws, dict):
        return False
    child = ws.get("child") if isinstance(ws.get("child"), dict) else {}
    if _target_accepted(child, link):
        return False
    stored_url = child.get("target_url")
    if isinstance(stored_url, str) and stored_url:
        return _link_hash(stored_url) != _link_hash(link)
    return False


def record_target(ws, child_state, link):
    """Record link as the stored target URL for a follow child and clear pending retarget state."""
    child_state["target_url"] = link
    child_state.pop("pending_target_url", None)
    child_state.pop("accepted_target_url", None)
    child_state.pop("retarget_pending", None)
    ws["follow_link_hash"] = _link_hash(link)
    ws.pop("link_changed", None)


def follow(w, ws, sid, now, fetcher=None, indexer=None, session_name=None, page=None,
           child_payload=None, child_reason=None, collision=None, skip_fetch=False):
    """Commit a matching same-host child, optionally using a fetch completed before the lock."""
    if page is None and not Path(w["dest"]).is_file():
        return None
    link = follow_candidate(w, page if page is not None else Path(w["dest"]).read_bytes())
    if not link:
        ws["follow_spec_hash"] = _follow_spec_hash(w)
        child_state = ws.get("child")
        if isinstance(child_state, dict):
            child_state.pop("retarget_pending", None)
            if child_state.get("flag") == "collision":
                child_state["flag"] = None
                if child_state.get("state") == "collision":
                    child_state["state"] = None
                child_state.pop("reason", None)
        return None
    parent = dict(w, _follow_host=urlparse(w["url"]).netloc)
    child = child_watch(parent, link)
    child_state = ws.setdefault("child", {"label": child["label"], "state": None,
                                         "changed_at": None, "fetched_at": None, "due": False,
                                         "flag": None, "hash": None})
    ws["follow_spec_hash"] = _follow_spec_hash(w)
    if collision is not None:
        count, target_url = collision
        clean_url = data.clean(target_url).strip()
        reason = ("%d follow targets resolve to %s: narrow follow.link or add follow.exclude"
                  % (count, clean_url))
        child_state.update(state="collision", flag="collision", reason=reason, due=False)
        child_state.pop("pending_target_url", None)
        child_state.pop("retarget_pending", None)
        return "collision"
    if is_retargeted(ws, link):
        return _flag_retargeted(w, child_state, link)
    link_hash = _link_hash(link)
    prior = ws.get("follow_link_hash")
    if child["method"] == "browser":
        if child_state.get("state") == "needs-signin":
            outcome = "needs-signin"
        elif prior != link_hash or child_state.get("fetched_at") is None:
            child_state.update(state="due", flag="due", due=True)
            child_state.pop("reason", None)
            outcome = "due"
        else:
            outcome = child_state.get("state") or "unchanged"
        child_state.pop("pending_target_url", None)
        child_state.pop("retarget_pending", None)
        return outcome
    # Without a recorded target URL, an existing saved copy must match the fetched document or hold for ack.
    has_target = isinstance(child_state.get("target_url"), str) and bool(child_state.get("target_url"))
    has_copy = bool(child_state.get("hash")) or Path(child["dest"]).is_file()
    hold_on_change = not has_target and not _target_accepted(child_state, link) and has_copy
    if child_payload is None:
        if skip_fetch:
            child_state.pop("retarget_pending", None)
            return None
        outcome = process(child, child_state, sid, now, fetcher=fetcher, indexer=indexer,
                          session_name=session_name, hold_on_change=hold_on_change)
    else:
        status, raw = child_payload
        outcome = process(child, child_state, sid, now, raw=raw, status=status, indexer=indexer,
                          session_name=session_name, hold_on_change=hold_on_change)
        if child_reason:
            child_state["reason"] = child_reason
    child_state.pop("retarget_pending", None)
    if outcome == "retargeted":
        return _flag_retargeted(w, child_state, link)
    if outcome in ("new", "changed", "unchanged"):
        record_target(ws, child_state, link)
    return outcome


def history(sid, label, show=None, diff=None, out=None, paths=None):
    from . import watches
    folder = _history_dir(sid, label)
    versions = sorted(p.stem for p in folder.glob("*.txt") if not p.stem.endswith(".raw"))
    declared = None
    session_name = None
    for sf in watches._status_files(paths or data.default_paths(), io.StringIO()):
        if sf["sessionId"] != sid:
            continue
        session_name = sf.get("session")
        for w in sf.get("watches") or []:
            if w.get("kind") != "source":
                continue
            if w.get("label") == label:
                declared = w
                break
            if w.get("follow") and child_watch(w)["label"] == label:
                declared = child_watch(w)
                break
    if declared is None:
        raise ValueError("unknown source label %s for this session" % label)
    validate(declared, sid, session_name)
    if declared and declared.get("sensitive"):
        raise ValueError("sensitive sources have no history")
    if declared and declared.get("rows_key") and diff is not None:
        ws = watches.load_state(sid)["watches"].get("source:" + label) or {}
        print("%d new rows since the last fetch" % ws.get("rows_new", 0), file=out)
        return 0
    current = None
    if declared and not declared.get("sensitive") and Path(declared["dest"]).is_file():
        current = normalize(extract(Path(declared["dest"]).read_bytes(), declared), declared)
    if show:
        if show == "current" and current is not None:
            print(current, file=out)
        elif show not in versions:
            raise ValueError("unknown version")
        else:
            print((folder / (show + ".txt")).read_text(), file=out)
    elif diff is not None:
        if diff:
            a, b = diff[0], diff[1] if len(diff) > 1 else None
            if a not in versions or b is not None and b not in versions and b != "current":
                raise ValueError("unknown version")
            left = (folder / (a + ".txt")).read_text()
            right = (folder / (b + ".txt")).read_text() if b and b != "current" else current
            if right is None:
                raise ValueError("current version is unavailable")
            print("".join(difflib.unified_diff((left + "\n").splitlines(True),
                                                (right + "\n").splitlines(True),
                                                fromfile=a, tofile=b or "current")), file=out)
        elif versions:
            print((folder / (versions[-1] + ".diff")).read_text(), file=out)
        elif current is not None:
            print("".join(difflib.unified_diff([], (current + "\n").splitlines(True),
                                                fromfile="previous", tofile="current")), file=out)
    else:
        for version in versions:
            print(version, file=out)
        if current is not None:
            print("current", file=out)
    return 0
