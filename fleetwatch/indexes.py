"""Index layout, the calling session's own index, search configs generated from registry
entries, and the trust guard.

Layout: a session index has a config folder (`<config root>/<name>/`: tags.yaml,
probes.yaml, synonyms.yaml, the allowlist, search_overrides.yaml) and a data folder
(`<index root>/<name>/`: corpus/, index/, state/, scan-report.md). The two are one folder in
a one-root layout (settings.toml [paths] index_root alone), which is how a search.py-per-index
tree looks. A plain index (`kind: plain`) is always one folder, `<index root>/<name>/`: its
own scripts write the corpus beside themselves, so its scripts, search_config.yaml, probes and
data stay together (refresh.plain_dir).

The trust guard is a guard against mistakes, not a security boundary: the files are readable
by anyone who can read the disk.
"""
import copy
import os
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path

import yaml

from . import data, policy, presence, procbind, write_status
from .settings import is_protected, tilde  # noqa: F401  (re-exported: the index commands import it from here)

DATA_ITEMS = ("corpus", "index", "state", "scan-report.md", "logs")
OVERRIDES = "search_overrides.yaml"
OWNER_KINDS_FIXED = ("heartbeat", "subagent", "peer-session", "other")
# Codex sets these for sandboxed jobs and companion threads, including detached app-server jobs.
CODEX_ENV_MARKERS = ("CODEX_SANDBOX", "CODEX_THREAD_ID")
AGENT_EXECUTABLES = frozenset(("codex", "agy", "antigravity"))
NODE_AGENT_NAMES = frozenset(("codex", "agy", "codex-companion", "agy-companion"))
JS_HOSTS = frozenset(("node", "nodejs", "bun", "deno", "electron"))


def _hosted_claude(args):
    """Recognize a JS host only by the script it starts, not later arguments or plugin paths."""
    try:
        words = shlex.split(args)
    except ValueError:
        return False
    script = next((word for word in words[1:] if not word.startswith("-")), None)
    if script is None:
        return False
    path = Path(script)
    name = path.name.lower()
    return bool(re.match(r"^claude(?:$|[.-])", name)) or (
        name in ("cli.js", "cli.mjs", "cli.cjs") and
        path.parent.name.lower() in ("claude", "claude-code"))


class IndexesError(Exception):
    """A user-facing failure: the message says what to do."""


def refresh():
    """The refresh module, imported on first use; its settings are the indexer's."""
    from .memory import refresh as mod
    if mod.SETTINGS_ERROR is not None:
        raise IndexesError("settings: %s" % mod.SETTINGS_ERROR)
    return mod


def load_registry():
    r = refresh()
    reg = r.load_registry()
    reg.setdefault("groups", {})
    return reg


# ------------------------------------------------------------------ the calling session

def calling_session(paths=None, ppids=None, start_pid=None):
    """(name, sessionId) of the Claude session this process runs inside, or None otherwise.
    Found from process ancestry exactly as `write-status` finds it."""
    paths = paths or data.default_paths()
    ppids = ppids if ppids is not None else data.Ancestry(paths.get("ps"))
    try:
        return write_status.find_session(paths["sessions"], ppids,
                                         os.getpid() if start_pid is None else start_pid)
    except write_status.StatusError as e:
        if getattr(ppids, "unreadable", False):
            raise IndexesError(str(e))
        return None


@dataclass(frozen=True)
class Caller:
    kind: str
    session: tuple | None = None
    sign: str | None = None
    bound: bool = False
    binding_reason: str | None = None
    session_pid: int | None = None
    caller_pid: int | None = None


NEEDS_PRESENCE = "needs presence"


def identity_sessions_dir():
    """The account-home session records folder for enforced silent-owner checks."""
    return data.identity_sessions_dir()


def is_enforced(index_name, registry_group):
    """Whether the trusted policy enforces this index, by its group or by name."""
    return policy.is_enforced(index_name, registry_group)


def is_agent_caller(caller):
    """Whether ancestry or environment identifies an agent, including detached jobs."""
    if caller.kind == "delegated":
        return True
    return caller.kind == "untrusted" and any(
        word in (caller.sign or "").lower() for word in ("codex", "agy", "antigravity", "agent"))


def _usable_record(path):
    """True when a Claude session record names the session and carries its id."""
    try:
        record = data.load_json(path)
    except (OSError, ValueError):
        return False
    return (isinstance(record, dict) and isinstance(record.get("name"), str)
            and bool(record["name"].strip()) and isinstance(record.get("sessionId"), str)
            and bool(record["sessionId"]))


def classify_caller(paths=None, ppids=None, start_pid=None, environ=None, stdin=None):
    """Identify a Claude session, its delegated agent, an owner, or an untrusted caller."""
    paths = paths if paths is not None else data.default_paths()
    ppids = ppids if ppids is not None else data.Ancestry(paths.get("ps"))
    pid = os.getpid() if start_pid is None else start_pid
    environ = os.environ if environ is None else environ
    sign = next(("%s environment variable" % marker for marker in CODEX_ENV_MARKERS
                 if marker in environ), None)
    seen = set()
    first_pid = pid
    session = None
    session_pid = None
    binding = (False, None)
    agent_seen = False
    claude_without_record = False
    while isinstance(pid, int) and pid > 1 and pid not in seen and len(seen) < 512:
        seen.add(pid)
        process_name = getattr(ppids, "process_name", None)
        command = process_name(pid) if process_name is not None else None
        process_args = getattr(ppids, "process_args", None)
        args = process_args(pid) if process_args is not None else None
        executable = os.path.basename(command).lower() if command else ""
        path = os.path.join(paths["sessions"], "%d.json" % pid)
        hosted_agent = executable in JS_HOSTS and args and any(
            re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(agent), args, re.I)
            for agent in NODE_AGENT_NAMES)
        claude_process = bool(re.match(r"^claude(?:$|[- .])", executable))
        if executable in JS_HOSTS and args:
            claude_process = claude_process or _hosted_claude(args)
        if command and not claude_process:
            if executable in AGENT_EXECUTABLES:
                sign = "%s process in the ancestry" % executable
                agent_seen = True
            if hosted_agent:
                sign = sign or "JS agent process in the ancestry"
                agent_seen = True
        if session is None and os.path.isfile(path) and claude_process:
            try:
                record = data.load_json(path)
            except (OSError, ValueError):
                record = None
            if isinstance(record, dict) and isinstance(record.get("name"), str) and \
                    record["name"].strip() and isinstance(record.get("sessionId"), str) and \
                    record["sessionId"]:
                if record.get("pid") != pid:
                    return Caller("untrusted", sign="session record pid does not match its file")
                matched, why = procbind.bound(record, first_pid, ancestry=ppids, environ=environ)
                session = (record["name"], record["sessionId"])
                session_pid = pid
                binding = (matched, why)
        if session is None and claude_process and not _usable_record(path):
            claude_without_record = True
        pid = ppids.get(pid)
    if session is not None:
        if agent_seen or (session_pid != first_pid and sign):
            return Caller("delegated", session, sign, *binding, session_pid, first_pid)
        return Caller("session", session, None, *binding, session_pid, first_pid)
    if claude_without_record:
        # A Claude process whose session record cannot be read must never fall through to the
        # owner: an agent can obtain a tty and pass owner-only checks.
        return Caller("untrusted", sign="Claude process with no readable session record")
    if sign:
        return Caller("untrusted", sign=sign)
    if getattr(ppids, "process_unreadable", False) or getattr(ppids, "unreadable", False):
        return Caller("untrusted", sign="process table unavailable")
    stdin = sys.stdin if stdin is None else stdin
    if not stdin.isatty():
        return Caller("untrusted", sign="stdin has no controlling terminal")
    return Caller("owner")


def listed_session_ids(entry):
    """The session ids an entry names explicitly in `transcripts.sessions`. Ownership is never
    inferred from transcript files on disk: anyone who can write a file into a project folder
    could otherwise make themselves an owner."""
    sessions = (entry.get("transcripts") or {}).get("sessions")
    return {str(s) for s in sessions} if isinstance(sessions, list) else set()


def all_entries(reg):
    """Every registry entry by name, including those load_registry() will not act on
    (reg["invalid"]): ownership, the trust guard and duplicate checks see them all."""
    return {**(reg.get("invalid") or {}), **reg["indexes"]}


def names_clash(reg, name):
    """Registered names equal to `name` without regard to case (one folder on a
    case-insensitive file system)."""
    return sorted(n for n in all_entries(reg) if str(n).casefold() == str(name).casefold())


def owned_by(reg, name, sid):
    """Registry index names owned by a session, by the first rule that finds any:
    1. `owner_session_id` equals the session id (written by `index add`, and recorded for
       migrated indexes; stable across renames);
    2. the id is in the entry's explicit `transcripts.sessions` list;
    3. `owner_session` equals the session name, only for an entry that records neither an
       `owner_session_id` nor a `transcripts.sessions` list (session names are not unique,
       so ids an entry records are never overridden by a name; this rule breaks on a
       rename).
    Entries the registry will not act on are included (all_entries)."""
    ents = all_entries(reg)
    by_id = sorted(n for n, e in ents.items() if sid and e.get("owner_session_id") == sid)
    if by_id:
        return by_id
    listed = sorted(n for n, e in ents.items() if sid and sid in listed_session_ids(e))
    if listed:
        return listed
    return sorted(n for n, e in ents.items()
                  if name and not e.get("owner_session_id") and not listed_session_ids(e)
                  and e.get("owner_session") == name)


def own_index(reg, session):
    """The one index of the calling session. Raises IndexesError when there is none or several."""
    if session is None:
        raise IndexesError("not inside a Claude session, so there is no session index to "
                           "default to; name one with --index NAME (`fleetwatch index list`)")
    name, sid = session
    found = owned_by(reg, name, sid)
    bad = [n for n in found if n not in reg["indexes"]]
    found = [n for n in found if n in reg["indexes"]]
    if bad and not found:
        raise IndexesError(refresh().index_name_problem(bad[0]))
    if not found:
        raise IndexesError("no index is registered for the session %r; add one with "
                           "`fleetwatch index add --group G` or name one with --index NAME" % name)
    if len(found) > 1:
        # A session may also own plain document indexes; its default is its transcript index.
        sessions = [n for n in found if reg["indexes"][n].get("kind") != "plain"]
        if len(sessions) == 1:
            return sessions[0]
        raise IndexesError("session %r owns several indexes (%s); choose with --index NAME"
                           % (name, ", ".join(found)))
    return found[0]


# ------------------------------------------------------------------------ trust guard

def group_readers(reg, group):
    """The `readers` list of a registry group, or None when the group is not declared."""
    g = (reg.get("groups") or {}).get(group)
    if not isinstance(g, dict):
        return None
    return [str(x) for x in (g.get("readers") or [])]


def enforced_refusal(reg, caller, target, action="read", rules=None, prompt=False):
    """Return refusal, needs-presence, or None; prompt only at the action site."""
    entry = all_entries(reg).get(target) or {}
    group = entry.get("group")
    rules = rules if rules is not None else policy.load()
    if not is_enforced(target, group):
        return None
    if not isinstance(caller, Caller):
        caller = classify_caller() if caller is None else Caller("session", caller)
    if caller.kind in ("delegated", "untrusted"):
        return "refused: %s caller may not %s a boundary-enforced index" % (caller.kind, action)
    owner_id = entry.get("owner_session_id")
    is_owner_session = (action == "read" and caller.kind == "session" and caller.bound and
                        caller.session and owner_id and str(owner_id) == str(caller.session[1]) and
                        caller.session_pid is not None and caller.caller_pid is not None)
    if is_owner_session:
        path = os.path.join(identity_sessions_dir(), "%d.json" % caller.session_pid)
        try:
            record = data.load_json(path)
        except (OSError, ValueError):
            record = None
        # A same-user process can still edit the real record; this check only rejects redirected records.
        if (isinstance(record, dict) and record.get("pid") == caller.session_pid and
                record.get("sessionId") == caller.session[1] and
                record.get("sessionId") == owner_id and
                procbind.bound(record, caller.caller_pid)[0]):
            return None
    if not rules.trusted:
        return "refused: boundary presence unavailable: policy file is untrusted"
    available, reason = presence.available()
    if not available:
        return "refused: boundary presence unavailable: %s" % reason
    owner_identity = (caller.kind == "session" and caller.session and owner_id and
                      str(owner_id) == str(caller.session[1]))
    if action == "read" and caller.kind != "owner" and not owner_identity:
        grant = rules.grants.get(group, {})
        allowed = False
        if caller.kind == "session" and caller.session:
            name, sid = caller.session
            extra = grant.get("extra_readers", {}).get(target, [])
            mine = owned_by(reg, name, sid)
            caller_groups = {all_entries(reg)[n].get("group") for n in mine
                             if all_entries(reg)[n].get("kind") != "plain"}
            readers = grant.get("readers", [])
            allowed = name in extra or sid in extra or "*" in readers or bool(caller_groups & set(readers))
        if not allowed:
            return "refused: index %r is in boundary-enforced group %r; no trusted policy grant" % (target, group)
    if not prompt:
        return NEEDS_PRESENCE
    try:
        presence.require(action, target, caller)
    except presence.PresenceRefused as exc:
        return str(exc)
    return None


def read_refusal(reg, caller, target, protected=None, prompt=False):
    """Return refusal, needs-presence, or None for a read of `target`. An index in a
    protected group is readable only by its owner session and the sessions its entry names
    in extra_readers; the group's `readers` list never opens it. `protected` defaults to the
    indexer settings' protected groups."""
    if not isinstance(caller, Caller):
        caller = classify_caller() if caller is None else Caller("session", caller)
    group = (all_entries(reg).get(target) or {}).get("group")
    rules = policy.load()
    if is_enforced(target, group):
        return enforced_refusal(reg, caller, target, rules=rules, prompt=prompt)
    if caller.kind == "owner":
        return None
    entry = all_entries(reg).get(target) or {}
    group = entry.get("group")
    if caller.kind == "delegated":
        if protected is None:
            protected = refresh().SETTINGS.protected_groups
        if is_protected(group, protected):
            return ("refused: an agent started by session %s may not read index %r in the "
                    "protected group %r" % (caller.session[0], target, group))
        caller = Caller("session", caller.session)
    if caller.kind == "untrusted":
        if protected is None:
            protected = refresh().SETTINGS.protected_groups
        if not is_protected(group, protected) and "*" in (group_readers(reg, group) or []):
            return None
        return ("refused: index %r is in group %r; caller was not identified as a Claude "
                "session or the owner (%s). Only an unprotected group with '*' in its "
                "readers list permits this read." % (target, group, caller.sign))
    session = caller.session
    name, sid = session
    mine = owned_by(reg, name, sid)
    if target in mine:
        return None
    ents = all_entries(reg)
    entry = ents.get(target) or {}
    group = entry.get("group")
    readers = group_readers(reg, group)
    extra = [str(x) for x in (entry.get("extra_readers") or [])]
    if name in extra or (sid and sid in extra):
        return None
    if protected is None:
        protected = refresh().SETTINGS.protected_groups
    if is_protected(group, protected):
        return ("refused: index %r is in the protected group %r, which only its owner session "
                "and the sessions in its extra_readers may read; group readers never apply. To "
                "allow it, the owner adds your session to extra_readers in that index's registry "
                "entry." % (target, group))
    # A session's group comes from its transcript index only. Owning a plain document index
    # grants that index alone; counting its group would open every index in that group.
    caller_groups = {ents[n].get("group") for n in mine if ents[n].get("kind") != "plain"}
    if readers is not None and ("*" in readers or caller_groups & set(readers)):
        return None
    if readers is None:
        rule = "group %r is not declared under groups: in the registry, so it has no readers" % group
    else:
        rule = "group %r allows readers %s" % (group, ", ".join(readers) or "(none)")
    mine_txt = ("your own index is in group %s" % ", ".join(sorted(str(g) for g in caller_groups))
                if caller_groups else "your session has no index of its own")
    return ("refused: index %r is in group %r and %s; %s. To allow it, add your group to "
            "groups.%s.readers, or your session to extra_readers in that index's registry entry."
            % (target, group, rule, mine_txt, group))


# --------------------------------------------------------------- locating an index

@dataclass
class Located:
    name: str
    entry: dict
    cfg_dir: Path
    data_dir: Path

    @property
    def is_session(self):
        if self.is_plain:
            return False
        if self.entry.get("transcripts"):
            return True
        return self.name == getattr(refresh().SETTINGS, "catch_all_index", None)

    @property
    def is_plain(self):
        return self.entry.get("kind") == "plain"


def locate(reg, name):
    r = refresh()
    if name not in reg["indexes"]:
        raise IndexesError("no index %r in the registry (have: %s)"
                           % (name, ", ".join(sorted(reg["indexes"])) or "none"))
    entry = reg["indexes"][name]
    if entry.get("kind") == "plain":
        return Located(name, entry, r.plain_dir(name), r.ROOT / name)
    return Located(name, entry, r.CONFIG_ROOT / name, r.ROOT / name)


def session_config(name, entry, settings):
    """The engine config of a session index, generated from its registry entry: sender kinds
    from the entry's `kinds` map and the owner kind, one folder kind per docs label."""
    from .memory import doc_corpus
    t = entry.get("transcripts") or {}
    kinds = dict(t.get("kinds") or {})
    owner = kinds.get("owner") or kinds.get(settings.owner_kind) or settings.owner_kind
    names = [owner] + [kinds.get(k, k) for k in OWNER_KINDS_FIXED]
    labels = [str(doc_corpus.migrate_label(d["label"])) for d in entry.get("docs") or [] if d.get("label")]
    rules = [{"field": "filename", "pattern": "\\.%s\\.md$" % k, "kind": k} for k in names]
    rules += [{"field": "folder", "pattern": "^%s$" % re.escape(lb), "kind": lb} for lb in labels]
    owner_session = entry.get("owner_session")
    provider = {"codex": "Codex", "antigravity": "Antigravity"}.get(t.get("source"))
    if not owner_session and provider:
        description = "Search transcript exchanges and reference documents across %s sessions." % provider
    else:
        description = "Search the %s session: transcript exchanges and reference documents." % (
            owner_session or name)
    return {
        "corpus_root": "",
        "index_path": "index/%s.sqlite" % name,
        "chunking": {"max_chars": 1500, "min_chars": 25},
        "similarity": {
            "model": "sentence-transformers/all-MiniLM-L6-v2",
            "embedding_pythons": [settings.build_python],
            "window_chars": 1200, "window_overlap": 300, "max_features": 20000, "rrf_k": 60,
            "query_prefix": "", "reranker": "BAAI/bge-reranker-base", "rerank_pool": 50,
            "expansion_weight": 0.4, "expand_by_default": False},
        "roots": [
            {"name": "session", "path": "corpus/session", "extensions": [".md"],
             "default_kind": owner},
            {"name": "docs", "path": "corpus/docs", "extensions": [".md"], "default_kind": "doc"}],
        "dedupe": {"enabled": False},
        "tag_line_prefix": "Tags:",
        "kind_rules": rules,
        "level_folder_pattern": "^(\\d{8})()$",
        "exact_heading_pattern": "\\bS[0-9a-f]{6,12}-(?:EX|AQ)-\\d{4,}\\b",
        "labels": {
            "description": description,
            "level": "day",
            "level_help": "local day as YYYYMMDD, for example 20261008 (transcript entries)",
            "kinds": "%s (who sent the incoming message)%s"
                     % (", ".join(names), "; %s (documents)" % ", ".join(labels) if labels else "")},
        "generic_folders": ["corpus", "session", "docs"],
    }


def load_overrides(cfg_dir):
    p = Path(cfg_dir) / OVERRIDES
    if not p.exists():
        return {}
    raw = yaml.safe_load(p.read_text()) or {}
    if not isinstance(raw, dict):
        raise IndexesError("%s must be a mapping of search_config keys" % p)
    return raw


def search_config(loc, settings=None):
    """The raw engine config for an index: its own search_config.yaml when the config folder
    has one (a plain index, or an old layout), else generated from the registry entry plus
    the folder's search_overrides.yaml (a top-level key there replaces the generated key)."""
    own = loc.cfg_dir / "search_config.yaml"
    if own.exists():
        cfg = yaml.safe_load(own.read_text())
        if not isinstance(cfg, dict):
            raise IndexesError("search_config.yaml must be a mapping")
        return cfg
    if not loc.is_session:
        raise IndexesError("index %r has no search_config.yaml and is not a session index, so "
                           "no search config can be generated for it" % loc.name)
    settings = settings or refresh().SETTINGS
    gen = session_config(loc.name, loc.entry, settings)
    cfg = dict(gen)
    cfg.update(copy.deepcopy(load_overrides(loc.cfg_dir)))
    # An overridden `roots` list (the folder migration writes one from an old config that had
    # no documents) must still reach the docs corpus once the entry has docs entries, or every
    # document is converted and none is searchable.
    if loc.entry.get("docs") and not any(docs_root(r) for r in cfg.get("roots") or []):
        cfg["roots"] = list(cfg.get("roots") or []) + [r for r in gen["roots"] if docs_root(r)]
    cfg["corpus_root"] = str(loc.data_dir)
    return cfg


DOCS_CORPUS = "corpus/docs"


def docs_root(root):
    """Whether a search_config root reads the docs corpus (corpus/docs)."""
    path = str((root or {}).get("path") or "") if isinstance(root, dict) else ""
    return os.path.normpath(path) == DOCS_CORPUS


# ------------------------------------------------------------- transcript folders

def session_folders(projects_dir, sid):
    """Every project folder under `projects_dir` holding a transcript of session `sid`
    (a session whose working directory moved has one per directory)."""
    from . import resume
    return sorted({os.path.dirname(p) for p, s, _sz, _mt in resume._transcripts(str(projects_dir))
                   if s == sid})


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-") or "session"


# ------------------------------------------------------------------ docs entries

# A docs entry never points at identity, roster, grade, instructor-only, attendance or sign-in
# folders, except a folder name the entry's owner approved in `allow_names`. The word
# list and the match live in doc_corpus (NEVER_INDEX_WORDS, never_index_hit), which also
# applies them to the docs folder and every file below it on each refresh; the scanner's
# `private_paths` (rule packs) are applied as well. Both `index add --docs` and `index docs add`
# call docs_path_problem.

NEVER_INDEX_TEXT = "identity, roster, grade, instructor-only, attendance and sign-in folders"

CLASS_RE = re.compile(r"\[(!?)(\]?[^\]]*)\]")
CLASS_EXPANSION_CAP = 256


def expand_classes(glob):
    """Every literal a glob's character classes can spell, or None if expansion is refused."""
    spellings, _ = _expand_classes(glob)
    return spellings


def _expand_classes(glob):
    """Expand literals for the never-index check, or give its reason for refusing."""
    out = [""]
    pos = 0
    for m in CLASS_RE.finditer(glob):
        if m.group(1):
            return None, "a negated character class"
        chars, body, i = [], m.group(2), 0
        while i < len(body):
            if i + 2 < len(body) and body[i + 1] == "-":
                lo, hi = ord(body[i]), ord(body[i + 2])
                if lo > hi:
                    return None, "a reversed range in a character class"
                chars += [chr(c) for c in range(lo, hi + 1)]
                i += 3
            else:
                chars.append(body[i])
                i += 1
        if not chars:
            return None, "an empty character class"
        out = [o + glob[pos:m.start()] + c for o in out for c in dict.fromkeys(chars)]
        pos = m.end()
        if len(out) > CLASS_EXPANSION_CAP:
            return None, "too many character class spellings"
    return [o + glob[pos:] for o in out], None


def docs_path_problem(path, include=(), allow=()):
    """Why a docs entry may not select `path` (a folder) with these include globs, or None.
    The folder is checked as given and as it resolves, and each glob joined to it; folder names
    in `allow` (an entry's approved allow_names) skip the word test, never a rule pack's
    private_paths. Refuses when it cannot decide: a rule pack that fails to load is a refusal."""
    from .memory import doc_corpus
    given = os.path.abspath(os.path.expanduser(str(path)))
    checks = [(given, Path(given).parts, False),
              (os.path.realpath(given), Path(os.path.realpath(given)).parts, False)]
    for g in include:
        spellings, problem = _expand_classes(str(g))
        if problem:
            return ("refused: --include glob %r has %s. Write the folder and file names out."
                    % (g, problem))
        checks += [(t, Path(given).parts + Path(t).parts, True) for t in spellings]
    try:
        from .memory.privacy_scan import RuleSet
        rx = RuleSet(refresh().SETTINGS.rule_packs).private_path_re
    except Exception as e:
        return "refused: the privacy rules could not be loaded to check %s (%s)" % (tilde(given), e)
    for text, parts, is_file in checks:
        hit = doc_corpus.never_index_hit(parts, rx, is_file=is_file, allow=allow)
        if hit:
            return ("refused: %r names %r; %s are never indexed" % (text, hit, NEVER_INDEX_TEXT))
    return None


def match_counts(spec):
    """(documents the docs entry selects, supported files in its folder, files its exclude
    globs leave out, doc_corpus.uncovered() counts) for one docs spec."""
    from .memory import doc_corpus
    base = Path(os.path.expanduser(spec["path"]))
    exts = doc_corpus.supported_exts(doc_corpus.DEFAULT_OPTS)
    total = 0
    if base.is_dir():
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in doc_corpus.SKIP_DIRS and not d.startswith(".")]
            total += sum(1 for f in files if not f.startswith(".") and Path(f).suffix.lower() in exts)
    try:
        from .memory.privacy_scan import RuleSet
        rx = RuleSet(refresh().SETTINGS.rule_packs).private_path_re
    except Exception:
        rx = None
    _got, st = doc_corpus.discover_entry(spec, private_path_re=rx)
    return st["matched"], total, st["excluded"], st["uncovered"]
