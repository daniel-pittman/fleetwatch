"""Reference-document converter for session indexes.

Turns a session's notes folders, design documents and key files into Markdown under the
index's corpus/docs/<label>/ tree, scrubbed by the shared privacy scanner. Incremental: a
manifest records each source's mtime, size and sha1, and only a changed file is converted.
A deleted source removes its corpus file.

    .md              copied (H1 added when the file has none)
    .yaml .yml .txt  headings escaped, paragraphs kept; output named X.yaml.md
    .tex             \\section{..} lines become headings; output named X.tex.md
    .pdf             pdftotext -layout, one "## Page N" per page; output named X.pdf.md
    rich formats     converted to Markdown (see RICH_EXTS below)
    anything else    skipped, counted and listed by filename in the run report

A PDF is skipped when a same-stem .tex, .md or .txt sits beside it (a compiled copy of a
source that is already indexed). SKIP_DIRS (node_modules, .git, __pycache__, .venv, venv,
site-packages) and dot-folders are never entered.

Spec (from registry.yaml):  {path: "~/dir", include: ["**/*.md"], label: "name"}
"""
import csv
import email
import email.policy
import email.utils
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CONV_VERSION = 2          # bump when any converter's output changes; forces a full reconvert
TEXT_EXTS = {".md", ".txt", ".tex"}
FENCED_EXTS = {".json", ".yml", ".yaml", ".toml", ".xml"}
PANDOC_EXTS = {".docx", ".odt", ".rtf", ".html", ".htm", ".epub"}
SOFFICE_DOC_EXTS = {".doc"}
SLIDE_EXTS = {".pptx", ".odp", ".ppt"}
SHEET_EXTS = {".xlsx", ".xlsm", ".ods", ".xls"}
DELIM_EXTS = {".csv": ",", ".tsv": "\t"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif"}
RICH_EXTS = (PANDOC_EXTS | SOFFICE_DOC_EXTS | SLIDE_EXTS | SHEET_EXTS | set(DELIM_EXTS)
             | {".ipynb", ".eml"})
SAME_STEM_EXTS = RICH_EXTS | {".pdf"}
KNOWN_EXTS = TEXT_EXTS | FENCED_EXTS | RICH_EXTS | IMAGE_EXTS | {".pdf"}

DEFAULT_OPTS = dict(
    ocr=False,                 # OCR scanned PDFs and images
    ocr_page_cap=50,           # pages OCRed per PDF
    row_cap=500,               # data rows kept per sheet
    timeout=120,               # seconds per converter process
    fenced_max_bytes=2 * 1024 * 1024,
    column_keep=[],            # headers kept even when a column_denylist entry matches
    # The core list; the refresh driver adds the enabled rule packs' headers, or uses
    # settings.toml [docs] column_denylist when set.
    column_denylist=["ip", "ip address", "latitude", "longitude", "location", "email", "e-mail",
                     "name", "first name", "last name", "phone"],
)
CHUNK_CHARS = 1200         # a table chunk stays under the 1500-character search chunk
CELL_MAX = 300
# Folders no docs entry enters, whatever its globs say: vendored code and virtual environments,
# whose third-party READMEs would otherwise flood a '**/*.md' entry. Dot-folders are skipped too.
SKIP_DIRS = {"node_modules", ".git", "__pycache__", ".venv", "venv", "site-packages"}

# A docs entry never indexes a file below a folder whose name holds one of these words:
# identity, roster, grade, instructor-only and attendance or sign-in folders hold student or
# personal records. A folder name is split into words at punctuation, camelCase and
# letter/digit boundaries, and a word matches when it starts with one of these
# ("FinalGrades2026", "gradesheets"; not "upgrade" or "graduate"). "signin" also matches the two
# words "sign in" ("sign-in-sheets", "SignIn"), and never a word that starts "signing". A file
# name is split the same way and is never-index only when its first word starts with a
# record-shaped stem (FILE_WORDS: "roster.md", "Gradebook2026.md", "attendance-oct.md"), since
# notes are often named for such a topic ("grading-rubric.md", "feedback-on-grades.md"); the
# scanner's rule-pack `private_paths` apply to file and folder names alike.
# `discover` enforces both on every refresh, for the docs folder itself and every path below
# it, so a glob such as **/*.md cannot reach such a folder, and indexes built before the rule
# lose those files on their next refresh. A docs entry's owner-approved `allow_names` waive the
# folder-word test for those exact folder names only (allowed_names).
NEVER_INDEX_WORDS = ("roster", "grade", "grading", "identity", "identities", "instructor",
                     "attendance", "signin")
FILE_WORDS = ("roster", "grade", "identity", "instructor", "attendance", "signin")

NAME_WORD_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")


def name_words(name):
    """The lowercase words of a folder name: split at every character that is not an ASCII
    letter or digit, at camelCase humps and at letter/digit boundaries."""
    return [w.lower() for piece in re.split(r"[^A-Za-z0-9]+", str(name))
            for w in NAME_WORD_RE.findall(piece)]


def word_hit(words, i, stems):
    """The stem in `stems` that word `i` of `words` starts, or None. "signin" also matches the
    words "sign" "in" (or "ins"), and never a word that starts "signing"."""
    w = words[i]
    if "signin" in stems and w == "sign" and words[i + 1:i + 2] in (["in"], ["ins"]):
        return "signin"
    return next((bad for bad in stems
                 if w.startswith(bad) and not (bad == "signin" and w.startswith("signing"))), None)


def folder_word(name):
    """The never-index word a folder name starts one of its words with, or None."""
    words = name_words(name)
    return next((hit for hit in (word_hit(words, i, NEVER_INDEX_WORDS) for i in range(len(words)))
                 if hit), None)


def file_word(name):
    """The record-shaped stem a file name's first word starts with, or None."""
    words = name_words(name)
    return word_hit(words, 0, FILE_WORDS) if words else None


# The one approver an allow_names item may record: `index docs add --allow-name` writes it, and
# only for the owner at a terminal outside any Claude session. An allowed name waives a privacy
# guard, so an item recorded as approved by anyone else (a session) waives nothing. An item with
# no `approved_by` at all can only come from editing the registry by hand, which is the owner's
# own action, so it counts as owner-approved.
OWNER_APPROVER = "the owner at a terminal"


def _allow_item(item):
    """(name, honored) for one allow_names item, or None for an item with no usable name."""
    if isinstance(item, str):
        return (item, True) if item.strip() else None
    if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"].strip():
        return None
    by = item.get("approved_by")
    return item["name"], by is None or by == "" or by == OWNER_APPROVER


def allowed_names(spec):
    """The folder names a docs entry's `allow_names` waive the never-index word test for: items
    the owner approved (OWNER_APPROVER, or no `approved_by`, a hand edit)."""
    items = (_allow_item(x) for x in (spec or {}).get("allow_names") or [])
    return frozenset(name for name, ok in filter(None, items) if ok)


def ignored_allow_names(spec):
    """The allow_names of a docs entry that waive nothing because someone other than the owner
    approved them."""
    items = (_allow_item(x) for x in (spec or {}).get("allow_names") or [])
    return sorted(name for name, ok in filter(None, items) if not ok)


def rule_hit(text, private_path_re):
    """The text a private_paths rule matches in `text`, or None. A zero-width match is a
    match too, reported by a fixed non-empty label so a caller's truth test sees it."""
    if private_path_re is None:
        return None
    m = private_path_re.search(str(text))
    if m is None:
        return None
    return m.group(0) or "a private_paths rule"


def never_index_hit(parts, private_path_re=None, is_file=True, allow=()):
    """Why the path made of `parts` is never-index, or None. The words apply to its folder
    parts (every part when `is_file` is false) other than those named exactly in `allow`, and
    FILE_WORDS to the first word of a file's name. A private_paths rule is tried against each
    part, each folder part followed by `/`, and the parts joined by `/` with and without a
    leading `/` (a folder ends in `/`), so a rule such as `exports/restricted/` matches; `allow`
    never waives a rule."""
    parts = [str(x) for x in parts if str(x) not in ("", os.sep)]
    folders = parts if not is_file else parts[:-1]
    for f in folders:
        hit = None if f in allow else folder_word(f)
        if hit:
            return hit
    if is_file and parts:
        hit = file_word(parts[-1])
        if hit:
            return hit
    if private_path_re is None:
        return None
    joined = "/".join(parts) + ("" if is_file else "/")
    for text in parts + [f + "/" for f in folders] + [joined, "/" + joined]:
        hit = rule_hit(text, private_path_re)
        if hit:
            return hit
    return None


def link_below(root, target):
    """The first symbolic link among the folders from `root` (not itself checked) down to
    `target` (checked), compared without resolving, or None. A target outside `root` is
    returned as it is, so a caller refuses it."""
    root, target = Path(os.path.abspath(root)), Path(os.path.abspath(target))
    if not target.is_relative_to(root):
        return target
    p = root
    for part in target.relative_to(root).parts:
        p = p / part
        if p.is_symlink():
            return p
    return None


def safe_corpus_path(corpus_dir, rel, root=None):
    """corpus_dir / rel, resolved, when it stays inside the corpus folder and no folder from
    `root` (default: the corpus folder's parent) down to it is a symbolic link. A linked corpus
    folder would let a refresh write into, or sweep, another index's corpus. Raises ValueError
    otherwise, before anything is written or deleted."""
    link = link_below(Path(corpus_dir).parent if root is None else root, Path(corpus_dir) / rel)
    if link is not None:
        raise ValueError("corpus path %r passes through the symbolic link %s; nothing is written "
                         "or removed through a link" % (str(rel), link))
    base = Path(corpus_dir).resolve()
    dest = (base / rel).resolve()
    if not dest.is_relative_to(base):
        raise ValueError("corpus path %r leaves the corpus folder" % str(rel))
    return dest


def same_file(a, b):
    """Whether two paths name one directory entry's file, links not followed. On a file system
    that ignores case, a path written over an older spelling keeps the older one."""
    try:
        return os.path.samestat(os.lstat(a), os.lstat(b))
    except OSError:
        return False


def converted_files(folder):
    """The Markdown files under a corpus folder, links included. The search engine reads an
    extension in any case, so `Guide.MD` is one. A folder with such a name is not."""
    for p in Path(folder).rglob("*"):
        if p.suffix.lower() == ".md" and (p.is_symlink() or not p.is_dir()):
            yield p


def migrate_label(label):
    """A label registered before check_label required one path part, such as `notes/2026`, keeps
    refreshing: each separator becomes `-`. A label that is not a plain name even then (`..`, an
    absolute path) is left for check_label to refuse."""
    if not label:
        return label
    text = str(label)
    migrated = text.replace("/", "-").replace("\\", "-")
    return migrated if migrated.strip("-") and not os.path.isabs(text) and ".." not in text else text


def check_label(label):
    """A docs label becomes the first folder of its corpus paths, so it is one plain path
    part: not empty, not . or .., no separator, not absolute."""
    text = str(label)
    if (not text or text in (".", "..") or "/" in text or "\\" in text or "\0" in text
            or os.path.isabs(text)):
        raise ValueError("docs label %r is not a single plain path part" % text)
    return text


class Skip(Exception):
    """A file that is deliberately not converted; the message is the counted reason."""


class NotSelected(ValueError):
    """convert_docs(only=PATH) named a file no docs entry of the index selects."""


class NeverIndexed(NotSelected):
    """convert_docs(only=PATH) named a file the never-index rule skips; no docs entry can add it."""


class Excluded(NotSelected):
    """convert_docs(only=PATH) named a file a docs entry's include globs select and its exclude
    globs leave out; the message names the glob."""


def sha1_file(p):
    h = hashlib.sha1()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def escape_headings(text):
    return re.sub(r"(?m)^(#{1,6})(\s)", r"\\\1\2", text)


SECTION_RE = re.compile(r"^\\(chapter|section|subsection|subsubsection)\*?\{(.*)\}\s*$", re.M)
SECTION_LEVEL = {"chapter": "#", "section": "##", "subsection": "###", "subsubsection": "####"}


def tex_to_md(text):
    text = escape_headings(text)
    return SECTION_RE.sub(lambda m: "%s %s" % (SECTION_LEVEL[m.group(1)], m.group(2)), text)


def column_words(ws):
    """Spreadsheet headers and column_denylist / column_keep entries as the column filter
    compares them: lowercase, every run of punctuation or underscores one space, empties
    dropped."""
    out = (re.sub(r"[\W_]+", " ", str(w).lower()).strip() for w in ws or [])
    return [w for w in out if w]


class Ctx:
    """Per-run conversion context: options, the soffice profile directory, counters."""

    def __init__(self, opts=None, state_dir=None):
        self.opts = dict(DEFAULT_OPTS, **(opts or {}))
        self.state_dir = Path(state_dir) if state_dir else Path(tempfile.gettempdir())
        self.dropped = {}          # filename -> columns dropped by the denylist
        self.recalc_failed = 0     # workbooks whose formula recalculation failed
        self.recalculated = 0      # workbooks read from a recalculated temp copy

    def deny_re(self):
        words = column_words(self.opts["column_denylist"])
        if not words:
            return None
        alt = "|".join(re.escape(w) for w in sorted(set(words), key=len, reverse=True))
        return re.compile(r"(?<![a-z0-9])(?:%s)(?![a-z0-9])" % alt)

    def keep_re(self):
        words = column_words(self.opts.get("column_keep"))
        if not words:
            return None
        alt = "|".join(re.escape(w) for w in sorted(set(words), key=len, reverse=True))
        return re.compile(r"(?<![a-z0-9])(?:%s)(?![a-z0-9])" % alt)


def run_cmd(cmd, timeout, **kw):
    """Run a converter in its own process group and kill that group on timeout, so a hung
    soffice child dies with the process this run started and nothing else is touched."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True, **kw)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.communicate()
        raise RuntimeError("%s timed out after %ss" % (Path(cmd[0]).name, timeout))
    if proc.returncode != 0:
        raise RuntimeError("%s failed (%d)" % (Path(cmd[0]).name, proc.returncode))
    return out


def shift_headings(text, by=1):
    """Demote Markdown headings outside code fences so the file's own H1 stays the only H1."""
    out, fence = [], None
    for line in text.split("\n"):
        m = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
        if m:
            if fence is None:
                fence = m.group(1)[0]
            elif m.group(1)[0] == fence:
                fence = None
        elif fence is None:
            h = re.match(r"^(#{1,6})(\s.*)$", line)
            if h:
                line = "#" * min(6, len(h.group(1)) + by) + h.group(2)
        out.append(line)
    return "\n".join(out)


def fence(text, lang=""):
    ticks = "```"
    while ticks in text:
        ticks += "`"
    return "%s%s\n%s\n%s" % (ticks, lang, text.rstrip("\n"), ticks)


def titled(path, body):
    return "# %s\n\n%s" % (path.stem, body)


# ------------------------------------------------------------------ PDF and OCR

def pages_to_md(pages, label="Page"):
    out = []
    for i, pg in enumerate(pages, start=1):
        pg = re.sub(r"[ \t]{3,}", "  ", pg).strip()
        if pg:
            out.append("## %s %d\n\n%s" % (label, i, escape_headings(pg)))
    return "\n\n".join(out)


def pdf_pages(path, ctx):
    out = run_cmd(["pdftotext", "-layout", str(path), "-"], ctx.opts["timeout"])
    return out.decode("utf-8", "replace").split("\f")


def ocr_images(images, ctx):
    texts = []
    for img in images:
        out = run_cmd(["tesseract", str(img), "-", "-l", "eng"], ctx.opts["timeout"])
        texts.append(out.decode("utf-8", "replace"))
    return texts


def pdf_to_md(path, ctx=None, label="Page"):
    ctx = ctx or Ctx()
    pages = pdf_pages(path, ctx)
    if pages and not pages[-1].strip():
        pages = pages[:-1]
    chars = sum(len(p.strip()) for p in pages)
    if ctx.opts["ocr"] and chars < 40 * max(1, len(pages)):
        with tempfile.TemporaryDirectory() as td:
            run_cmd(["pdftoppm", "-r", "200", "-png", "-l", str(ctx.opts["ocr_page_cap"]),
                     str(path), str(Path(td) / "p")], ctx.opts["timeout"])
            imgs = sorted(Path(td).glob("p*.png"))
            pages = ocr_images(imgs, ctx)
    return pages_to_md(pages, label)


def image_to_md(path, ctx):
    text = ocr_images([path], ctx)[0].strip()
    if not text:
        raise Skip("image with no text")
    return titled(path, escape_headings(text))


# ------------------------------------------------------------------ soffice, pandoc

def soffice_convert(path, fmt, ctx, outdir):
    """Convert with a private soffice profile under the index's state/ so a running
    LibreOffice is never touched; returns the output path."""
    profile = ctx.state_dir / "soffice-profile"
    profile.mkdir(parents=True, exist_ok=True)
    run_cmd(["soffice", "--headless", "--norestore", "-env:UserInstallation=file://%s" % profile,
             "--convert-to", fmt, "--outdir", str(outdir), str(path)], ctx.opts["timeout"])
    out = Path(outdir) / (path.stem + "." + fmt.split(":")[0])
    if not out.exists():
        raise RuntimeError("soffice produced no %s" % fmt)
    return out


def pandoc_md(path, ctx, reader=None):
    cmd = ["pandoc", "-t", "gfm-raw_html", "--wrap=none", "--shift-heading-level-by=1"]
    if reader:
        cmd += ["-f", reader]
    return run_cmd(cmd + [str(path)], ctx.opts["timeout"]).decode("utf-8", "replace")


def textutil_txt(path, ctx):
    """macOS's textutil, the fallback for a .doc pandoc cannot read; elsewhere the file
    counts as a failed conversion."""
    if sys.platform != "darwin":
        raise RuntimeError("textutil is only on macOS")
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "o.txt"
        run_cmd(["textutil", "-convert", "txt", "-output", str(out), str(path)], ctx.opts["timeout"])
        return escape_headings(out.read_text(encoding="utf-8", errors="replace"))


def doc_to_md(path, ctx):
    ext = path.suffix.lower()
    with tempfile.TemporaryDirectory() as td:
        src = path
        try:
            if ext == ".doc":
                src = soffice_convert(path, "docx", ctx, td)
            text = pandoc_md(src, ctx)
        except RuntimeError:
            text = textutil_txt(path, ctx)
    return titled(path, text)


def html_to_md(path, ctx):
    return titled(path, pandoc_md(path, ctx))


# ------------------------------------------------------------------ slides

def shape_texts(shape, skip_title=None):
    out = []
    if shape.shape_type == 6:                      # group
        for s in shape.shapes:
            out += shape_texts(s, skip_title)
    elif getattr(shape, "has_table", False) and shape.has_table:
        for row in shape.table.rows:
            cells = [c.text.strip().replace("\n", " ") for c in row.cells]
            if any(cells):
                out.append(" | ".join(cells))
    elif shape.has_text_frame and shape is not skip_title:
        t = shape.text_frame.text.strip()
        if t:
            out.append(t)
    return out


def pptx_to_md(path, ctx):
    from pptx import Presentation
    prs = Presentation(str(path))
    out = []
    for n, slide in enumerate(prs.slides, start=1):
        title_shape = slide.shapes.title
        title = (title_shape.text_frame.text.strip().replace("\n", " ") if title_shape is not None
                 and title_shape.has_text_frame else "")
        head = "## Slide %d: %s" % (n, title) if title else "## Slide %d" % n
        body = []
        for sh in slide.shapes:
            body += shape_texts(sh, title_shape)
        part = [head]
        if body:
            part.append(escape_headings("\n\n".join(body)))
        if slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame.text.strip() \
                if slide.notes_slide.notes_text_frame is not None else ""
            if notes:
                part.append("Notes:\n\n" + escape_headings(notes))
        out.append("\n\n".join(part))
    return titled(path, "\n\n".join(out))


def slides_to_md(path, ctx):
    if path.suffix.lower() == ".pptx":
        return pptx_to_md(path, ctx)
    with tempfile.TemporaryDirectory() as td:
        try:
            return pptx_to_md(soffice_convert(path, "pptx", ctx, td), ctx)
        except Exception:
            pdf = soffice_convert(path, "pdf", ctx, td)
            return titled(path, pdf_to_md(pdf, ctx, label="Slide"))


# ------------------------------------------------------------------ spreadsheets

def cell_text(v):
    if v is None:
        return ""
    if isinstance(v, float) and v == int(v) and abs(v) < 1e15:
        v = int(v)
    t = str(v).replace("\r", " ").replace("\n", " ").replace("|", "\\|").strip()
    return t[:CELL_MAX] + "..." if len(t) > CELL_MAX else t


def table_chunks(header, rows, first_row_no):
    """Yield (start, end, markdown) chunks, each under CHUNK_CHARS, repeating the header."""
    head = "| " + " | ".join(header) + " |\n|" + "---|" * len(header) + "\n"
    cur, size, start = [], len(head), first_row_no
    for i, r in enumerate(rows):
        line = "| " + " | ".join(r) + " |\n"
        if cur and size + len(line) > CHUNK_CHARS:
            n = len(cur)
            yield start, start + n - 1, head + "".join(cur)
            cur, size, start = [], len(head), start + n
        cur.append(line)
        size += len(line)
    if cur:
        yield start, start + len(cur) - 1, head + "".join(cur)


def sheet_md(name, rows_iter, fname, ctx):
    """rows_iter yields lists of raw cell values; the first non-empty row is the header."""
    cap = ctx.opts["row_cap"]
    deny = ctx.deny_re()
    keep_cols = ctx.keep_re()
    header, keep, rows, capped = None, None, [], False
    for raw in rows_iter:
        vals = [cell_text(v) for v in raw]
        if not any(vals):
            continue
        if header is None:
            norm = [re.sub(r"[\W_]+", " ", h.lower()).strip() for h in vals]
            drop = {i for i, h in enumerate(norm)
                    if deny and deny.search(h) and not (keep_cols and keep_cols.search(h))}
            if drop:
                ctx.dropped[fname] = ctx.dropped.get(fname, 0) + len(drop)
            width = len(vals)
            keep = [i for i in range(width) if i not in drop]
            header = [vals[i] or "col%d" % (i + 1) for i in keep]
            continue
        if len(rows) >= cap:
            capped = True
            break
        rows.append([vals[i] if i < len(vals) else "" for i in keep])
    if header is None or not keep:
        return ""
    out = ["## Sheet %s" % escape_headings(name).replace("\n", " ")]
    chunks = list(table_chunks(header, rows, 1)) if rows else []
    if not chunks:
        out.append("(no data rows)")
    elif len(chunks) == 1:
        out.append(chunks[0][2].rstrip())
    else:
        for a, b, md in chunks:
            out.append("### Rows %d-%d\n\n%s" % (a, b, md.rstrip()))
    if capped:
        out.append("(Sheet capped at %d data rows; later rows are not indexed.)" % cap)
    return "\n\n".join(out)


def uncached_formulas(path):
    """True when a sheet holds formula cells and every cached value is None (a workbook last
    saved by openpyxl or another writer that never computed them)."""
    import openpyxl
    wf = openpyxl.load_workbook(str(path), read_only=True)
    wv = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    try:
        for sf, sv in zip(wf.worksheets, wv.worksheets):
            formulas = cached = 0
            for rf, rv in zip(sf.iter_rows(values_only=True), sv.iter_rows(values_only=True)):
                for a, b in zip(rf, rv):
                    if isinstance(a, str) and a.startswith("="):
                        formulas += 1
                        cached += b is not None
            if formulas and not cached:
                return True
        return False
    finally:
        wf.close()
        wv.close()


def xlsx_sheets(path, fname, ctx):
    import openpyxl
    if path.suffix.lower() in (".xlsx", ".xlsm"):
        try:
            need = uncached_formulas(path)
        except Exception:
            need = False
        if need:
            # Recalculate a temp copy; the source file is never opened for writing.
            try:
                with tempfile.TemporaryDirectory() as td:
                    src = Path(td) / "in" / ("src" + path.suffix.lower())
                    src.parent.mkdir()
                    (Path(td) / "out").mkdir()
                    shutil.copyfile(path, src)
                    out = soffice_convert(src, "xlsx", ctx, Path(td) / "out")
                    parts = _xlsx_parts(out, fname, ctx)
                ctx.recalculated += 1
                return parts
            except Exception:
                ctx.recalc_failed += 1
    return _xlsx_parts(path, fname, ctx)


def _xlsx_parts(path, fname, ctx):
    import openpyxl
    wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    try:
        parts = []
        for ws in wb.worksheets:
            md = sheet_md(ws.title, ws.iter_rows(values_only=True), fname, ctx)
            if md:
                parts.append(md)
        return parts
    finally:
        wb.close()


def sheets_to_md(path, ctx):
    ext = path.suffix.lower()
    if ext in DELIM_EXTS:
        csv.field_size_limit(1 << 24)
        with open(path, newline="", encoding="utf-8-sig", errors="replace") as f:
            md = sheet_md(path.stem, csv.reader(f, delimiter=DELIM_EXTS[ext]), path.name, ctx)
        parts = [md] if md else []
    elif ext in (".xlsx", ".xlsm"):
        parts = xlsx_sheets(path, path.name, ctx)
    else:
        with tempfile.TemporaryDirectory() as td:
            parts = xlsx_sheets(soffice_convert(path, "xlsx", ctx, td), path.name, ctx)
    return titled(path, "\n\n".join(parts)) if parts else titled(path, "(no data)")


# ------------------------------------------------------------------ notebooks, data, mail

def ipynb_to_md(path, ctx):
    nb = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    lang = ((nb.get("metadata") or {}).get("language_info") or {}).get("name") or "python"
    out = []
    for c in nb.get("cells", []):
        src = c.get("source", "")
        src = "".join(src) if isinstance(src, list) else src
        if not src.strip():
            continue
        if c.get("cell_type") == "markdown":
            out.append(shift_headings(src.strip()))
        elif c.get("cell_type") == "code":
            out.append(fence(src, lang))
    return titled(path, "\n\n".join(out))


def fenced_to_md(path, ctx):
    if path.stat().st_size > ctx.opts["fenced_max_bytes"]:
        raise Skip("over size limit")
    text = path.read_text(encoding="utf-8", errors="replace")
    return titled(path, fence(text, path.suffix.lower().lstrip(".")))


def display_names(value):
    names = []
    for name, _addr in email.utils.getaddresses([str(value or "")]):
        names.append(name.strip() or "(unnamed)")
    return ", ".join(names)


def eml_to_md(path, ctx):
    with open(path, "rb") as f:
        msg = email.message_from_binary_file(f, policy=email.policy.default)
    lines = []
    if msg["Subject"]:
        lines.append("Subject: %s" % msg["Subject"])
    if msg["Date"]:
        lines.append("Date: %s" % msg["Date"])
    for h in ("From", "To"):
        if msg[h]:
            lines.append("%s: %s" % (h, display_names(msg[h])))
    body = msg.get_body(preferencelist=("plain",))
    if body is not None:
        text = body.get_content()
    else:
        html = msg.get_body(preferencelist=("html",))
        text = ""
        if html is not None:
            with tempfile.TemporaryDirectory() as td:
                hp = Path(td) / "m.html"
                hp.write_text(html.get_content(), encoding="utf-8")
                text = pandoc_md(hp, ctx)
    return titled(path, escape_headings("\n".join(lines)) + "\n\n" + escape_headings(text.strip()))


# ------------------------------------------------------------------ dispatch

def to_markdown(path, ctx=None):
    ctx = ctx or Ctx()
    ext = path.suffix.lower()
    if ext == ".pdf":
        return pdf_to_md(path, ctx)
    if ext in IMAGE_EXTS:
        return image_to_md(path, ctx)
    if ext in (".docx", ".odt", ".rtf", ".doc"):
        return doc_to_md(path, ctx)
    if ext in (".html", ".htm", ".epub"):
        return html_to_md(path, ctx)
    if ext in SLIDE_EXTS:
        return slides_to_md(path, ctx)
    if ext in SHEET_EXTS or ext in DELIM_EXTS:
        return sheets_to_md(path, ctx)
    if ext == ".ipynb":
        return ipynb_to_md(path, ctx)
    if ext in FENCED_EXTS:
        return fenced_to_md(path, ctx)
    if ext == ".eml":
        return eml_to_md(path, ctx)
    text = path.read_text(encoding="utf-8", errors="replace")
    if ext == ".md":
        return text
    if ext == ".tex":
        return tex_to_md(text)
    return escape_headings(text)


def hydrate(path):
    """Read one byte so a OneDrive or Google Drive placeholder downloads; False on failure."""
    try:
        with open(path, "rb") as f:
            f.read(1)
        return True
    except OSError:
        return False


SF_DATALESS = 0x40000000      # macOS st_flags: the content is only in the cloud, a read downloads it


def cloud_only(st):
    """Whether a stat result is of a file whose content is not on this disk."""
    return bool(getattr(st, "st_flags", 0) & SF_DATALESS)


H1_RE = r"(?m)^# \S"


def out_rel(label, rel):
    name = rel.name if rel.suffix.lower() == ".md" else rel.name + ".md"
    return Path(label) / rel.parent / name


NAME_SEP_RE = re.compile(r"[_.]+")


def manifest_key(path):
    """The manifest names a source by a hash of its path, so its file and folder names are
    never stored in state; the source itself is found again by discovery, not by this key."""
    return hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:32]


def is_manifest_key(k):
    return len(k) == 32 and all(c in "0123456789abcdef" for c in k)


def scrub_names(scanner, comps):
    """{component: (spelling, cats, drop)} for the labels, folder names and file stems in
    `comps`. File and folder names are text the corpus path, the title, the search index and
    every report would otherwise carry, so they take the same scan as document text. A name
    is read twice: as written, which the secret, email, id and denylist rules need; then in
    a filename context, with underscores and dots read as spaces and the first pass's
    placeholders in place, so a name beside an id ("Ann Lee 900123456") is seen as a name
    once the id reads [id]. A name with nothing to scrub keeps its exact spelling."""
    comps = sorted(set(comps))
    if not comps:
        return {}
    first = scanner.scan_groups([[c] for c in comps])
    spaced = [NAME_SEP_RE.sub(" ", f[0]).strip() or f[0] for f, _c, _d in first]
    second = scanner.scan_groups([[t] for t in spaced])
    out = {}
    for c, (f1, c1, d1), sp, (f2, c2, d2) in zip(comps, first, spaced, second):
        cats = {}
        for part in (c1, c2):
            for k, n in part.items():
                if not k.startswith("kept-"):   # keep counts describe the body's allowlist use
                    cats[k] = cats.get(k, 0) + n
        spelling = f2[0] if f2[0] != sp else f1[0]
        out[c] = (spelling, cats, d1 or d2)
    return out


def name_parts(rel):
    """(stem, suffix) of a file name. Only a known document type's suffix is a suffix; any
    other text after the last dot ("Report.Lastname") is part of the name and is scanned."""
    if rel.suffix.lower() in KNOWN_EXTS:
        return rel.stem, rel.suffix
    return rel.name, ""


def corpus_names(scanner, found):
    """For each discovered source {key: (path, label, rel)}, its corpus path (relative to the
    corpus folder), the scrubbed spelling of its file name for reports, the categories its
    names were scrubbed under, and a drop reason when a name pairs an anonymous id with a
    person. Names with nothing to scrub claim their paths first, so they keep their exact
    spelling; a path already claimed (compared without case, as macOS file systems do) gets
    a counter, in key order."""
    comps = set()
    for p, label, rel in found.values():
        comps.add(label)
        comps.update(rel.parent.parts)
        comps.add(name_parts(rel)[0])
    names = scrub_names(scanner, comps)
    plans = {}
    for key in sorted(found):
        p, label, rel = found[key]
        stem, suffix = name_parts(rel)
        parts = [label] + list(rel.parent.parts) + [stem]
        cats, drop, changed = {}, None, False
        spelled = []
        for c in parts:
            sp, cc, dd = names[c]
            spelled.append(sp)
            changed = changed or sp != c
            drop = drop or dd
            for k, n in cc.items():
                cats[k] = cats.get(k, 0) + n
        plans[key] = (changed, spelled, suffix, cats, drop)
    out, taken = {}, set()
    for key in sorted(plans, key=lambda k: (plans[k][0], k)):
        changed, spelled, suffix, cats, drop = plans[key]
        stem, n = spelled[-1], 1
        dest = out_rel(spelled[0], Path(*spelled[1:-1], stem + suffix))
        while str(dest).lower() in taken:
            n += 1
            dest = out_rel(spelled[0], Path(*spelled[1:-1], "%s (%d)%s" % (stem, n, suffix)))
        taken.add(str(dest).lower())
        out[key] = dict(out=dest, name=stem + suffix, title=stem, cats=cats, drop=drop)
    return out


def has_sibling_source(p):
    """A compiled or exported copy beside its source: the source is already indexed."""
    exts = (".tex", ".md", ".txt") if p.suffix.lower() == ".pdf" else (".md", ".txt")
    return any((p.with_suffix(e)).exists() for e in exts)


def supported_exts(opts):
    exts = TEXT_EXTS | FENCED_EXTS | RICH_EXTS | {".pdf"}
    return exts | IMAGE_EXTS if opts.get("ocr") else exts


def spec_label(spec):
    """The label a docs entry's documents are filed under: its `label`, else its folder's name."""
    return check_label(migrate_label(spec.get("label"))
                       or Path(os.path.expanduser(spec["path"])).name)


def glob_part_regex(part):
    """The regex text of one path part of a glob: `*` and `?` stay inside the part, a character
    class keeps its meaning (`[!x]` negates, and never matches `/`), and a `[` with no closing
    `]` is literal, as in fnmatch."""
    out, i = [], 0
    while i < len(part):
        c = part[i]
        j = -1
        if c == "[":
            j = i + 1 + (part[i + 1:i + 2] == "!")
            j = part.find("]", j + (part[j:j + 1] == "]"))
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif j > 0:
            body = part[i + 1:j]
            neg = body.startswith("!")
            # A `]` or `[` in the class is literal (a leading `]` is how a glob writes one), and
            # a negated class's body follows `^/` in the regex, so each is escaped.
            body = (body[1:] if neg else body).replace("\\", "\\\\").replace("]", "\\]").replace("[", "\\[")
            if body.startswith("^"):
                body = "\\" + body
            out.append("[^/%s]" % body if neg else "[%s]" % body)
            i = j
        else:
            out.append(re.escape(c))
        i += 1
    return "".join(out)


def normalize_glob(glob):
    """A docs glob without empty and `.` path parts: `./drafts` and `./private/**` mean
    `drafts` and `private/**`, the path as written relative to the docs folder."""
    return "/".join(x for x in str(glob).split("/") if x not in ("", "."))


def glob_regex(glob, *, case_sensitive=False):
    """A docs glob as a regex over a path relative to the docs folder, written with `/`: `*`,
    `?` and character classes stay inside one path part, and a `**` part matches any number of
    parts, none included. Excludes match without case; the missing-folder hold checks includes
    with the same case-sensitive wildcard matching as Path.glob."""
    parts = normalize_glob(glob).split("/") if normalize_glob(glob) else []
    rx = ""
    for n, part in enumerate(parts):
        last = n == len(parts) - 1
        if part == "**":
            rx += ".*" if last else "(?:[^/]+/)*"
        else:
            rx += glob_part_regex(part) + ("" if last else "/")
    return re.compile(rx + r"\Z", 0 if case_sensitive else re.I)


def exclude_glob(rel, globs):
    """The first of the exclude `globs` that leaves out the path `rel` (excluded_by), or None."""
    return next((g for g in globs or [] if excluded_by(rel, [glob_regex(g)])), None)


def excluded_by(rel, exclude_res):
    """Whether a path relative to the docs folder, or one of the folders it sits in, matches an
    exclude glob, so `drafts` and `**/attendance` leave out a whole folder."""
    parts = Path(rel).parts
    texts = ["/".join(parts[:n]) for n in range(1, len(parts) + 1)]
    return any(rx.match(t) for rx in exclude_res for t in texts)


# Why convert_docs removed a document from the corpus. Every removal is counted under one of
# these in the result's `removed_reasons`, so a run never drops a document without saying why.
REMOVED_NEVER = "the never-index rule"
REMOVED_EXCLUDED = "excluded by its docs entry's exclude globs"
REMOVED_ENTRY = "its docs entry is no longer in the registry"
REMOVED_MISSING = "its docs folder is missing"
REMOVED_UNVERIFIED = "its source selection cannot be verified while its docs folder is missing"
# How long a docs folder missing as a whole keeps its documents (settings.toml [docs]
# missing_hold_hours overrides it), counted from the first run that found it missing.
DEFAULT_MISSING_HOLD_S = 72 * 3600
REMOVED_GONE = "deleted, or no longer selected by its docs entry's include globs"
REMOVED_DROPPED = "dropped by the privacy scan"
# How the manifest's `skip` of a document the privacy scan dropped begins.
DROPPED_SKIP = "dropped: "
REMOVED_RENAMED = "converted again under a new name"
REMOVED_ORPHAN = "a corpus file no source accounts for"


class _DocSelection:
    def __init__(self, spec, private_path_re):
        self.base = Path(os.path.expanduser(spec["path"]))
        self.root = Path(os.path.realpath(self.base))
        self.allow = allowed_names(spec)
        self.private_re = private_path_re
        self.includes = spec.get("include") or ["**/*.md"]
        self.excludes = spec.get("exclude") or []
        file_includes = {normalize_glob(g) for g in self.includes if not g.endswith("/")}
        # Path.glob began including files in the results for a trailing ** in Python 3.13.
        self.file_includes = sorted(g for g in file_includes if g and
                                    (sys.version_info >= (3, 13) or g.split("/")[-1] != "**"))
        self.exclude_res = [glob_regex(g) for g in self.excludes]

    def never_hit(self, rel, real=None):
        return (never_index_hit(self.base.absolute().parts + rel.parts, self.private_re, allow=self.allow)
                or (real is not None and never_index_hit(real.parts, self.private_re, allow=self.allow)))

    def fingerprints(self):
        private_rule = (self.private_re.pattern, self.private_re.flags) if self.private_re else None
        return dict(entry=manifest_key(self.base.absolute()), root=manifest_key(self.root),
                    globs=manifest_key(json.dumps([self.file_includes,
                                                  sorted(set(map(normalize_glob, self.excludes))),
                                                  sorted(SKIP_DIRS)])),
                    never=manifest_key(json.dumps([sorted(NEVER_INDEX_WORDS), sorted(FILE_WORDS),
                                                  private_rule])))

    def evidence(self, rel, real, fingerprints):
        # Hash any waived names; their spelling may itself contain information the scan hides.
        folders = set(self.base.absolute().parts + rel.parent.parts + real.parent.parts)
        waived = sorted(manifest_key(name) for name in self.allow & folders if folder_word(name))
        return dict(fingerprints, direct=(real == self.root / rel), waived=waived)

    def held_removal(self, key, out, evidence, fingerprints):
        """Check a missing source without putting its unsanitized path in the manifest."""
        if evidence and set(evidence["waived"]) - {manifest_key(name) for name in self.allow}:
            return REMOVED_NEVER
        rendered = Path(*Path(out).parts[1:])
        # Conversion appends .md to non-Markdown names; verify either spelling against the
        # source hash before treating it as an actual path. Scrubbed names and collisions can
        # have neither spelling, so rely on the recorded policy only while it still matches.
        rel = next((p for p in (rendered, rendered.with_suffix(""))
                    if manifest_key(self.base / p) == key), None)
        same_root = evidence and evidence["root"] == fingerprints["root"]
        same_never = same_root and evidence["never"] == fingerprints["never"]
        if rel is None:
            if same_never and evidence["globs"] == fingerprints["globs"]:
                return None
            return REMOVED_UNVERIFIED
        direct = same_root and evidence["direct"]
        if self.never_hit(rel, self.root / rel if direct else None):
            return REMOVED_NEVER
        if (any(part in SKIP_DIRS or part.startswith(".") for part in rel.parts)
                or not any(glob_regex(g, case_sensitive=True).match(rel.as_posix())
                           for g in self.file_includes)):
            return REMOVED_GONE
        if excluded_by(rel, self.exclude_res):
            return REMOVED_EXCLUDED
        if direct or same_never:
            return None
        return REMOVED_UNVERIFIED


def discover(spec, opts=None, skipped=None, private_path_re=None, never=None, excluded=None,
             *, evidence=None):
    """Yield (source Path, label, relative Path) for every file the spec selects. A selected
    file that is not converted is appended to `skipped` as ((source, label, relative), reason);
    convert_docs reports it under its scrubbed name. A file whose full path, as listed or as
    a link resolves, is never-index (never_index_hit: the words on its folders, which include
    the docs folder and the folders above it, less the entry's allowed_names, and
    `private_path_re`) is not yielded; each one is appended to `never` (a list) when given, so
    the caller can report the count. A file the entry's `exclude` globs match (excluded_by),
    after its `include` globs selected it, is appended to `excluded` instead."""
    opts = dict(DEFAULT_OPTS, **(opts or {}))
    exts = supported_exts(opts)
    selection = _DocSelection(spec, private_path_re)
    base = selection.base
    label = spec_label(spec)
    seen = set()
    if not base.exists():
        return
    fingerprints = selection.fingerprints() if evidence is not None else None
    for pattern in selection.includes:
        for p in sorted(base.glob(pattern)):
            if not p.is_file() or p in seen:
                continue
            from fleetwatch import settings as fleet_settings
            if p.resolve().is_relative_to(Path(fleet_settings.state_dir()).resolve()):
                continue
            rel = p.relative_to(base)
            if any(part in SKIP_DIRS or part.startswith(".") for part in rel.parts):
                continue
            seen.add(p)
            # A link to a file outside the folder would index text the folder's audience was
            # never given (a cloned repo or an unpacked archive can carry such links).
            real = p.resolve()
            if not real.is_relative_to(selection.root):
                if skipped is not None:
                    skipped.append(((p, label, rel), "symlink outside the folder"))
                continue
            # The check covers the path as listed and the path the link resolves to, each
            # from the file system root, so the docs folder itself and a root link are checked.
            if selection.never_hit(rel, real):
                if never is not None:
                    never.append(p)
                continue
            if selection.exclude_res and excluded_by(rel, selection.exclude_res):
                if excluded is not None:
                    excluded.append(p)
                continue
            ext = p.suffix.lower()
            if ext not in exts:
                if skipped is not None:
                    skipped.append(((p, label, rel), "unsupported type"))
                continue
            if ext in SAME_STEM_EXTS and has_sibling_source(p):
                if skipped is not None:
                    skipped.append(((p, label, rel), "same-stem source beside it"))
                continue
            if evidence is not None:
                evidence[manifest_key(p)] = selection.evidence(rel, real, fingerprints)
            yield p, label, rel


def entry_key(path):
    """The key a run's per-entry counts are filed under in last_run.json: a hash of the docs
    folder's real path, so state names no folder."""
    return hashlib.sha256(os.path.realpath(os.path.expanduser(str(path))).encode("utf-8")).hexdigest()[:16]


# uncovered() walks the whole docs folder, so only commands a person runs count it (`index docs
# list`, `index docs add`), never a refresh; it stops at UNCOVERED_LIMIT files. A count of
# UNCOVERED_LARGE or more is more likely depth globs kept short on purpose (a folder of vendored
# checkouts) than a mistake, and the warning says so.
UNCOVERED_LIMIT = 10000
UNCOVERED_LARGE = 1000


def uncovered(spec, chosen, private_path_re=None, limit=None):
    """{include glob's last part: count} of files in the docs folder's subfolders whose name
    matches the last part of one of the entry's include globs, but that no include glob reaches:
    not in `chosen` (every file discover saw for this entry). Files the never-index rule, an
    exclude glob or SKIP_DIRS leave out are not counted; they are left out on purpose. The walk
    stops once the counts reach `limit` (default UNCOVERED_LIMIT; 0: no limit)."""
    limit = UNCOVERED_LIMIT if limit is None else limit
    base = Path(os.path.expanduser(spec["path"]))
    if not base.is_dir():
        return {}
    lasts = list(dict.fromkeys(g.split("/")[-1] for g in spec.get("include") or ["**/*.md"]))
    name_res = [(x, glob_regex(x)) for x in lasts if x and x != "**"]
    exclude_res = [glob_regex(g) for g in spec.get("exclude") or []]
    allow = allowed_names(spec)
    out = {}
    for root, dirs, names in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
        rel_root = Path(root).relative_to(base)
        if not rel_root.parts:
            continue
        for f in names:
            p = Path(root) / f
            if f.startswith(".") or p in chosen:
                continue
            last = next((x for x, rx in name_res if rx.match(f)), None)
            rel = rel_root / f
            if (last is None or (exclude_res and excluded_by(rel, exclude_res))
                    or never_index_hit(base.absolute().parts + rel.parts, private_path_re,
                                       allow=allow)):
                continue
            out[last] = out.get(last, 0) + 1
            if limit and sum(out.values()) >= limit:
                return out
    return out


def uncovered_text(counts, deep_ok=False, limit=None):
    """A warning line's text for uncovered() counts, or "" when there are none or the entry's
    `deep_ok` acknowledges files below its globs' depth. A count of UNCOVERED_LARGE or more says
    the depth globs may be deliberate; a count that reached `limit` (default UNCOVERED_LIMIT)
    reads "at least"."""
    if not counts or deep_ok:
        return ""
    limit = UNCOVERED_LIMIT if limit is None else limit
    n = sum(counts.values())
    which = (" or ".join("%r (%d)" % kv for kv in counts.items()) if len(counts) > 1
             else "%r" % next(iter(counts)))
    widen = " ".join("--include '**/%s'" % g for g in counts)
    if n >= UNCOVERED_LARGE:
        return ("%s%d files in subfolders match %s but no include glob reaches them. Include globs "
                "that stop at a depth are often deliberate, to leave out vendored or checked-out "
                "trees: if so, acknowledge it with `index docs add NAME --docs PATH --deep-ok` and "
                "this warning stops; if not, check what this would add before widening with %s"
                % ("at least " if limit and n >= limit else "", n, which, widen))
    return ("%d file%s in subfolders match%s %s but no include glob reaches %s; "
            "check what this would add before widening with %s"
            % (n, "" if n == 1 else "s", "es" if n == 1 else "", which,
               "it" if n == 1 else "them", widen))


def discover_entry(spec, opts=None, skipped=None, private_path_re=None, never=None,
                   excluded=None, coverage=True, *, evidence=None):
    """discover() for one docs entry, listed, with its counts for the run report: (files,
    dict(matched, excluded, never_index, missing, uncovered)). `skipped`, `never` and `excluded`
    grow as discover grows them. With `coverage` false the uncovered() walk is skipped."""
    skipped = [] if skipped is None else skipped
    never = [] if never is None else never
    excluded = [] if excluded is None else excluded
    n_skip, n_never, n_excl = len(skipped), len(never), len(excluded)
    got = list(discover(spec, opts, skipped, private_path_re, never, excluded, evidence=evidence))
    chosen = ({p for p, _l, _r in got} | set(never[n_never:]) | set(excluded[n_excl:])
              | {f[0] for f, _why in skipped[n_skip:]})
    stats = dict(matched=len(got), excluded=len(excluded) - n_excl,
                 never_index=len(never) - n_never,
                 missing=not Path(os.path.expanduser(spec["path"])).is_dir(),
                 uncovered=uncovered(spec, chosen, private_path_re) if coverage else {})
    return got, stats


def removal_reasons(specs, scanner, never, excluded=()):
    """A function (manifest key, corpus path or None) -> the REMOVED_* reason for a stored
    document no docs entry selected this run. The corpus path's first folder is its entry's
    label as scrub_names spells it, compared without case as the corpus folders are."""
    labels = {}
    for s in specs:
        labels[spec_label(s)] = Path(os.path.expanduser(s["path"])).is_dir()
    spelled = scrub_names(scanner, labels)
    live = {spelled[lb][0].casefold() for lb in labels}
    missing = {spelled[lb][0].casefold() for lb, present in labels.items() if not present}
    never_keys = {manifest_key(p) for p in never}
    excluded_keys = {manifest_key(p) for p in excluded}

    def why(key, out):
        if key in never_keys:
            return REMOVED_NEVER
        if key in excluded_keys:
            return REMOVED_EXCLUDED
        label = Path(out).parts[0].casefold() if out else None
        if label is not None and label not in live:
            return REMOVED_ENTRY
        if label is not None and label in missing:
            return REMOVED_MISSING
        return REMOVED_GONE
    return why


def options_key(opts):
    return hashlib.sha1(json.dumps([CONV_VERSION, opts], sort_keys=True).encode()).hexdigest()[:12]


def converted_file_intact(entry, out, corpus_dir, root):
    """Whether the corpus holds for a stored manifest entry exactly what the entry says: the
    file whose text it recorded or, for an entry that records a skip, nothing at `out`, the
    corpus path the document would have."""
    try:
        dest = safe_corpus_path(corpus_dir, entry.get("out") or out, root)
        if not entry.get("out"):
            return not dest.exists()
        return dest.is_file() and sha1_file(dest) == entry.get("text_sha")
    except (OSError, ValueError):
        return False


def source_intact(entry, path, st):
    """Whether a source whose size and time are those of its manifest entry still has the content
    the entry was converted from. One that cannot be read here without a download, or at all,
    keeps its entry."""
    try:
        return cloud_only(st) or sha1_file(path) == entry.get("sha1")
    except OSError:
        return True


def convert_docs(specs, corpus_dir, manifest_path, scanner, only=None, full=False, opts=None,
                 root=None, missing_hold_s=None, before_write=None, check_files=False):
    """Convert changed documents. `only` (a path) limits the run to that one source file and
    skips the deletion sweep. Returns dict(changed, removed, unchanged, errors, categories,
    skipped, by_type, dropped_columns, dropped). `opts` overrides DEFAULT_OPTS (the index's
    doc_options).

    `full` converts every document. `check_files` is for a run after an unfinished one, which may
    have written converted files and stopped before the manifest recorded them: a document whose
    converted file is not what its manifest entry says is converted again, even when its source
    is unchanged, and a source is compared by content, not only by size and time.

    A manifest entry stands only for text converted under the current scan and conversion rules.
    The rules are the manifest's `_scan_version` and `_conv`, or the entry's own `rules` when a
    one-file run converted it under others.

    File and folder names are scrubbed like text (scrub_names): the corpus path, an untitled
    document's title and every name in the result use the scrubbed spelling, and the
    manifest keys sources by a hash of their path. `changed`, `dropped` and the corpus side of
    `removed` are corpus paths; `skipped` and `errors` name files by their scrubbed names.

    A document the scanner drops (an anonymous id paired with a name, in its text or in its
    names) is never written: its manifest entry records the reason as `skip`, it is listed in
    `skipped` and `dropped`, its scan categories are counted, and an earlier copy of it in the
    corpus is removed. While it stays unchanged, later runs count it in `still_dropped` instead.

    `root` is the index's data folder (default: the corpus folder's parent). When the corpus
    folder or a folder between `root` and it is a symbolic link, nothing is converted, written
    or swept (ValueError).

    A docs entry whose whole folder is missing (an unmounted cloud drive, a renamed folder) keeps
    its documents for `missing_hold_s` seconds (default DEFAULT_MISSING_HOLD_S) from the first
    run that found it missing, provided the entry still selects them: they stay in the
    manifest and the corpus, counted in `held` and
    in the entry's counts (`held`, `missing_since`, `remove_after`). Past the hold they are
    removed under REMOVED_MISSING. Under changed scan or conversion rules nothing is held, since
    a document that cannot be read cannot be scrubbed again. The manifest's `_missing` keeps each
    missing entry's first-seen time, by entry_key."""
    root = Path(corpus_dir).parent if root is None else Path(root)
    link = link_below(root, corpus_dir)
    if link is not None:
        raise ValueError("the corpus folder %s passes through the symbolic link %s; nothing was "
                         "converted, written or removed" % (corpus_dir, link))
    ctx = Ctx(opts, manifest_path.parent)
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    stored_version = manifest.get("_scan_version")
    conv_key = options_key(ctx.opts)
    # Files scrubbed or converted under older rules are all reconverted. A one-file run under
    # new rules converts its file afresh and leaves the stored version, so the next full run
    # still reconverts the rest; it records its own rules on the entry, because the stored
    # version does not describe that text.
    rules, stored_rules = [scanner.version, conv_key], [stored_version, manifest.get("_conv")]
    rules_changed = rules != stored_rules
    if only is None and rules_changed:
        full = True
    found_skipped = []
    files = {}
    private_re = getattr(getattr(scanner, "rules", None), "private_path_re", None)
    never, excluded = [], []
    entries_stats, evidence = {}, {}
    # No uncovered() walk here: a refresh reads only as deep as the include globs reach.
    for spec in specs:
        got, stats = discover_entry(spec, ctx.opts, found_skipped, private_re, never, excluded,
                                    coverage=False, evidence=evidence)
        entries_stats[entry_key(spec["path"])] = stats
        for p, label, rel in got:
            files[manifest_key(p)] = (p, label, rel)
    named = corpus_names(scanner, dict(files, **{manifest_key(f[0]): f for f, _w in found_skipped}))
    skipped = [(named[manifest_key(f[0])]["name"], why) for f, why in found_skipped]
    stored = manifest.get("files", {})
    # A manifest written before names were scrubbed is keyed by source path; it is rekeyed
    # here so no source path stays in state.
    stored = {(k if is_manifest_key(k) else manifest_key(k)): e for k, e in stored.items()}
    current = {k: e for k, e in stored.items() if e.get("rules", stored_rules) == rules}
    entries = {} if full else current
    if check_files:
        entries = {k: e for k, e in entries.items() if k in files
                   and converted_file_intact(e, named[k]["out"], corpus_dir, root)}
    new_entries = dict(stored) if only else {}
    res = dict(changed=[], removed=[], unchanged=0, errors=[], categories={}, skipped=skipped,
               by_type={}, dropped_columns=ctx.dropped, recalculated=0, recalc_failed=0,
               dropped=[], still_dropped=0, never_index=len(never), removed_reasons={}, entries=entries_stats,
               held=0)
    was_missing = manifest.get("_missing") if isinstance(manifest.get("_missing"), dict) else {}
    missing_now = was_missing if only else {}
    missing_reasons = {}
    held = {} if only else _held_documents(specs, entries_stats, current, files, scanner, was_missing,
                                           missing_now, rules_changed, missing_hold_s, private_re,
                                           missing_reasons)

    def removed(out, why):
        res["removed"].append(out)
        res["removed_reasons"][why] = res["removed_reasons"].get(why, 0) + 1
    targets = files
    if only:
        only_path = Path(os.path.expanduser(only))
        want_path = only_path.resolve()
        want = str(want_path)
        targets = {k: v for k, v in files.items() if str(v[0].resolve()) == want}
        if not targets:
            for spec in specs:
                base = Path(os.path.expanduser(spec["path"]))
                if any(str(Path(x).resolve()) == want for x in excluded) and want_path.is_relative_to(base.resolve()):
                    g = exclude_glob(want_path.relative_to(base.resolve()), spec.get("exclude"))
                    if g is not None:
                        raise Excluded("%s is left out by the exclude glob %r of docs entry %s, so it is "
                                       "not indexed; remove that glob from the entry to index it"
                                       % (only, g, spec_label(spec)))
            is_file = not want_path.is_dir()
            # The allowed names of the entries whose folder holds the file waive the folder test,
            # as they do when discover walks that folder.
            allow = frozenset().union(*(
                allowed_names(s) for s in specs
                if want_path.is_relative_to(Path(os.path.expanduser(s["path"])).resolve())
                or only_path.absolute().is_relative_to(Path(os.path.expanduser(s["path"])).absolute())))
            if (any(str(Path(n).resolve()) == want for n in never)
                    or never_index_hit(only_path.absolute().parts, private_re, is_file=is_file, allow=allow)
                    or never_index_hit(want_path.parts, private_re, is_file=is_file, allow=allow)):
                raise NeverIndexed("%s is skipped by the never-index rule (a folder or file name that "
                                   "marks roster, grade, identity or instructor material), so it "
                                   "is never indexed" % only)
            raise NotSelected("%s is not selected by any docs entry of this index" % only)

    def unchanged(name, entry):
        res["unchanged"] += 1
        if entry.get("skip"):
            skipped.append((name, entry["skip"]))
            res["still_dropped"] += entry["skip"].startswith(DROPPED_SKIP)
    todo = []
    for key, (p, label, rel) in targets.items():
        st = p.stat()
        nm = named[key]
        old = entries.get(key)
        # An entry whose corpus file sits under another spelling (written before names were
        # scrubbed, or before a scan rule changed its name) is converted again, so the old
        # file is swept and its title rewritten.
        if old and old.get("out") and old["out"] != str(nm["out"]):
            old = None
        if old and nm["drop"] and not old.get("skip"):
            old = None      # its name now drops it; convert so the drop removes its file
        if (old and old["mtime"] == st.st_mtime and old["size"] == st.st_size
                and (not check_files or source_intact(old, p, st))):
            new_entries[key] = dict(old, selection=evidence[key]) if old.get("out") else old
            unchanged(nm["name"], old)
            continue
        if not hydrate(p):
            skipped.append((nm["name"], "cloud-only file not available"))
            if key in entries:
                new_entries[key] = entries[key]
            continue
        sha = sha1_file(p)
        if old and old["sha1"] == sha:
            new_entries[key] = dict(old, mtime=st.st_mtime, size=st.st_size)
            if old.get("out"):
                new_entries[key]["selection"] = evidence[key]
            unchanged(nm["name"], old)
            continue
        todo.append((key, p, label, rel, st, sha))
    # Documents a one-file run converted under other rules: the old index may hold their text.
    res["other_rules"] = 0 if only or rules_changed else len(stored) - len(current)
    texts, kept = [], []
    for key, p, label, rel, st, sha in todo:
        nm = named[key]
        try:
            md = to_markdown(p, ctx)
        except Skip as e:
            skipped.append((nm["name"], str(e)))
            new_entries[key] = dict(mtime=st.st_mtime, size=st.st_size, sha1=sha, out=None, skip=str(e))
            continue
        except Exception as e:
            res["errors"].append("%s: %s" % (nm["name"], type(e).__name__))
            skipped.append((nm["name"], "conversion failed"))
            new_entries[key] = dict(mtime=st.st_mtime, size=st.st_size, sha1=sha, out=None,
                                    skip="conversion failed")
            continue
        if not md.strip():
            md = "(empty)"
        texts.append(md)
        kept.append((key, p, label, rel, st, sha))
    def mark(changes_existing):
        if before_write is not None:
            before_write(changes_existing)

    if texts:
        seen_text = {e["text_sha"]: k for k, e in new_entries.items() if e.get("text_sha") and k in files}
        scanned = scanner.scan_groups([[t] for t in texts])
        for (key, p, label, rel, st, sha), (fields, cats, drop) in zip(kept, scanned):
            nm = named[key]
            out = str(nm["out"])
            # A document with no H1 gets its scrubbed file stem as one.
            untitled = not re.search(H1_RE, fields[0].rstrip() + "\n")
            cats = dict(cats)
            for c, n in nm["cats"].items():
                cats[c] = cats.get(c, 0) + n
            drop = drop or nm["drop"]
            if drop:
                why = DROPPED_SKIP + drop
                skipped.append((nm["name"], why))
                res["dropped"].append(out)
                for c, n in cats.items():
                    res["categories"][c] = res["categories"].get(c, 0) + n
                old_out = (stored.get(key) or {}).get("out")
                new_entries[key] = dict(mtime=st.st_mtime, size=st.st_size, sha1=sha, out=None,
                                        scan=cats, skip=why)
                if old_out and safe_corpus_path(corpus_dir, old_out, root).exists():
                    mark(True)
                    safe_corpus_path(corpus_dir, old_out, root).unlink()
                    removed(old_out, REMOVED_DROPPED)
                continue
            body = fields[0].rstrip() + "\n"
            if untitled:
                body = "# %s\n\n%s" % (nm["title"], body)
            tsha = hashlib.sha1(body.encode("utf-8")).hexdigest()
            if p.suffix.lower() != ".md" and seen_text.get(tsha, key) != key:
                skipped.append((nm["name"], "same text as another file"))
                new_entries[key] = dict(mtime=st.st_mtime, size=st.st_size, sha1=sha, out=None,
                                        skip="same text as another file")
                continue
            seen_text[tsha] = key
            dest = safe_corpus_path(corpus_dir, out, root)
            mark(dest.exists() or bool((stored.get(key) or {}).get("out")))
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.unlink(missing_ok=True)    # an unreadable file could not be written over
            dest.write_text(body)
            # A one-file run skips the sweep, so this file's copy under its old spelling (an
            # older rule left more of its name) is removed here.
            old_out = (stored.get(key) or {}).get("out")
            if (only and old_out and old_out != out and safe_corpus_path(corpus_dir, old_out, root).exists()
                    and not any(e.get("out") == old_out for k, e in new_entries.items() if k != key)):
                mark(True)
                safe_corpus_path(corpus_dir, old_out, root).unlink()
                removed(old_out, REMOVED_RENAMED)
            # Which of two names that scrub to one spelling gets it depends on every name and rule, so
            # a one-file run can write over another document's file: that entry no longer holds.
            if only:
                for k in [k for k, e in new_entries.items()
                          if k != key and (e.get("out") or "").casefold() == out.casefold()]:
                    del new_entries[k]
            new_entries[key] = dict(mtime=st.st_mtime, size=st.st_size, sha1=sha,
                                    out=out, scan=cats, text_sha=tsha, selection=evidence[key])
            res["changed"].append(out)
            ext = p.suffix.lower()
            res["by_type"][ext] = res["by_type"].get(ext, 0) + 1
            for c, n in cats.items():
                res["categories"][c] = res["categories"].get(c, 0) + n
    if only and rules_changed:
        for key, *_ in todo:
            new_entries[key]["rules"] = rules
    if only is None:
        wanted = {e["out"] for k, e in new_entries.items() if k in files and e.get("out")}
        wanted |= {e["out"] for e in held.values()}
        by_case = {out.casefold(): out for out in wanted}
        why_removed = removal_reasons(specs, scanner, never, excluded)
        gone = {e["out"]: missing_reasons.get(k) or why_removed(k, e["out"]) for k, e in stored.items()
                if k not in files and k not in held and e.get("out")}
        for k, e in list(new_entries.items()):
            if k not in files:
                removed(e.get("out") or k, why_removed(k, e.get("out")))
                del new_entries[k]
        new_entries.update(held)
        res["held"] = len(held)
        if corpus_dir.exists():
            for p in list(converted_files(corpus_dir)):
                rp = str(p.relative_to(corpus_dir))
                twin = by_case.get(rp.casefold())
                if rp not in wanted and not (twin and same_file(p, corpus_dir / twin)):
                    mark(True)
                    p.unlink()
                    if rp not in res["removed"]:
                        removed(rp, gone.get(rp, REMOVED_ORPHAN))
    res["recalculated"], res["recalc_failed"] = ctx.recalculated, ctx.recalc_failed
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(dict(_scan_version=stored_version if only else scanner.version,
                                             _conv=manifest.get("_conv") if only else conv_key,
                                             files=new_entries, _missing=missing_now),
                                        indent=1))
    return res


def _held_documents(specs, entries_stats, stored, files, scanner, was_missing, missing_now,
                    rules_changed, hold_s, private_re, missing_reasons):
    """{manifest key: stored entry} of the documents convert_docs keeps for docs entries whose
    folder is missing as a whole and still within the hold; records each missing entry's
    first-seen time in `missing_now` and its hold in its counts. A document is matched to its
    entry by the first folder of its corpus path, the entry's label as scrub_names spells it, and
    is held only when no entry whose folder is present has that label."""
    if not any((entries_stats.get(entry_key(s["path"])) or {}).get("missing") for s in specs):
        return {}
    hold_s = DEFAULT_MISSING_HOLD_S if hold_s is None else hold_s
    now = time.time()
    spelled = scrub_names(scanner, {spec_label(s) for s in specs})
    present, missing = set(), {}
    for spec in specs:
        label = spelled[spec_label(spec)][0].casefold()
        key = entry_key(spec["path"])
        st = entries_stats.get(key) or {}
        if not st.get("missing"):
            present.add(label)
            continue
        try:
            since = float(was_missing.get(key, now))
        except (TypeError, ValueError):
            since = now
        missing_now[key] = since
        st["missing_since"] = since
        if not rules_changed and now - since < hold_s:
            st["remove_after"], st["held"] = since + hold_s, 0
        selection = _DocSelection(spec, private_re)
        missing.setdefault(label, []).append((selection, selection.fingerprints(), st))
    out = {}
    for k, e in stored.items():
        if k in files or not e.get("out"):
            continue
        label = Path(e["out"]).parts[0].casefold()
        if label in present:
            continue
        evidence = e.get("selection")
        for selection, fingerprints, st in missing.get(label, ()):
            if evidence and evidence["entry"] != fingerprints["entry"]:
                continue
            reason = selection.held_removal(k, e["out"], evidence, fingerprints)
            if reason:
                missing_reasons[k] = reason
            elif "remove_after" in st:
                out[k] = e
                st["held"] += 1
                break
    return out
