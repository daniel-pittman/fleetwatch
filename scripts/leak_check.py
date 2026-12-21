#!/usr/bin/env python3
"""Fail when tracked files (or commit messages) carry personal or secret material.

Categories: home-directory paths, email addresses, cloud-drive path fragments,
private-key and token shapes, coupling to one person's setup (a private folder under the
home .claude/, a program fleetwatch runs without declaring it), and an optional private
term list.

The private list is a text file named by FLEETWATCH_LEAK_TERMS. Terms match
case-insensitively as substrings by default. Prefix an entry with `word:` to require
non-word characters or the start or end of the line around the term. `#` starts a
comment. Keep this file outside the repository.

`allow owner/repo: term` exempts that term from the private list for the named
repository. Use `--repo owner/repo` to name the target of a `--text` scan. Tracked
files, messages, and history use the push destination when `--push-url` is given,
or the checkout's origin remote otherwise. Without a known target, all private
terms apply.

When FLEETWATCH_LEAK_TERMS is not set, ~/.config/fleetwatch-leak-terms.txt is used if it
exists. FLEETWATCH_LEAK_EXTRA_TERMS optionally adds files in the same format, separated
by os.pathsep. It defaults to empty. Each missing extra file is skipped with a warning.

Usage:
    leak_check.py                     scan every tracked file
    leak_check.py --messages RANGE    scan commit messages in a git revision range
    leak_check.py --history RANGE     scan the lines each commit in RANGE adds, the paths it
                                      touches, and its author and committer addresses
    leak_check.py --authors RANGE     scan only the author and committer addresses in RANGE
    leak_check.py --text FILE         scan one body (an issue, a pull request, a comment) before
                                      posting it; FILE "-" reads stdin
    --repo OWNER/REPO                 target repository for --text, for private term exemptions
    --push-url URL                    push destination for tracked files, messages and history
    --root PATH                       the repository to scan; default: the current folder's

Exit status: 0 clean, 1 a hit, 2 a usage error.
"""
import argparse
import os
import re
import subprocess
import sys
from urllib.parse import urlsplit

ENV_TERMS = "FLEETWATCH_LEAK_TERMS"
ENV_EXTRA_TERMS = "FLEETWATCH_LEAK_EXTRA_TERMS"
DEFAULT_TERMS = os.path.join("~", ".config", "fleetwatch-leak-terms.txt")
REPO_ID = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
TERM_ALLOW = re.compile(r"allow (" + REPO_ID.pattern + r"):\s*(.+)")

# Placeholder user names that may appear in a path.
FICTIONAL_USERS = {
    "alex", "example", "jane", "me", "name", "someone", "sam", "user", "username", "you",
    "yourname", "your-name", "dev", "demo", "test", "runner", "x", "u", "xyz",
}
# Domains and suffixes that cannot reach a real person.
# A company domain is not safe as a whole: its people have addresses there too. The
# co-author trailer's noreply address passes through SAFE_EMAIL_LOCALPARTS.
SAFE_EMAIL_DOMAINS = ("example.com", "example.org", "example.net", "users.noreply.github.com",
                      "noreply.github.com")
SAFE_EMAIL_SUFFIXES = (".invalid", ".test", ".example", ".localhost")
SAFE_EMAIL_LOCALPARTS = ("noreply", "no-reply")

HOME_PATH = re.compile(r"(?<![\w.])/(?:Users|home)/([A-Za-z0-9._-]+)")
# Claude Code names a project folder after its path with "/" turned into "-":
# -Users-<name>-git-repo. The name is the segment after Users or home.
HOME_SLUG = re.compile(r"(?<![\w-])-(?:Users|home)-([A-Za-z0-9._]+)")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})\b")
CLOUD_DRIVE = re.compile(
    r"CloudStorage|Mobile Documents|com~apple~CloudDocs|Google ?Drive|GoogleDrive|OneDrive|Dropbox"
    r"|iCloud ?Drive|/My Drive/", re.IGNORECASE)
SECRET_SHAPES = {
    "private key block": re.compile(r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----"),
    "GitHub token": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})"),
    "Anthropic key": re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}"),
    "AWS access key id": re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    "Slack token": re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    "Google API key": re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    "generic bearer secret": re.compile(r"(?i)\b(?:api[_-]?key|secret|token|password)\s*[:=]\s*[\"'][A-Za-z0-9+/_-]{24,}[\"']"),
}


# Coupling: shapes that tie the code to one person's setup, found without a private list.
# Rule a: a path under the home folder's .claude/ other than the folders and files Claude Code
# writes there and fleetwatch reads. The path must start at the home folder (~, $HOME, a name
# holding "home", or /Users/<name>), so a project's own .claude/ folder is not matched.
CLAUDE_OWN = {"projects", "sessions", "jobs", "plugins", "state", "settings.json", "history.jsonl", "CLAUDE.md"}
HOME_CLAUDE = re.compile(
    r"(?:~|\$\{?HOME\}?|[\"']~[\"']|\b\w*home\w*(?:\(\))?|/(?:Users|home)/[\w.-]+)"
    r"\s*[/,]\s*[\"']?\.claude(?:/|[\"']\s*[,/]\s*[\"'])([A-Za-z0-9._-]+)", re.IGNORECASE)
# Rule b: a program run by name from fleetwatch/ that fleetwatch/dependencies.py does not declare
# as a Tool, so `fleetwatch doctor` cannot report it missing. These basics need no declaration:
OS_BASICS = {
    "ps": "POSIX; every macOS and Linux install has it",
    "launchctl": "macOS's own service manager, run only on macOS",
    "systemctl": "systemd's service manager, run only on Linux; the scheduler reports its absence",
    "textutil": "ships with macOS and is run only there",
    "fleetwatch": "fleetwatch itself",
}
# The forms the code names a program in: which(), an argument list given to a run call or held
# in an argv variable, an environment override's default, and a default argument.
_PROGRAM = r"[\"']([A-Za-z][\w.+-]*)"
PROGRAM_FORMS = [re.compile(rx) for rx in (
    r"\bwhich\(\s*" + _PROGRAM + r"[\"']",
    r"\b(?:run|run_cmd|Popen|popen|check_output|check_call|call|CompletedProcess|exec\w*)\(\s*\[\s*" + _PROGRAM + r"[\"']",
    r"\b(?:cmd|argv|default|command)\s*=\s*\[\s*" + _PROGRAM + r"[\"']",
    r"(?:shlex\.split\(\s*os\.environ\.get\(\s*[\"']\w+|environ\.get\(\s*[\"']\w+_CMD)[\"']\s*,\s*" + _PROGRAM
    + r"(?=[\s\"'])",
    r"\bshlex\.split\(.*\bor\s+" + _PROGRAM + r"[\"']\s*\)",
    r"\bexe\s*=\s*" + _PROGRAM + r"[\"']",
    r"\breturn\s*\[\s*" + _PROGRAM + r"[\"']\s*\]",
)]
TOOL_DECL = re.compile(r"^\s*Tool\(\s*\"([^\"]+)\"", re.MULTILINE)


# Findings that are the point of the file: detectors name what they detect, and their
# tests plant fictional examples of it. Each entry is (path, category, excerpt); an
# excerpt of None allows the whole category in that file. Keep this list short.
ALLOWED = [
    ("fleetwatch/memory/doc_corpus.py", "cloud drive path", None),
    ("fleetwatch/resume.py", "cloud drive path", None),
    ("tests/test_resume.py", "cloud drive path", None),
    ("tests/test_resume.py", "email", "GoogleDrive-a@b.com"),
    ("fleetwatch/memory/privacy_scan.py", "email", "git@github.com"),
    ("tests/indexer_checks/scrub_controls.py", "email", "jane.doe@somewhere-else.org"),
    ("tests/indexer_checks/scrub_controls.py", "email", "planted.person@gmail.com"),
    ("tests/test_scrub_security.py", "Anthropic key", None),
    ("tests/test_scrub_security.py", "generic bearer secret", None),
]


# This file spells out the patterns and the allowlist, so it cannot scan itself.
SELF = "scripts/leak_check.py"


def allowed(path, category, excerpt):
    return any(path == p and category == c and (e is None or e == excerpt) for p, c, e in ALLOWED)


def read_term_lines(path):
    with open(os.path.expanduser(path), encoding="utf-8") as fh:
        return [line.split("#", 1)[0].strip() for line in fh]


def load_terms(path=None, *, repo=None):
    """Load substring and whole-word rules from the primary and any extra term files."""
    path = path or terms_path()
    lines = read_term_lines(path) if path else []
    for index, extra in enumerate(os.environ.get(ENV_EXTRA_TERMS, "").split(os.pathsep), 1):
        if not extra:
            continue
        try:
            lines.extend(read_term_lines(extra))
        except FileNotFoundError:
            print("warning: skipping missing file in %s entry %d" % (ENV_EXTRA_TERMS, index), file=sys.stderr)

    entries = []
    exempt = set()
    for line in lines:
        if rule := TERM_ALLOW.fullmatch(line):
            if rule[1] == repo:
                exempt.add(rule[2].lower())
        elif line:
            entries.append(line)

    terms = []
    for line in entries:
        whole_word = line.startswith("word:")
        term = line.removeprefix("word:").strip()
        if not term or term.lower() in exempt:
            continue
        if whole_word:
            terms.append(re.compile(r"(?<!\w)" + re.escape(term) + r"(?!\w)", re.IGNORECASE))
        else:
            terms.append(term.lower())
    return terms


def matching_terms(text, terms):
    """Yield each private substring or whole-word pattern that matches `text`."""
    low = text.lower()
    for term in terms:
        matched = term in low if isinstance(term, str) else term.search(text)
        if matched:
            yield term


def declared_tools(root):
    """The program names fleetwatch/dependencies.py declares as Tools, or None when it has none
    (another repository): rule b then does not run."""
    try:
        with open(os.path.join(root, "fleetwatch", "dependencies.py"), encoding="utf-8") as fh:
            names = set(TOOL_DECL.findall(fh.read()))
    except OSError:
        return None
    return names or None


def coupling_hits(line, path=None, tools=None):
    """Rule a on any text; rule b on a line of a fleetwatch/ Python file, given the declared Tools."""
    found = ["~/.claude/" + m.group(1) for m in HOME_CLAUDE.finditer(line) if m.group(1) not in CLAUDE_OWN]
    if tools is not None and path and path.startswith("fleetwatch/") and path.endswith(".py"):
        for rx in PROGRAM_FORMS:
            found += ["undeclared program %s" % m.group(1) for m in rx.finditer(line)
                      if m.group(1) not in tools and m.group(1) not in OS_BASICS]
    return list(dict.fromkeys(found))


def scan_text(text, terms=(), path=None, tools=None):
    """Return (category, line number, excerpt) for every hit in `text`. `path` and `tools` turn on
    the undeclared-program rule for a fleetwatch/ source file."""
    hits = []
    for n, line in enumerate(text.splitlines(), 1):
        hits += [("coupling", n, e) for e in coupling_hits(line, path, tools)]
        for rx in (HOME_PATH, HOME_SLUG):
            for m in rx.finditer(line):
                if m.group(1).lower() not in FICTIONAL_USERS:
                    hits.append(("home path", n, m.group(0)))
        for m in EMAIL.finditer(line):
            domain = m.group(1).lower()
            local = m.group(0).split("@", 1)[0].lower()
            if (domain in SAFE_EMAIL_DOMAINS or domain.endswith(SAFE_EMAIL_SUFFIXES)
                    or local in SAFE_EMAIL_LOCALPARTS):
                continue
            # A pinned requirement such as `name==1.0@sha` is not an address.
            hits.append(("email", n, m.group(0)))
        for m in CLOUD_DRIVE.finditer(line):
            hits.append(("cloud drive path", n, m.group(0)))
        for label, rx in SECRET_SHAPES.items():
            if rx.search(line):
                hits.append((label, n, "<redacted>"))
        hits += [("private term", n, "<redacted>") for _ in matching_terms(line, terms)]
    return hits


def tracked_files(root):
    out = subprocess.run(["git", "-C", root, "ls-files", "-z"], capture_output=True, check=True).stdout
    return [p for p in out.decode("utf-8").split("\0") if p]


def scan_tree(root, terms=()):
    """Return {path: [(category, line, excerpt), ...]} for every tracked text file."""
    found = {}
    tools = declared_tools(root)
    for rel in tracked_files(root):
        if rel == SELF:
            continue
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        except UnicodeDecodeError:
            continue  # binary asset
        hits = [h for h in scan_text(text, terms, rel, tools) if not allowed(rel, h[0], h[2])]
        # A path can carry a personal term too.
        hits += [(c, 0, e) for c, _, e in scan_text(rel, terms)]
        if hits:
            found[rel] = hits
    return found


def scan_messages(root, rev_range, terms=()):
    out = subprocess.run(["git", "-C", root, "log", "--format=%H%n%an <%ae>%n%B%x00", rev_range],
                         capture_output=True, check=True).stdout.decode("utf-8", "replace")
    found = {}
    for entry in out.split("\0"):
        entry = entry.strip("\n")
        if not entry:
            continue
        sha = entry.split("\n", 1)[0][:12]
        # The author line is the committer's own identity; scan the message body only.
        body = entry.split("\n", 2)[2] if entry.count("\n") >= 2 else ""
        hits = scan_text(body, terms)
        if hits:
            found["commit " + sha] = hits
    return found


def address_hits(label, address, terms=()):
    """Hits for one author or committer address: any address scan_text would flag, and
    any private term in it."""
    return [(label, 0, address if c == "email" else "<redacted>")
            for c, _, _ in scan_text(address, terms) if c in ("email", "private term")]


def identity_hits(author, committer, terms=()):
    """Hits for one commit's author address, and its committer address when that differs."""
    hits = address_hits("author email", author, terms) if author else []
    if committer and committer != author:
        hits += address_hits("committer email", committer, terms)
    return hits


def scan_authors(root, rev_range, terms=()):
    """Return {"commit <sha>": hits} for the author and committer addresses of every commit in
    `rev_range`, and nothing else."""
    out = subprocess.run(["git", "-C", root, "log", "--format=%H%x00%ae%x00%ce", rev_range],
                         capture_output=True, check=True).stdout.decode("utf-8", "replace")
    found = {}
    for line in out.splitlines():
        sha, _, rest = line.partition("\0")
        author, _, committer = rest.partition("\0")
        hits = identity_hits(author, committer, terms)
        if hits:
            found["commit " + sha[:12]] = hits
    return found


def scan_history(root, rev_range, terms=()):
    """Return {"commit <sha> <path>": hits} for the lines every commit in `rev_range` adds
    (so a line added and later deleted is still found), the paths it touches, and
    {"commit <sha>": hits} for its author and committer addresses. Message bodies are
    --messages' job."""
    out = subprocess.run(["git", "-C", root, "log", "-p", "--no-color", "--no-renames",
                          "--unified=0", "--no-ext-diff", "--format=%x00%H%n%ae%n%ce", rev_range],
                         capture_output=True, check=True).stdout.decode("utf-8", "replace")
    found = {}
    tools = declared_tools(root)
    for entry in out.split("\0"):
        if not entry.strip():
            continue
        head, _, diff = entry.partition("\n\n")
        lines = head.split("\n")
        sha = lines[0][:12]
        ids = identity_hits(lines[1] if len(lines) > 1 else "", lines[2] if len(lines) > 2 else "", terms)
        if ids:
            found["commit " + sha] = ids
        path, n = None, 0
        for line in diff.split("\n"):
            if line.startswith("+++ "):
                path = line[6:] if line.startswith("+++ b/") else None
                n = 0
                if path and path != SELF:
                    hits = [(c, 0, e) for c, _, e in scan_text(path, terms)]
                    if hits:
                        found.setdefault("commit %s %s" % (sha, path), []).extend(hits)
                continue
            if line.startswith("@@"):
                m = re.match(r"@@ -\S+ \+(\d+)", line)
                n = int(m.group(1)) if m else 0
                continue
            if line.startswith("+") and path and path != SELF:
                hits = [(c, n, e) for c, _, e in scan_text(line[1:], terms, path, tools) if not allowed(path, c, e)]
                if hits:
                    found.setdefault("commit %s %s" % (sha, path), []).extend(hits)
                n += 1
    return found


def report(found, show_excerpts=True, *, terms=()):
    for path, hits in sorted(found.items()):
        location = "<redacted>" if any(matching_terms(path, terms)) else path
        for cat, n, excerpt in hits:
            where = "%s:%s" % (location, n) if n else location
            details = report_details(excerpt, terms) if show_excerpts else ""
            print("%s: %s%s" % (where, cat, details))


def report_details(excerpt, terms):
    if excerpt == "<redacted>" or any(matching_terms(excerpt, terms)):
        return ""
    return " (%s)" % excerpt


def report_text(hits, terms=()):
    for cat, n, excerpt in hits:
        print("line %d: %s%s" % (n, cat, report_details(excerpt, terms)))


def terms_path():
    """The private list's file: FLEETWATCH_LEAK_TERMS, else the default file when it exists, else None."""
    if os.environ.get(ENV_TERMS):
        return os.environ[ENV_TERMS]
    default = os.path.expanduser(DEFAULT_TERMS)
    return default if os.path.isfile(default) else None


def git_toplevel(folder):
    probe = subprocess.run(["git", "-C", folder, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return probe.stdout.strip() if probe.returncode == 0 else None


def origin_repo(root):
    """Return the origin remote's owner/repo if its URL identifies one."""
    probe = subprocess.run(["git", "-C", root, "remote", "get-url", "origin"], capture_output=True, text=True)
    return remote_repo(probe.stdout.strip()) if probe.returncode == 0 else None


def remote_repo(remote):
    """Return the owner/repo from a network Git URL, or None for an unknown destination."""
    if "://" in remote:
        try:
            url = urlsplit(remote)
        except ValueError:
            return None
        if not url.hostname or url.scheme == "file":
            return None
        path = url.path.removeprefix("/")
    else:
        scp = re.fullmatch(r"(?:[^@/:\s]+@)?(?:\[[^\]]+\]|[^@/:\s]+):/?(.+)", remote)
        if not scp:
            return None
        path = scp[1]
    repo = path.rstrip("/").removesuffix(".git")
    return repo if REPO_ID.fullmatch(repo) else None


def parse_args(argv):
    p = argparse.ArgumentParser(prog="leak_check.py", description=__doc__.split("\n", 1)[0])
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--messages", metavar="RANGE", help="scan commit messages in a revision range")
    mode.add_argument("--history", metavar="RANGE", help="scan what each commit in a revision range adds")
    mode.add_argument("--authors", metavar="RANGE",
                      help="scan only the author and committer addresses in a revision range")
    mode.add_argument("--text", metavar="FILE", help="scan one body before posting it; - reads stdin")
    target = p.add_mutually_exclusive_group()
    target.add_argument("--repo", metavar="OWNER/REPO",
                        help="target repository for --text, for private term exemptions")
    target.add_argument("--push-url", metavar="URL", help="push destination for tracked files, messages and history")
    p.add_argument("--root", metavar="PATH", help="the repository to scan (default: the current folder's)")
    args = p.parse_args(argv)
    if args.repo is not None:
        if args.text is None:
            p.error("--repo requires --text")
        if not REPO_ID.fullmatch(args.repo):
            p.error("--repo must be in owner/repo form")
    if args.push_url is not None and (args.text is not None or args.authors is not None):
        p.error("--push-url applies only to tracked files, messages and history")
    return args


def main(argv):
    args = parse_args(argv[1:])
    repo = args.repo
    if args.text is None:
        folder = args.root or os.getcwd()
        root = git_toplevel(folder)
        if root is None:
            print("leak_check.py: %s is not inside a git repository; name one with --root" % folder, file=sys.stderr)
            return 2
        if args.authors is None:
            repo = origin_repo(root) if args.push_url is None else remote_repo(args.push_url)
    path = terms_path()
    terms = load_terms(path, repo=repo)
    if not path and not os.environ.get(ENV_EXTRA_TERMS):
        print("note: no private term list (%s is not set and %s does not exist); public rules only"
              % (ENV_TERMS, DEFAULT_TERMS), file=sys.stderr)
    if args.text is not None:
        if args.text == "-":
            text = sys.stdin.read()
        else:
            with open(args.text, encoding="utf-8") as fh:
                text = fh.read()
        hits = scan_text(text, terms)
        report_text(hits, terms)
        return 1 if hits else 0
    if args.messages is not None:
        found = scan_messages(root, args.messages, terms)
    elif args.history is not None:
        found = scan_history(root, args.history, terms)
    elif args.authors is not None:
        found = scan_authors(root, args.authors, terms)
    else:
        found = scan_tree(root, terms)
    report(found, terms=terms)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
