"""Source-watch validation, fetch, comparison, version history, and single-file refresh.

The watch state holds labels, states, timestamps, hashes, sizes, counts, and keys only.
Fetched text and page titles never enter it. History lives under the state folder,
outside index roots; sensitive sources keep neither history copies nor diffs.
"""
import csv
import difflib
import hashlib
import html
from html.parser import HTMLParser
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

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
    if os.path.realpath(path).startswith(os.path.realpath(settings.state_dir()) + os.sep):
        raise ValueError("%s must be in the session's folders, outside fleetwatch state" % label)


def _never(path):
    from .memory import doc_corpus
    from . import index_cli
    return doc_corpus.never_index_hit(Path(path).parts, index_cli._private_path_re())


def _within(path, root):
    path, root = os.path.realpath(path), os.path.realpath(root)
    return path == root or path.startswith(root + os.sep)


def _registry_check(w, sid=None):
    from . import indexes
    try:
        reg = indexes.load_registry()
        protected = indexes.refresh().SETTINGS.protected_groups
    except (OSError, indexes.IndexesError) as e:
        raise ValueError("cannot verify index registry: %s" % e) from e
    dests = [w["dest"]] + ([w["text"]] if w.get("text") else [])
    if w.get("follow"):
        dests += [w["follow"]["dest"]] + ([w["follow"]["text"]] if w["follow"].get("text") else [])
    entries = indexes.all_entries(reg)
    own_roots = []
    if sid:
        for name in indexes.owned_by(reg, None, sid):
            entry = entries.get(name) or {}
            for d in entry.get("docs") or []:
                if isinstance(d, dict) and d.get("path"):
                    root = os.path.realpath(os.path.expanduser(d["path"]))
                    own_roots.append(root)
                    if os.path.dirname(root) != os.path.sep:
                        own_roots.append(os.path.dirname(root))
    if own_roots and any(not any(_within(p, root) for root in own_roots)
                         for p in dests):
        raise ValueError("source files must be inside this session's own folders")
    for entry in entries.values():
        if not isinstance(entry, dict):
            continue
        if sid and entry.get("owner_session_id") == sid and indexes.is_protected(entry.get("group"), protected):
            raise ValueError("sources cannot be declared by a protected-group session")
        docs = [os.path.realpath(os.path.expanduser(d.get("path", ""))) for d in entry.get("docs", [])
                if isinstance(d, dict) and d.get("path")]
        history_root = os.path.realpath(os.path.join(settings.state_dir(), "sources"))
        if not w.get("sensitive") and any(_within(history_root, root) for root in docs):
            raise ValueError("source history state folder overlaps an index folder")
        in_docs = any(_within(p, root) for p in dests for root in docs)
        if in_docs and indexes.is_protected(entry.get("group"), protected):
            raise ValueError("source files cannot be in a protected group's index folders")
        if in_docs and w.get("sensitive"):
            raise ValueError("sensitive source files cannot be in indexed folders")
        if in_docs and sid and entry.get("owner_session_id") not in (None, sid):
            raise ValueError("source files must be in this session's own folders")


def validate(w, sid=None):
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
        for key in ("from", "until", "downloads_approved"):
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
            if not isinstance(follow, dict) or set(follow) - {"link", "dest", "text"} or not isinstance(follow.get("link"), str):
                raise ValueError("follow must be {link: REGEX, dest: PATH, text: PATH}")
            re.compile(follow["link"])
            _path(follow.get("dest"), "follow.dest")
            if follow.get("text") is not None:
                _path(follow["text"], "follow.text")
            if len(set([w["dest"], *([w["text"]] if w.get("text") else []), follow["dest"],
                        *([follow["text"]] if follow.get("text") else [])])) != (2 + bool(w.get("text")) + bool(follow.get("text"))):
                raise ValueError("follow paths must be different from dest and text")
        for p in [w["dest"]] + ([w["text"]] if w.get("text") else []):
            if w.get("index", True) and _never(p):
                raise ValueError("index: true cannot write into a never-index folder or file")
        if follow and w.get("index", True):
            for p in [follow["dest"]] + ([follow["text"]] if follow.get("text") else []):
                if _never(p):
                    raise ValueError("index: true cannot write follow into a never-index folder or file")
        _registry_check(w, sid)
    except (TypeError, KeyError, re.error) as e:
        raise ValueError("source needs label, http(s) url, and absolute dest; check source keys: %s" % e) from None
    except ValueError as e:
        raise ValueError("bad source: %s" % e) from None


class Region(HTMLParser):
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param",
            "source", "track", "wbr"}
    HIDDEN = {"script", "style", "template", "noscript"}

    def __init__(self, wanted):
        super().__init__(convert_charrefs=True)
        self.wanted = wanted
        self.depth = 0
        self.parts = []
        self.found = False
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if self.depth:
            if tag not in self.VOID:
                self.depth += 1
                if self.hidden or tag in self.HIDDEN:
                    self.hidden += 1
        elif (tag == self.wanted or (self.wanted.startswith("#") and dict(attrs).get("id") == self.wanted[1:])) and not self.found:
            self.found = True
            self.depth = 1

    def handle_startendtag(self, tag, attrs):
        if tag not in self.VOID:
            self.handle_starttag(tag, attrs)
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self.depth:
            self.depth -= 1
            if self.hidden:
                self.hidden -= 1

    def handle_data(self, text):
        if self.depth and not self.hidden:
            self.parts.append(text)


def extract(raw, w):
    expect = w.get("expect", "html")
    if expect == "html":
        page = raw.decode("utf-8", "replace")
        choices = [w["extract"]] if w.get("extract") else ["main", "article", "body"]
        for wanted in choices:
            p = Region(wanted)
            p.feed(page)
            if p.found:
                return html.unescape(" ".join(p.parts))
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
    return " ".join(text.split())


def fetch(w, fetcher=None):
    """Return (HTTP status, bytes), using a test fetcher when supplied."""
    if fetcher:
        return fetcher(w["url"])
    method = w.get("method", "curl")
    if method.startswith("script:"):
        path = (settings.load().get("watch") or {}).get("fetchers", {})[method[7:]]
        cmd = [path, w["url"]]
    elif shutil.which("curl"):
        cmd = ["curl", "-L", "-sS", "--max-time", "90", "-A", USER_AGENT,
               "-w", "\n%{http_code}", w["url"]]
    elif shutil.which("wget"):
        cmd = ["wget", "--server-response", "-O", "-", "--timeout=90",
               "--user-agent=" + USER_AGENT, w["url"]]
    else:
        raise OSError("curl and wget are unavailable")
    result = runner.run(cmd, capture_output=True, timeout=90, stdin=subprocess.DEVNULL)
    if result.returncode and method.startswith("script:"):
        raise OSError("registered fetcher failed")
    if cmd[0] == "curl":
        body, sep, code = result.stdout.rpartition(b"\n")
        if not sep or not code.isdigit():
            raise OSError("curl did not return an HTTP status")
        return int(code), body
    if cmd[0] == "wget":
        codes = re.findall(rb"\bHTTP/\S+\s+(\d{3})\b", result.stderr or b"")
        if codes:
            return int(codes[-1]), result.stdout
    if result.returncode:
        raise OSError("fetch failed")
    return 200, result.stdout


def due(w, ws, now, force=False):
    if ws.get("state") == "needs-signin":
        return False
    if force:
        return True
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
    return now - (data.to_epoch(ws.get("fetched_at")) or 0) >= interval(w)


def _atomic_bytes(path, content):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=p.parent, prefix=".fleetwatch-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
        os.replace(name, p)
    finally:
        if os.path.exists(name):
            os.unlink(name)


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


def _refresh_file(target, sid, indexer, session_name=None):
    if indexer:
        indexer(target)
        return
    from . import indexes
    reg = indexes.load_registry()
    try:
        name = indexes.own_index(reg, (session_name, sid))
    except indexes.IndexesError as e:
        raise ValueError(str(e)) from e
    indexes.refresh().main(["index-now", name, os.path.abspath(target)])


def process(w, ws, sid, now, raw=None, status=200, fetcher=None, indexer=None, session_name=None,
            capture=None):
    """Run the same validation and storage pipeline for a fetch or a browser hand-off."""
    from . import watches
    if raw is None:
        try:
            status, raw = fetch(w, fetcher)
        except (OSError, subprocess.TimeoutExpired):
            status, raw = 0, b""
    if capture is not None:
        capture.append(raw)
    outcome = "gone" if status in (404, 410) else "blocked" if status in (403, 429) else "failed" if status != 200 else None
    if outcome is None and (w.get("expect", "html") in ("html", "text") or raw.lstrip().startswith(b"<")) \
            and CHALLENGE.search(raw.decode("utf-8", "replace")):
        outcome = "blocked"
    try:
        if outcome is None:
            text = extract(raw, w)
            normalized = normalize(text, w)
    except Exception:
        outcome = "invalid"
    ws["fetched_at"] = watches.iso(now)
    ws["due"] = False
    ws.pop("due_since", None)
    ws.pop("overdue", None)
    if outcome:
        ws["state"] = outcome
        if outcome in ("gone", "blocked"):
            ws["flag"] = outcome
        return outcome
    if w.get("sensitive"):
        existing_history = _history_dir(sid, w["label"])
        if existing_history.exists():
            shutil.rmtree(existing_history)
    try:
        keys = _rows(raw, w)
    except Exception:
        ws["state"] = "invalid"
        return "invalid"
    if keys is not None and ws.get("last_key") is not None and (not keys or keys[-1] == ws["last_key"]):
        ws["state"] = "unchanged"
        return "unchanged"
    prior_key = ws.get("last_key")
    new_keys = (keys[keys.index(prior_key) + 1:] if prior_key in keys else keys) if keys is not None else None
    digest = hashlib.sha256(normalized.encode()).hexdigest()
    previous = Path(w["dest"]).read_bytes() if Path(w["dest"]).is_file() else None
    old_hash = ws.get("hash")
    if old_hash is None and previous is not None:
        try:
            old_hash = hashlib.sha256(normalize(extract(previous, w), w).encode()).hexdigest()
        except (ValueError, OSError, RuntimeError):
            old_hash = None
    state = "unchanged" if old_hash == digest else "changed" if old_hash else "new"
    if state == "unchanged":
        ws["state"] = state
        ws["hash"] = digest
        if w.get("index", True) and ws.get("index_pending"):
            try:
                _refresh_file(w.get("text") or w["dest"], sid, indexer, session_name)
                ws["index_pending"] = False
            except (OSError, ValueError, SystemExit):
                pass
        return state
    old_raw = previous
    try:
        old_text = normalize(extract(old_raw, w), w) if old_raw is not None else ""
    except (ValueError, OSError, RuntimeError):
        old_text = ""
    history = _history_dir(sid, w["label"])
    if not w.get("sensitive"):
        if old_raw is not None and old_hash:
            stamp = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H%M%S")
            stem = stamp + "-" + old_hash[:8]
            raw_ext = Path(w["dest"]).suffix or ".raw"
            if raw_ext in (".txt", ".diff"):
                raw_ext = ".raw" + raw_ext
            _atomic_bytes(history / (stem + raw_ext), old_raw)
            _atomic_bytes(history / (stem + ".txt"), old_text.encode())
            diff = ("%d new rows past key %s\n" % (len(new_keys), prior_key)
                    if keys is not None else
                    "".join(difflib.unified_diff((old_text + "\n").splitlines(True),
                                                (normalized + "\n").splitlines(True),
                                                fromfile="previous", tofile="current")))
            _atomic_bytes(history / (stem + ".diff"), diff.encode())
        _log(history, {"time": watches.iso(now), "state": state, "hash": digest, "size": len(raw)})
    _atomic_bytes(w["dest"], raw)
    if w.get("text"):
        _atomic_bytes(w["text"], text.encode())
    if keys is not None:
        ws["rows_new"] = len(new_keys)
        ws["rows_past"] = prior_key
        ws["last_key"] = keys[-1] if keys else prior_key
    ws.update(state=state, flag=state, changed_at=watches.iso(now), hash=digest, size=len(raw))
    ws.setdefault("events", []).append({"state": state, "time": watches.iso(now), "hash": digest})
    if w.get("index", True):
        target = w.get("text") or w["dest"]
        ws["index_pending"] = True
        try:
            _refresh_file(target, sid, indexer, session_name)
            ws["index_pending"] = False
        except (OSError, ValueError, SystemExit):
            pass
    return state


def child_watch(parent, url=None):
    """The fixed destination and inherited method for a landing page's linked child."""
    spec = parent["follow"]
    ext = Path(urlparse(url or spec["dest"]).path).suffix.lower().lstrip(".") or \
        Path(spec["dest"]).suffix.lower().lstrip(".")
    child = {"kind": "source", "label": parent["label"][:92] + "-follow",
             "url": url or parent["url"], "dest": spec["dest"],
             "expect": ext if ext in EXPECT else "text", "index": parent.get("index", True),
             "method": parent.get("method", "curl"), "sensitive": parent.get("sensitive", False)}
    if spec.get("text"):
        child["text"] = spec["text"]
    return child


def follow(w, ws, sid, now, fetcher=None, indexer=None, session_name=None, page=None):
    """Fetch the first same-host link matching the declared expression into a fixed child path."""
    spec = w.get("follow")
    if not spec or page is None and not Path(w["dest"]).is_file():
        return None
    page_text = (page.decode("utf-8", "replace") if isinstance(page, bytes) else
                 Path(w["dest"]).read_text(encoding="utf-8", errors="replace"))
    links = re.findall(r'<a\b[^>]*href=["\']([^"\']+)["\']', page_text, re.I)
    origin = urlparse(w["url"])
    link = next((urljoin(w["url"], href) for href in links
                 if re.search(spec["link"], href) and urlparse(urljoin(w["url"], href)).netloc == origin.netloc
                 and urlparse(urljoin(w["url"], href)).scheme in ("http", "https")), None)
    if not link:
        return None
    child = child_watch(w, link)
    link_hash = hashlib.sha256(link.encode()).hexdigest()
    prior = ws.get("follow_link_hash")
    child_state = ws.setdefault("child", {"label": child["label"], "state": None,
                                         "changed_at": None, "fetched_at": None, "due": False,
                                         "flag": None, "hash": None})
    if child["method"] == "browser":
        if child_state.get("state") == "needs-signin":
            outcome = "needs-signin"
        elif prior != link_hash or child_state.get("fetched_at") is None:
            child_state.update(state="due", flag="due", due=True)
            outcome = "due"
        else:
            outcome = child_state.get("state") or "unchanged"
    else:
        outcome = process(child, child_state, sid, now, fetcher=fetcher, indexer=indexer,
                          session_name=session_name)
    ws["follow_link_hash"] = link_hash
    if prior and prior != link_hash:
        ws["link_changed"] = True
        ws["flag"] = "changed"
    return outcome


def history(sid, label, show=None, diff=None, out=None):
    from . import watches
    folder = _history_dir(sid, label)
    versions = sorted(p.stem for p in folder.glob("*.txt") if not p.stem.endswith(".raw"))
    declared = None
    for sf in watches._status_files(data.default_paths(), io.StringIO()):
        if sf["sessionId"] != sid:
            continue
        for w in sf.get("watches") or []:
            if w.get("kind") != "source":
                continue
            if w.get("label") == label:
                declared = w
                break
            if w.get("follow") and child_watch(w)["label"] == label:
                declared = child_watch(w)
                break
    if declared and declared.get("sensitive"):
        raise ValueError("sensitive sources have no history")
    if declared and declared.get("rows_key") and diff is not None:
        ws = watches.load_state(sid)["watches"].get("source:" + label) or {}
        print("%d new rows past key %s" % (ws.get("rows_new", 0), ws.get("rows_past")), file=out)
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
