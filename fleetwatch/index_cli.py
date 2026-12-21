"""`fleetwatch index ...`: manage the session and document indexes.

    list | status [NAME]
    refresh [NAME | --all] [--full] [--no-tag] [--tag-budget N] [--build]
    file PATH [--index NAME]          index a just-filed document now
    build NAME                        rebuild the search engine's index only
    retag NAME [--all] | discover | triage NAME
    forget NAME SESSION_ID [--force]  remove one session from an index (records, tags, corpus)
    transfer NAME --to-session SESSION_ID [--add-transcripts ID ...] [--remove-transcripts ID ...]
    add [--session NAME] --group G [--docs PATH ... --include GLOB ... --exclude GLOB ...]
    docs add NAME --docs PATH [--include GLOB ...] [--exclude GLOB ...] [--label L]
             [--allow-name FOLDER ...] [--deep-ok]
                                      add a docs folder to your index, or widen one it lists
    docs list [NAME] [--json]          each docs entry's folder, globs and last counts
    docs remove NAME (--label L | --path DIR)   remove a docs entry from your index
    add --source codex|antigravity --group G [--path DIR] [--name INDEX]
    migrate NAME --from OLD_ROOT [--force]
    verify NAME [--baseline FILE] [--compare-old OLD_ROOT]
    schedule install | remove | status

The refresh, file, retag, discover, triage, forget and status commands are thin wrappers over
fleetwatch.memory.refresh. With no NAME, refresh and file act on the calling session's own
index (found from process ancestry, as `write-status` finds the session). Commands that read a
named index run the same trust guard as `search` first and exit 3 when it refuses.
"""
import argparse
import contextlib
import copy
from datetime import date
import json
import os
import re
import shlex
import sys
import time
from pathlib import Path

import yaml

from . import data, indexes, policy, presence, prune
from .indexes import IndexesError, tilde

USAGE = __doc__

LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ ()-]*")
LABEL_BAD_RE = re.compile(r"[^A-Za-z0-9._ ()-]+")


def clean_label(text):
    """A label LABEL_RE accepts, made from `text` (a folder name or a refused label)."""
    return re.sub(r"\.{2,}", ".", LABEL_BAD_RE.sub("-", str(text))).lstrip("._ ()-").rstrip() or "docs"

TAGS_TEMPLATE = """\
# Taxonomy for the tagger: what a session is about, and which areas and kinds an exchange has.
description: "a Claude Code working session"
areas:
  build: writing or changing code
  design: planning, architecture and decisions
  review: reviewing, testing and verifying
  ops: running, deploying and maintaining
  other: anything else
kinds:
  decision: a choice was made, with its reason
  instruction: the owner told the session what to do
  question: a question was asked or left open
  status: progress or a result was reported
  finding: something was discovered or diagnosed
"""

CODEX_TAGS_TEMPLATE = TAGS_TEMPLATE.replace(
    'description: "a Claude Code working session"',
    'description: "a Codex CLI working session (the transcripts are Codex rollouts, not '
    'Claude Code)"')
ANTIGRAVITY_TAGS_TEMPLATE = TAGS_TEMPLATE.replace(
    'description: "a Claude Code working session"',
    'description: "an Antigravity CLI working session (the transcripts are Antigravity '
    'conversations, not Claude Code)"')

# The sources one index covers whole: the tool keeps every session in one folder, so the
# index has no owner session. source -> (label, default folder, default index name, tags).
FOLDER_SOURCES = {
    "codex": ("Codex", "~/.codex/sessions", "codex-sessions", CODEX_TAGS_TEMPLATE),
    "antigravity": ("Antigravity", "~/.gemini/antigravity-cli/conversations",
                    "antigravity-sessions", ANTIGRAVITY_TAGS_TEMPLATE),
}

PROBES_TEMPLATE = """\
# Fixed questions with the document or exchange that should answer each, for `fleetwatch
# search eval`. Add a probe whenever a real question returns the wrong thing. expect takes
# path_contains, heading_contains, level and area; a result matches when all the given ones do.
#
# probes:
#   - query: "what did we decide about the retry policy"
#     expect: {path_contains: "S1a2b3c-EX-0042"}
probes: []
"""

ALLOWLIST_TEMPLATE = """\
# Scrub allowlist: tokens the privacy scan must leave alone. Values are lowercase.
version: 1
emails: []        # addresses, "*suffix" or "prefix*" that may stay
staff: []         # name tokens of people who are not private individuals
names: []         # tokens that look like names but are not people
"""


def _fail(msg, code=2):
    print("fleetwatch index: %s" % msg, file=sys.stderr)
    return code


class Refused(IndexesError):
    """The trust guard refused the calling session this index (exit 3, as `search` does)."""


def _require_direct_caller(verb):
    caller = indexes.classify_caller()
    if caller.kind in ("untrusted", "delegated"):
        raise Refused("refused: index %s requires a Claude session or the owner at a terminal (%s)"
                      % (verb, caller.sign))


def _guard(reg, name, caller=None, prompt=True):
    """Raise Refused unless the caller may read index `name`. Triage prints raw names."""
    why = indexes.refresh().index_name_problem(name)
    if why:
        raise IndexesError(why)
    if name in reg.get("indexes", {}):
        why = indexes.read_refusal(reg, caller if caller is not None else indexes.classify_caller(),
                                   name, prompt=prompt)
        if why and (prompt or why != indexes.NEEDS_PRESENCE):
            raise Refused(why)
    return name


def _own_or(name, reg):
    if name:
        return _guard(reg, name)
    caller = indexes.classify_caller()
    return _guard(reg, indexes.own_index(reg, caller.session), caller)


def cmd_list(reg, args):
    r = indexes.refresh()
    print("%-28s %-20s %-8s %s" % ("INDEX", "GROUP", "KIND", "LAST RUN"))
    for name, e in sorted(reg["indexes"].items()):
        try:
            info = json.loads((r.ROOT / name / "state" / "last_run.json").read_text())
            last = ("ok " if info.get("ok") else "FAILED ") + str(info.get("finished", "?"))
        except (OSError, ValueError):
            last = "never"
        print("%-28s %-20s %-8s %s" % (name, e.get("group", "?"), e.get("kind", "session"), last))
    return 0


def cmd_status(reg, args):
    r = indexes.refresh()
    from . import index_orphans
    full_reg = reg
    caller = indexes.classify_caller()
    name = args[0] if args else None
    if name:
        _guard(reg, name, caller)
        if name not in reg["indexes"]:
            raise IndexesError("no index %r in the registry (see `fleetwatch index list`)" % name)
        reg = dict(reg, indexes={name: reg["indexes"][name]})
    else:
        # Show only indexes the caller may read.
        verdicts = {n: indexes.read_refusal(reg, caller, n) for n in reg["indexes"]}
        shown = {n: e for n, e in reg["indexes"].items()
                 if verdicts[n] in (None, indexes.NEEDS_PRESENCE)}
        needs = [n for n in shown if verdicts[n] == indexes.NEEDS_PRESENCE]
        hidden = len(reg["indexes"]) - len(shown)
        reg = dict(reg, indexes=shown)
        if hidden:
            print("(%d index%s this session may not read not shown)" % (hidden, "" if hidden == 1 else "es"))
        if needs:
            print("needs presence: %s" % ", ".join(sorted(needs)))
    r.cmd_status(reg, full_reg=full_reg)
    for line in index_orphans.advisories(full_reg, caller, name):
        print(line)
    return 0


def cmd_refresh(reg, args):
    ap = argparse.ArgumentParser(prog="fleetwatch index refresh")
    ap.add_argument("name", nargs="?")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--full", action="store_true")
    ap.add_argument("--no-tag", action="store_true")
    ap.add_argument("--tag-budget", type=int)
    ap.add_argument("--build", action="store_true")
    a = ap.parse_args(args)
    if a.all and a.name:
        return _fail("give an index name or --all, not both")
    argv = []
    if not a.all:
        argv += ["--index", _own_or(a.name, reg)]
    for flag, on in (("--full", a.full), ("--no-tag", a.no_tag), ("--build", a.build)):
        if on:
            argv.append(flag)
    if a.tag_budget is not None:
        argv += ["--tag-budget", str(a.tag_budget)]
    indexes.refresh().main(argv)


def cmd_file(reg, args):
    ap = argparse.ArgumentParser(prog="fleetwatch index file")
    ap.add_argument("path")
    ap.add_argument("--index")
    a = ap.parse_args(args)
    indexes.refresh().main(["index-now", _own_or(a.index, reg), os.path.abspath(a.path)])


def cmd_build(reg, args):
    if len(args) != 1:
        return _fail("usage: fleetwatch index build NAME")
    from .search import cli, engine
    os.umask(indexes.refresh().PRIVATE_UMASK)
    # A refresh launches this writer without a terminal. It emits build counts, not index
    # content. Recognized Claude sessions still use their existing named-index guard.
    caller = indexes.classify_caller()
    name = args[0]
    protected = indexes.refresh().SETTINGS.protected_groups
    target_group = (reg.get("indexes", {}).get(name) or {}).get("group")
    if caller.kind != "untrusted" or (indexes.is_agent_caller(caller) and
                                      indexes.is_protected(target_group, protected)):
        name = _guard(reg, name, caller)
    else:
        why = indexes.refresh().index_name_problem(name)
        if why:
            raise IndexesError(why)
    loc = indexes.locate(reg, name)
    ix = engine.Index(loc.cfg_dir, indexes.search_config(loc))
    cli.set_env_defaults()
    cli.cmd_build(ix, None)
    return 0


def cmd_add(reg, args):
    _require_direct_caller("add")
    ap = argparse.ArgumentParser(prog="fleetwatch index add")
    ap.add_argument("--session", help="session name (default: the calling session)")
    ap.add_argument("--session-id", help="session id when --session names none that is running")
    ap.add_argument("--name", help="index name (default: <session>-session, codex-sessions or "
                                   "antigravity-sessions)")
    ap.add_argument("--group", required=True)
    ap.add_argument("--source", choices=("claude",) + tuple(FOLDER_SOURCES), default="claude",
                    help="codex or antigravity: index that CLI's sessions folder; the index has "
                         "no owner session and one index covers every project, so choose its "
                         "group for the most private project in it")
    ap.add_argument("--path", help="the sessions folder of --source codex (default "
                                   "~/.codex/sessions) or antigravity (default "
                                   "~/.gemini/antigravity-cli/conversations)")
    ap.add_argument("--docs", action="append",
                    help="a folder of reference documents to index (repeatable: one docs entry each)")
    ap.add_argument("--include", action="append",
                    help="glob under every --docs folder (repeatable; default **/*.md)")
    ap.add_argument("--exclude", action="append",
                    help="glob of files or folders under every --docs folder to leave out, "
                         "applied after --include (repeatable)")
    ap.add_argument("--label", action="append",
                    help="label of a --docs folder (default docs for one folder, else the folder's "
                         "name); give one per --docs, in order")
    a = ap.parse_args(args)
    for flag, value in (("--session", a.session), ("--session-id", a.session_id)):
        if value == "":
            return _fail("%s must not be empty" % flag)
    r = indexes.refresh()
    paths = data.default_paths()
    whole = FOLDER_SOURCES.get(a.source)
    if a.path and not whole:
        return _fail("--path names a sessions folder; use it with --source codex or antigravity")
    if whole:
        label, default_path, default_name, tags_template = whole
        if a.session or a.session_id:
            return _fail("--session and --session-id name a Claude session; a %s index has "
                         "no owner session (drop them with --source %s)" % (label, a.source))
        sname = sid = None
        folder = Path(os.path.abspath(os.path.expanduser(a.path or default_path)))
        if not folder.is_dir():
            return _fail("the %s sessions folder %s does not exist" % (label, tilde(folder)))
        name = a.name or default_name
    else:
        if a.session_id:
            sname, sid = a.session or a.session_id, a.session_id
        elif a.session:
            sname, sid = a.session, _session_id_by_name(paths, a.session)
        else:
            found = indexes.calling_session(paths)
            if found is None:
                return _fail("not inside a Claude session; pass --session NAME")
            sname, sid = found
        folders = indexes.session_folders(r.PROJECTS, sid)
        if not folders:
            return _fail("no transcript of session %s under %s" % (sid, r.PROJECTS))
        name = a.name or indexes.slug(sname) + "-session"
    if r.index_name_problem(name):
        return _fail(r.index_name_problem(name))
    owned = [] if whole else indexes.owned_by(reg, sname, sid)
    # Names compare without case: on a case-insensitive file system two names that differ
    # only in case share one config folder, one data folder and one registry.d file.
    rdir = Path(r.REGISTRY_DIR)
    files = {f.name[:-len(".yaml")].casefold() for f in rdir.glob("*.yaml")} if rdir.is_dir() else set()
    if indexes.names_clash(reg, name) or name.casefold() in files:
        return _fail("index %r already exists; nothing was changed" % name)
    if owned:
        return _fail("session %r already owns %s; nothing was changed" % (sname, ", ".join(owned)))
    groups = reg.get("groups") or {}
    if groups and a.group not in groups:
        return _fail("group %r is not declared in the registry (have: %s)"
                     % (a.group, ", ".join(sorted(groups))))
    docs = _docs_entries(a.docs or [], a.include, a.label, exclude=a.exclude)
    if whole:
        entry = {"group": a.group,
                 "transcripts": {"source": a.source, "path": tilde(folder)}}
    else:
        entry = {"group": a.group, "owner_session": sname, "owner_session_id": sid,
                 "transcripts": {"project_dir": [tilde(f) for f in folders], "sessions": [sid],
                                 "exclude_automated": True}}
    if docs:
        entry["docs"] = docs
    entry["privacy"] = {"allowlist": "%s/scan_allowlist.yaml" % name}
    entry["tags"] = "%s/tags.yaml" % name
    cfg = Path(r.CONFIG_ROOT) / name
    cfg.mkdir(parents=True, exist_ok=True)
    allow = cfg / "scan_allowlist.yaml"
    allow.write_text(ALLOWLIST_TEMPLATE)
    from .memory.privacy_scan import RuleSet, Scanner
    problems = r.protection_problems(a.group, Scanner(allow, None, RuleSet(r.SETTINGS.rule_packs)))
    if problems:
        allow.unlink()
        cfg.rmdir()
        return _fail("a %s index cannot start from the template: %s" % (a.group, "; ".join(problems)))
    (cfg / "tags.yaml").write_text(tags_template if whole else TAGS_TEMPLATE)
    (cfg / "probes.yaml").write_text(PROBES_TEMPLATE)
    if not r.REGISTRY.exists():
        # A protected group starts with no readers: the guard ignores readers for it, and a
        # list naming the group would read as if every index in it could read the others.
        readers = [] if indexes.is_protected(a.group, r.SETTINGS.protected_groups) else [a.group]
        r.REGISTRY.parent.mkdir(parents=True, exist_ok=True)
        r.REGISTRY.write_text(yaml.safe_dump({"defaults": dict(r.BUILTIN_DEFAULTS),
                                              "groups": {a.group: {"readers": readers}}},
                                             sort_keys=False))
    entry_file = Path(r.REGISTRY_DIR) / (name + ".yaml")
    entry_file.parent.mkdir(parents=True, exist_ok=True)
    with open(entry_file, "x") as fh:
        fh.write("# Registry entry for the %s.\n"
                 % ("%s sessions index" % label if whole else "session %s" % sname))
        fh.write(yaml.safe_dump({"indexes": {name: entry}}, sort_keys=False))
    if whole:
        print("added index %s (group %s) over the %s sessions in %s"
              % (name, a.group, label, tilde(folder)))
    else:
        print("added index %s (group %s) for session %s" % (name, a.group, sname))
        print("transcript folders: %d" % len(folders))
    print("registry entry: %s" % tilde(entry_file))
    print("config folder: %s (tags.yaml, probes.yaml, scan_allowlist.yaml are templates to edit)"
          % tilde(cfg))
    _print_docs_report(docs)
    print("next: fleetwatch index refresh %s" % name)
    if policy.unpinned_group_index(name, a.group):
        print("fleetwatch index: warning: " + policy.unpinned_group_warning(name, a.group),
              file=sys.stderr)
    return 0


def _check_globs(flag, globs):
    """Refuse an empty, absolute or malformed glob given to `flag` (--include or --exclude)."""
    from .memory import doc_corpus
    for g in globs:
        if not g or os.path.isabs(os.path.expanduser(g)) or not doc_corpus.normalize_glob(g):
            raise IndexesError("%s glob %r is not allowed: a glob is relative to its --docs "
                               "folder and not empty" % (flag, g))
        # Python 3.13 and later accept "**x" and read it as "*", where 3.11 and 3.12 raise,
        # so a "**" that is not a whole path part is refused here on every version.
        if any("**" in part and part != "**" for part in g.split("/")):
            raise IndexesError("%s glob %r is not valid ('**' must be a whole path part, as in "
                               "'**/*.md')" % (flag, g))


def _allow_items(names, approved_by):
    """The `allow_names` items for --allow-name values, each recording who approved it. A name is
    one folder name that holds a never-index word; anything else would waive nothing."""
    from .memory import doc_corpus
    out = []
    for n in names or []:
        if not n or "/" in n or "\\" in n or n in (".", ".."):
            raise IndexesError("--allow-name %r is not one folder name" % n)
        if not doc_corpus.folder_word(n):
            raise IndexesError("--allow-name %r holds no never-index word, so there is nothing to "
                               "allow; nothing was changed" % n)
        out.append({"name": n, "approved_by": approved_by,
                    "approved": time.strftime("%Y-%m-%d")})
    return out


def _docs_entries(paths, include, labels, single_label="docs", exclude=None, allow=None,
                  deep_ok=False):
    """The registry `docs:` entries for `--docs` folders, each refused by docs_path_problem
    before anything is written. One folder is labeled `docs` unless told otherwise; several are
    labeled by folder name (`single_label=None` labels one by folder name too), and every label
    and folder must be distinct. `exclude` globs and `allow` (allow_names items) go on every
    entry, and `deep_ok` sets `deep_ok: true` on each."""
    from .memory import doc_corpus
    include = list(include or ["**/*.md"])
    exclude = list(exclude or [])
    allow = list(allow or [])
    labels = list(labels or [])
    _check_globs("--include", include)
    _check_globs("--exclude", exclude)
    # `./drafts` is saved as `drafts`: a `.` part would match no path the folder lists.
    include = [doc_corpus.normalize_glob(g) for g in include]
    exclude = [doc_corpus.normalize_glob(g) for g in exclude]
    if labels and len(labels) != len(paths):
        raise IndexesError("give one --label per --docs folder, or none (got %d labels for %d folders)"
                           % (len(labels), len(paths)))
    out = []
    for i, raw in enumerate(paths):
        folder = os.path.abspath(os.path.expanduser(raw))
        for g in include:
            try:
                next(iter(Path(folder).glob(g)), None)
            except (ValueError, NotImplementedError) as e:
                raise IndexesError("--include glob %r is not valid (%s)" % (g, e))
        why = indexes.docs_path_problem(folder, include, frozenset(a["name"] for a in allow))
        if why:
            raise Refused(why)
        given = bool(labels)
        if labels:
            label = labels[i]
        elif single_label and len(paths) == 1:
            label = single_label
        else:
            label = clean_label(Path(folder).name)
        if not LABEL_RE.fullmatch(label) or ".." in label:
            why = ("docs label %r is not allowed: a label becomes a folder name in the corpus, so "
                   "use letters, digits, '.', '_', '-', parentheses and spaces, starting with a "
                   "letter or digit, with no '..' or separator; %stry --label %s"
                   % (label, "" if given else "the folder's name gave this one, so ",
                      shlex.quote(clean_label(label))))
            # Output filtered for the "N of M files match" line must still show the refusal.
            print("docs %s: nothing was changed: %s" % (label, why))
            raise IndexesError(why)
        d = {"label": label, "path": tilde(folder), "include": list(include)}
        if exclude:
            d["exclude"] = list(exclude)
        if allow:
            d["allow_names"] = [dict(a) for a in allow]
        if deep_ok:
            d["deep_ok"] = True
        out.append(d)
    seen_paths = [os.path.realpath(os.path.expanduser(d["path"])) for d in out]
    # Labels are compared without case: each is a corpus folder, one folder on macOS.
    if len(set(seen_paths)) != len(seen_paths) or len({d["label"].casefold() for d in out}) != len(out):
        raise IndexesError("every --docs folder needs its own path and its own --label")
    return out


def _docs_label(d):
    """Effective label of a docs entry: its `label` field when set, else its folder's name."""
    return str(d.get("label") or Path(os.path.expanduser(str(d.get("path")))).name)


def _docs_report_lines(entries):
    """The match count line for each docs entry, and a warning when files in its subfolders
    match an include glob's file part but no include glob reaches them."""
    from .memory import doc_corpus
    lines = []
    for d in entries:
        matched, total, excluded, uncovered = indexes.match_counts(d)
        text = doc_corpus.uncovered_text(uncovered, deep_ok=d.get("deep_ok") is True)
        if text:
            lines.append("warning: docs %s: %s" % (_docs_label(d), text))
        lines.append("docs %s: %d of %d files match%s" % (_docs_label(d), matched, total,
                                                          " (%d excluded)" % excluded if excluded else ""))
    return lines


def _print_docs_report(entries):
    """After a docs entry is written: the glob warning, and how many documents it selects."""
    for line in _docs_report_lines(entries):
        print(line)


def _entry_file(name):
    """The one registry.d file that defines index `name`. Refuses an entry that lives in
    registry.yaml or in two files, since there is then no single file this session owns."""
    rdir = Path(indexes.refresh().REGISTRY_DIR)
    hits = []
    for f in sorted(rdir.glob("*.yaml")) if rdir.is_dir() else []:
        try:
            part = yaml.safe_load(f.read_text()) or {}
        except (OSError, yaml.YAMLError):
            continue
        if name in (part.get("indexes") or {}):
            hits.append(f)
    if len(hits) != 1:
        raise IndexesError("the registry entry for %s is not in exactly one registry.d file, so "
                           "nothing was changed; edit its docs list by hand" % name)
    return hits[0]


def _lone_entry(text, name, fname):
    """The parsed registry.d file when it defines index `name` and nothing else, with no YAML
    anchors or aliases; refuses otherwise. A docs change then cannot reach another index's
    entry, through a shared mapping or a second key."""
    try:
        part = yaml.safe_load(text) or {}
        tokens = list(yaml.scan(text))
    except yaml.YAMLError as e:
        raise IndexesError("%s does not parse (%s); nothing was changed" % (fname, e))
    if any(isinstance(t, (yaml.AnchorToken, yaml.AliasToken)) for t in tokens):
        raise IndexesError("%s uses YAML anchors or aliases, so nothing was changed; edit its "
                           "docs list by hand" % fname)
    ents = part.get("indexes") if isinstance(part, dict) else None
    if not isinstance(ents, dict) or list(part) != ["indexes"] or list(ents) != [name]:
        raise IndexesError("%s holds more than the entry for %s, so nothing was changed; edit its "
                           "docs list by hand" % (fname, name))
    if not isinstance(ents[name], dict):
        raise IndexesError("index %s is no longer in %s; nothing was changed" % (name, fname))
    return part


def _transfer_entry(text, name, fname):
    """Validate a registry file whose named entry can be replaced without changing its peers."""
    try:
        part = yaml.safe_load(text) or {}
        tokens = list(yaml.scan(text))
        root = yaml.compose(text)
    except yaml.YAMLError as e:
        raise IndexesError("%s does not parse (%s); nothing was changed" % (fname, e)) from e
    if any(isinstance(t, (yaml.AnchorToken, yaml.AliasToken)) for t in tokens):
        raise IndexesError("%s uses YAML anchors or aliases, so nothing was changed" % fname)
    ents = part.get("indexes") if isinstance(part, dict) else None
    if (not isinstance(ents, dict) or name not in ents or not isinstance(ents[name], dict)
            or not isinstance(root, yaml.MappingNode)):
        raise IndexesError("index %s is not a mapping in %s; nothing was changed" % (name, fname))
    nodes = [v for k, v in root.value if k.value == "indexes"]
    if len(nodes) != 1 or not isinstance(nodes[0], yaml.MappingNode) or nodes[0].flow_style:
        raise IndexesError("%s has an unsupported indexes layout; nothing was changed" % fname)
    matches = [(k, v) for k, v in nodes[0].value if k.value == name]
    if len(matches) != 1 or not isinstance(matches[0][1], yaml.MappingNode) or matches[0][1].flow_style:
        raise IndexesError("%s has an unsupported entry for %s; nothing was changed" % (fname, name))
    return part, matches[0]


def _transfer_text(text, name, fname, changed):
    """Replace only the named entry's lines, preserving every other entry's bytes."""
    part, (key, entry) = _transfer_entry(text, name, fname)
    lines = text.splitlines(keepends=True)
    start, end = key.start_mark.line, _last_line(entry)
    block = yaml.safe_dump({name: changed["indexes"][name]}, sort_keys=False)
    replacement = "".join(_indented(block, key.start_mark.column))
    updated = "".join(lines[:start]) + replacement + "".join(lines[end + 1:])
    if yaml.safe_load(updated) != {**part, "indexes": {**part["indexes"], name: changed["indexes"][name]}}:
        raise IndexesError("%s cannot be updated safely; nothing was changed" % fname)
    return updated


def _last_line(node):
    """The 0-based line after which text can follow `node`: the line its last scalar ends on."""
    while isinstance(node, (yaml.MappingNode, yaml.SequenceNode)) and node.value:
        last = node.value[-1]
        node = last[1] if isinstance(node, yaml.MappingNode) else last
    end = node.end_mark
    return end.line if end.column > 0 else end.line - 1


def _entry_node(text, name):
    """The composed mapping node of index `name` in a registry.d file's text."""
    root = yaml.compose(text)
    ents = next(v for k, v in root.value if k.value == "indexes")
    return next(v for k, v in ents.value if k.value == name)


def _indented(block, col):
    return ["%s%s\n" % (" " * col, ln) if ln else "\n" for ln in block.splitlines()]


def _lines(text):
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    return lines


def _seq_add(lines, key, seq, values):
    """`lines` with `values` appended to the sequence `seq` held under the mapping key node
    `key`, by inserting or rewriting lines only; None when the sequence is not in a layout this
    can extend. A block list grows below its last item. An empty list written inline
    (`key: []`, as an older or migrated entry may hold it) or a key with no value becomes a block list in place,
    keeping a trailing comment on that line."""
    block = yaml.safe_dump(list(values), sort_keys=False, default_flow_style=False)
    if isinstance(seq, yaml.SequenceNode) and not seq.flow_style and seq.value:
        after = _last_line(seq)
        return lines[:after + 1] + _indented(block, seq.start_mark.column) + lines[after + 1:]
    empty_flow = isinstance(seq, yaml.SequenceNode) and seq.flow_style and not seq.value
    empty_null = isinstance(seq, yaml.ScalarNode) and seq.tag.endswith(":null")
    if not (empty_flow or empty_null) or seq.end_mark.line != key.start_mark.line:
        return None
    ln = key.start_mark.line
    line = lines[ln]
    cut = seq.start_mark.column if empty_flow else key.end_mark.column + 1
    tail = line[seq.end_mark.column:].strip()
    if tail and not tail.startswith("#"):
        return None
    head = line[:cut].rstrip()
    if not head.endswith(":"):
        return None
    first = head + ("  " + tail if tail else "") + "\n"
    return lines[:ln] + [first] + _indented(block, key.start_mark.column) + lines[ln + 1:]


def _map_add(lines, mapping, key, values):
    """`lines` with `key: values` added as a block after the last line of the block mapping
    node `mapping`, at its keys' column; None for a flow or empty mapping."""
    if not isinstance(mapping, yaml.MappingNode) or mapping.flow_style or not mapping.value:
        return None
    block = yaml.safe_dump({key: list(values)}, sort_keys=False, default_flow_style=False)
    after = _last_line(mapping)
    return lines[:after + 1] + _indented(block, mapping.value[0][0].start_mark.column) + lines[after + 1:]


def _key_add(lines, mapping, key, values):
    """Append `values` to list `key` of `mapping`, adding the key when it is missing."""
    found = next(((k, v) for k, v in mapping.value if k.value == key), None)
    if found is None:
        return _map_add(lines, mapping, key, values)
    return _seq_add(lines, found[0], found[1], values)


def _docs_text(text, name, docs):
    """`text` with `docs` appended to the docs list of index `name`, by inserting lines only, so
    every comment and line of the file stays as written and in place. Returns None when the
    entry is not in a layout this can extend."""
    entry = _entry_node(text, name)
    if not isinstance(entry, yaml.MappingNode) or entry.flow_style or not entry.value:
        return None
    out = _key_add(_lines(text), entry, "docs", docs)
    return None if out is None else "".join(out)


def _item_text(text, name, pos, key, values, have=None):
    """`text` with `values` added to list `key` (include, exclude, allow_names) of docs entry
    number `pos` of index `name`, by inserting lines only. `have` is the key's effective list
    when the key is missing (an entry with no `include` selects `**/*.md`, so a new key lists
    that default first). Returns None when the entry or list is not in a layout this can
    extend."""
    entry = _entry_node(text, name)
    seq = next((v for k, v in entry.value if k.value == "docs"), None)
    if (not isinstance(seq, yaml.SequenceNode) or seq.flow_style or pos >= len(seq.value)
            or not isinstance(seq.value[pos], yaml.MappingNode) or seq.value[pos].flow_style):
        return None
    item = seq.value[pos]
    if not any(k.value == key for k, _v in item.value):
        values = list(have or []) + list(values)
    out = _key_add(_lines(text), item, key, values)
    return None if out is None else "".join(out)


def _flag_text(text, name, pos, key):
    """`text` with `key: true` on docs entry number `pos` of index `name`, by adding one line at
    the entry's keys' column or rewriting the key's one-line value in place. Returns None when the
    entry or value is not in a layout this can change."""
    entry = _entry_node(text, name)
    seq = next((v for k, v in entry.value if k.value == "docs"), None)
    if (not isinstance(seq, yaml.SequenceNode) or seq.flow_style or pos >= len(seq.value)
            or not isinstance(seq.value[pos], yaml.MappingNode) or seq.value[pos].flow_style
            or not seq.value[pos].value):
        return None
    item, lines = seq.value[pos], _lines(text)
    found = next((v for k, v in item.value if k.value == key), None)
    if found is None:
        after = _last_line(item)
        col = item.value[0][0].start_mark.column
        return "".join(lines[:after + 1] + ["%s%s: true\n" % (" " * col, key)] + lines[after + 1:])
    if not isinstance(found, yaml.ScalarNode) or found.start_mark.line != found.end_mark.line:
        return None
    ln, line = found.start_mark.line, lines[found.start_mark.line]
    return "".join(lines[:ln] + [line[:found.start_mark.column] + "true" + line[found.end_mark.column:]]
                   + lines[ln + 1:])


def _owner_replacements(have, dup, out):
    """Of the allow_names items `dup` that docs entry `have` already names, those the owner
    approves (OWNER_APPROVER) where the entry's item waives nothing (approved by someone else):
    each is appended to `out` as (position in the entry's allow_names, new item), and the rest
    are returned as already there."""
    from .memory import doc_corpus
    items = list(have.get("allow_names") or [])
    keep = []
    for v in dup:
        i = next((i for i, x in enumerate(items) if isinstance(x, dict) and x.get("name") == v.get("name")), None)
        if (i is not None and v.get("approved_by") == doc_corpus.OWNER_APPROVER
                and v.get("name") in doc_corpus.ignored_allow_names({"allow_names": [items[i]]})):
            out.append((i, v))
        else:
            keep.append(v)
    return keep


def _replace_text(text, name, pos, key, idx, value):
    """`text` with item `idx` of list `key` of docs entry `pos` of index `name` replaced by
    `value`, by replacing that item's lines only. Returns None when the list or item is not in a
    block layout whose items each start on their own `- ` line."""
    entry = _entry_node(text, name)
    seq = next((v for k, v in entry.value if k.value == "docs"), None)
    if (not isinstance(seq, yaml.SequenceNode) or seq.flow_style or pos >= len(seq.value)
            or not isinstance(seq.value[pos], yaml.MappingNode) or seq.value[pos].flow_style):
        return None
    lst = next((v for k, v in seq.value[pos].value if k.value == key), None)
    if not isinstance(lst, yaml.SequenceNode) or lst.flow_style or idx >= len(lst.value):
        return None
    node, lines = lst.value[idx], _lines(text)
    start = node.start_mark.line
    if lines[start][:node.start_mark.column].strip() != "-":
        return None
    block = yaml.safe_dump([value], sort_keys=False, default_flow_style=False)
    return "".join(lines[:start] + _indented(block, lst.start_mark.column) + lines[_last_line(node) + 1:])


def _remove_text(text, name, pos):
    """`text` without docs entry number `pos` of index `name`, by deleting its lines only (the
    `docs:` key goes too when it was the last entry). Returns None when the docs list is not a
    block list whose entries each start on their own `- ` line."""
    entry = _entry_node(text, name)
    found = next(((k, v) for k, v in entry.value if k.value == "docs"), None)
    if found is None:
        return None
    key, seq = found
    if (not isinstance(seq, yaml.SequenceNode) or seq.flow_style or pos >= len(seq.value)
            or not isinstance(seq.value[pos], yaml.MappingNode) or seq.value[pos].flow_style):
        return None
    lines = _lines(text)
    item = seq.value[pos]
    if not lines[item.start_mark.line][:item.start_mark.column].strip().startswith("-"):
        return None
    if len(seq.value) == 1:
        start, end = key.start_mark.line, _last_line(seq)
    else:
        start, end = item.start_mark.line, _last_line(item)
    return "".join(lines[:start] + lines[end + 1:])


def _lock(folder):
    """An exclusive lock on folder/.docs-add.lock, opened without following a link and never
    truncated, so a lock file linked to another file cannot change that file."""
    import fcntl
    import stat
    path = folder / indexes.refresh().REGISTRY_LOCK_NAME
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as e:
        raise IndexesError("the lock file %s could not be opened safely (%s); nothing was changed"
                           % (tilde(path), e.strerror))
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise IndexesError("the lock file %s is not a regular file; nothing was changed" % tilde(path))
    lock = os.fdopen(fd, "w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    return lock


def _backup(entry_file, text):
    """Keep the registry.d file's text before a change as `<file>.bak` beside it (the newest
    change only; `*.yaml` never matches it, so the registry never loads it). Returns the path."""
    from . import config
    bak = entry_file.with_name(entry_file.name + ".bak")
    config.atomic_write(str(bak), text)
    return bak


WIDEN_KEYS = (("include", "include glob"), ("exclude", "exclude glob"), ("allow_names", "allowed name"))


def _widen_values(have, d, key):
    """(new values of list `key` for an entry `have`, values already there) from docs entry `d`.
    allow_names compare by name."""
    now = have.get(key) or (["**/*.md"] if key == "include" else [])
    ident = (lambda v: v.get("name") if isinstance(v, dict) else v) if key == "allow_names" else (lambda v: v)
    there = {ident(v) for v in now}
    new, dup = [], []
    for v in d.get(key) or []:
        (dup if ident(v) in there else new).append(v)
        there.add(ident(v))
    return now, new, dup


def _append_docs(name, docs, include_given=True):
    """Append docs entries to index `name` in its registry.d file, under a lock and through a
    temp file, keeping the file's previous text as a backup. The file must hold only that entry;
    the new entries are inserted as lines, so every comment stays where it was. A folder the
    index already lists gets the new include and exclude globs and allowed names appended to its
    entry; a value already there is reported and left as it is, and when nothing is new the file
    is not written. A new entry whose label matches one already there (labels compared without
    case) refuses the whole change. With `include_given` false (no
    --include), a listed folder keeps its include globs. Returns the file, the summary lines,
    and the report lines (all formatted before the write)."""
    import copy
    from . import config
    entry_file = _entry_file(name)
    with _lock(entry_file.parent):
        text = entry_file.read_text()
        part = _lone_entry(text, name, entry_file.name)
        entry = part["indexes"][name]
        have = entry.get("docs") or []
        if not isinstance(have, list) or not all(isinstance(d, dict) for d in have):
            raise IndexesError("the docs list of %s in %s is not a list of entries; edit it by hand"
                               % (name, entry_file.name))
        real = [os.path.realpath(os.path.expanduser(str(d.get("path")))) for d in have]
        labels = {_docs_label(d).casefold() for d in have}
        widen, fresh, widened_labels, already, flags, replace = {}, [], {}, [], set(), {}
        for d in docs:
            where = os.path.realpath(os.path.expanduser(d["path"]))
            if where in real:
                pos = real.index(where)
                for key, what in WIDEN_KEYS:
                    if key == "include" and not include_given:
                        continue
                    _now, new, dup = _widen_values(have[pos], d, key)
                    if key == "allow_names":
                        dup = _owner_replacements(have[pos], dup, replace.setdefault(pos, []))
                    already += ["index %s already has the %s %r for %s"
                                % (name, what, v.get("name") if isinstance(v, dict) else v, d["path"])
                                for v in dup]
                    if new:
                        widen.setdefault(pos, {}).setdefault(key, []).extend(new)
                if d.get("deep_ok"):
                    if have[pos].get("deep_ok") is True:
                        already.append("index %s already has deep_ok for %s" % (name, d["path"]))
                    else:
                        flags.add(pos)
                if pos not in widen and pos not in flags and not replace.get(pos) \
                        and not any(d["path"] in line for line in already):
                    already.append("index %s already lists %s as docs entry %s"
                                   % (name, d["path"], _docs_label(have[pos])))
                widened_labels[id(d)] = (_docs_label(have[pos]), pos)
                continue
            if d["label"].casefold() in labels:
                raise IndexesError("index %s already has a docs entry labeled %r; pass --label "
                                   "to name this one differently. Nothing was changed"
                                   % (name, d["label"]))
            fresh.append(d)
        replace = {pos: items for pos, items in replace.items() if items}
        if not widen and not fresh and not flags and not replace:
            report = _docs_report_lines([have[p] for _l, p in widened_labels.values()])
            return entry_file, already + ["nothing was changed"], report
        want = copy.deepcopy(part)
        grown = copy.deepcopy(have)
        new = text
        for pos, keys in widen.items():
            for key, values in keys.items():
                effective = _widen_values(have[pos], {}, key)[0]
                grown[pos][key] = list(effective) + list(values)
                new = _item_text(new, name, pos, key, values, effective) if new is not None else None
        for pos, items in replace.items():
            for i, item in items:
                grown[pos]["allow_names"][i] = item
                new = _replace_text(new, name, pos, "allow_names", i, item) if new is not None else None
        for pos in flags:
            grown[pos]["deep_ok"] = True
            new = _flag_text(new, name, pos, "deep_ok") if new is not None else None
        if fresh and new is not None:
            new = _docs_text(new, name, fresh)
        want["indexes"][name]["docs"] = grown + fresh
        if new is None or yaml.safe_load(new) != want:
            raise IndexesError("the entry for %s in %s is not in a layout this command can extend "
                               "line by line, so nothing was changed; edit its docs list by hand"
                               % (name, entry_file.name))
        specs = [grown[p] for p in sorted(set(widen) | flags | set(replace))] + fresh
        summary = []
        for d in docs:
            if id(d) not in widened_labels:
                summary.append("added docs entry %s (%s) to index %s" % (d["label"], d["path"], name))
                continue
            label, pos = widened_labels[id(d)]
            added = widen.get(pos, {})
            summary.append("widened docs entry %s (%s) of index %s with %s" % (
                label, d["path"], name, ", ".join(
                    list(added.get("include", [])) + ["exclude %s" % g for g in added.get("exclude", [])]
                    + ["allowed name %s" % a["name"] for a in added.get("allow_names", [])]
                    + (["deep_ok"] if pos in flags else [])
                    + ["the owner's approval of allowed name %s, replacing the one recorded by %s"
                       % (item["name"], (have[pos]["allow_names"][i] or {}).get("approved_by"))
                       for i, item in replace.get(pos, [])])
                or "nothing new"))
        report = _docs_report_lines(specs)
        bak = _backup(entry_file, text)
        config.atomic_write(str(entry_file), new)
    return entry_file, already + summary + ["backup of the previous entry: %s" % tilde(bak)], report


DOCS_USAGE = ("usage: fleetwatch index docs add NAME --docs PATH [--include GLOB ...] "
              "[--exclude GLOB ...] [--label L] [--allow-name FOLDER ...] [--deep-ok]\n"
              "       fleetwatch index docs list [NAME] [--json]\n"
              "       fleetwatch index docs remove NAME (--label L | --path DIR)")


def _changeable(reg, name, action):
    """The registry entry of index `name` when the caller may change its docs entries: a valid,
    registered name the trust guard lets the caller read, owned by the caller (owner_refusal),
    a session index with a privacy block, in a declared group whose protection checks pass."""
    r = indexes.refresh()
    why = r.index_name_problem(name)
    if why:
        raise IndexesError(why)
    if name not in reg["indexes"]:
        raise IndexesError("no index %r in the registry (see `fleetwatch index list`)" % name)
    _guard(reg, name, prompt=False)
    why = r.owner_refusal(reg, name, action)
    if why:
        raise Refused(why)
    entry = reg["indexes"][name]
    if entry.get("kind") == "plain" or not (entry.get("privacy") or {}).get("allowlist"):
        raise IndexesError("index %s has no docs entries to change (it is a plain index or has no "
                           "privacy block)" % name)
    group = entry.get("group")
    if group not in (reg.get("groups") or {}):
        raise IndexesError("index %s is in group %r, which is not declared in the registry, so its "
                           "protection cannot be checked; fix the group first" % (name, group))
    return entry


def _find_docs(have, label=None, path=None):
    """Position of the docs entry with this label (compared without case) or folder (compared
    by real path) in the docs list `have`; IndexesError when none or several match."""
    if label is not None:
        hits = [i for i, d in enumerate(have) if _docs_label(d).casefold() == label.casefold()]
        what = "labeled %r" % label
    else:
        where = os.path.realpath(os.path.expanduser(path))
        hits = [i for i, d in enumerate(have)
                if os.path.realpath(os.path.expanduser(str(d.get("path")))) == where]
        what = "for the folder %s" % tilde(where)
    if len(hits) != 1:
        raise IndexesError("%s docs entr%s %s; nothing was changed (see `fleetwatch index docs "
                           "list`)" % ("no" if not hits else "%d" % len(hits),
                                       "y" if len(hits) < 2 else "ies", what))
    return hits[0]


def _remove_docs(name, label=None, path=None):
    """Remove one docs entry of index `name` from its registry.d file, under the docs lock and
    through a temp file, keeping the previous text as a backup. Returns (file, removed entry,
    backup path)."""
    import copy
    from . import config
    entry_file = _entry_file(name)
    with _lock(entry_file.parent):
        text = entry_file.read_text()
        part = _lone_entry(text, name, entry_file.name)
        have = part["indexes"][name].get("docs") or []
        if not isinstance(have, list) or not all(isinstance(d, dict) for d in have):
            raise IndexesError("the docs list of %s in %s is not a list of entries; edit it by hand"
                               % (name, entry_file.name))
        pos = _find_docs(have, label, path)
        want = copy.deepcopy(part)
        rest = [d for i, d in enumerate(have) if i != pos]
        if rest:
            want["indexes"][name]["docs"] = rest
        else:
            del want["indexes"][name]["docs"]
        new = _remove_text(text, name, pos)
        if new is None or yaml.safe_load(new) != want:
            raise IndexesError("the entry for %s in %s is not in a layout this command can change "
                               "line by line, so nothing was changed; edit its docs list by hand"
                               % (name, entry_file.name))
        bak = _backup(entry_file, text)
        config.atomic_write(str(entry_file), new)
    return entry_file, have[pos], bak


def cmd_docs_remove(reg, args):
    """`index docs remove NAME (--label L | --path DIR)`: remove a docs entry from an index the
    caller owns, with the refusals and ownership rule `docs add` applies."""
    _require_direct_caller("docs remove")
    ap = argparse.ArgumentParser(prog="fleetwatch index docs remove")
    ap.add_argument("name")
    which = ap.add_mutually_exclusive_group(required=True)
    which.add_argument("--label", help="the label of the docs entry to remove")
    which.add_argument("--path", help="the folder of the docs entry to remove")
    a = ap.parse_args(args)
    _changeable(reg, a.name, "docs remove")
    entry_file, gone, bak = _remove_docs(a.name, a.label, a.path)
    print("removed docs entry %s (%s) from index %s" % (_docs_label(gone), gone.get("path"), a.name))
    print("registry entry: %s" % tilde(entry_file))
    print("backup of the previous entry: %s" % tilde(bak))
    print("its documents leave the index at the next refresh, counted under \"%s\""
          % _removed_entry_reason())
    print("next: fleetwatch index refresh %s" % a.name)
    return 0


def _removed_entry_reason():
    from .memory import doc_corpus
    return doc_corpus.REMOVED_ENTRY


def _last_run(name):
    try:
        return json.loads((indexes.refresh().ROOT / name / "state" / "last_run.json").read_text())
    except (OSError, ValueError):
        return {}


def cmd_docs_list(reg, args):
    """`index docs list [NAME] [--json]`: each docs entry's label, folder, globs, allowed names
    and the counts its last refresh recorded. A named index is read under the trust guard; with
    no NAME, the calling session's own index."""
    from .memory import doc_corpus
    ap = argparse.ArgumentParser(prog="fleetwatch index docs list")
    ap.add_argument("name", nargs="?")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(args)
    name = _own_or(a.name, reg)
    if name not in reg["indexes"]:
        raise IndexesError("no index %r in the registry (see `fleetwatch index list`)" % name)
    entry = reg["indexes"][name]
    run = _last_run(name)
    stats = run.get("doc_entries") or {}
    rx = _private_path_re()
    rows = []
    for d in entry.get("docs") or []:
        if not isinstance(d, dict):
            continue
        st = stats.get(doc_corpus.entry_key(d.get("path", ""))) if d.get("path") else None
        rows.append({"label": _docs_label(d), "path": d.get("path"),
                     "include": list(d.get("include") or ["**/*.md"]),
                     "exclude": list(d.get("exclude") or []),
                     "allow_names": _allow_rows(d.get("allow_names")),
                     "deep_ok": d.get("deep_ok") is True,
                     "uncovered": _uncovered_now(d, rx),
                     "last_run": None if st is None else dict(st, finished=run.get("finished"))})
    defaults = sorted(doc_corpus.SKIP_DIRS) + ["dot-folders"]
    if a.json:
        print(json.dumps({"index": name, "default_excludes": defaults, "entries": rows}, indent=1))
        return 0
    if not rows:
        print("index %s has no docs entries" % name)
        return 0
    print("docs entries of index %s (every entry also leaves out %s)" % (name, ", ".join(defaults)))
    for row in rows:
        print("%s  %s" % (row["label"], row["path"]))
        print("    include: %s" % " ".join(shlex.quote(g) for g in row["include"]))
        if row["exclude"]:
            print("    exclude: %s" % " ".join(shlex.quote(g) for g in row["exclude"]))
        if row["deep_ok"]:
            print("    deep_ok: files below the include globs' depth are left out on purpose")
        ignored = set(doc_corpus.ignored_allow_names({"allow_names": row["allow_names"]}))
        for x in row["allow_names"]:
            if x.get("name") in ignored:
                print("    allowed name ignored: %s (approved by %s, not the owner, so it waives "
                      "nothing)" % (x.get("name"), x.get("approved_by")))
                continue
            print("    allowed name: %s (approved by %s%s)" % (
                x.get("name"), x.get("approved_by") or "the owner, by hand",
                ", %s" % x["approved"] if x.get("approved") else ""))
        st = row["last_run"]
        if st is None:
            print("    last refresh: no counts yet (refresh the index to count its files)")
        else:
            print("    last refresh (%s): %d matched%s%s" % (
                st.get("finished") or "?", st.get("matched", 0),
                ", %d excluded" % st["excluded"] if st.get("excluded") else "",
                ", %d skipped by the never-index rule" % st["never_index"] if st.get("never_index") else ""))
            if st.get("missing"):
                print("    warning: %s" % indexes.refresh().missing_text(row["path"], st))
        if row["uncovered"]:
            print("    warning: %s" % doc_corpus.uncovered_text(row["uncovered"]))
    return 0


def _allow_rows(items):
    """An entry's allow_names as dicts, for `docs list`: a name written as a plain string (a
    hand edit, which refresh honors as the owner's) becomes {"name": NAME}."""
    out = []
    for x in items or []:
        if isinstance(x, str) and x.strip():
            out.append({"name": x})
        elif isinstance(x, dict):
            out.append(dict(x))
    return out


def _private_path_re():
    """The rule packs' private_paths regex, or None when the packs cannot be loaded."""
    try:
        from .memory.privacy_scan import RuleSet
        return RuleSet(indexes.refresh().SETTINGS.rule_packs).private_path_re
    except Exception:
        return None


def _uncovered_now(d, rx):
    """doc_corpus.uncovered() counts for docs entry `d`, counted now (this walks the whole
    folder, so only commands a person runs call it); None for an entry with deep_ok or a missing
    folder."""
    from .memory import doc_corpus
    if d.get("deep_ok") is True or not d.get("path") or not os.path.isdir(os.path.expanduser(str(d["path"]))):
        return None
    try:
        return doc_corpus.discover_entry(d, private_path_re=rx)[1]["uncovered"] or {}
    except (OSError, ValueError):
        return None


def cmd_docs(reg, args):
    """`index docs add | list | remove`. `add NAME --docs PATH`: a docs entry for an index the
    caller owns. Applies the refusals `index add` applies (direct caller, the trust guard, the
    never-index folders, a protected group's scanner rules) and the ownership rule `forget`
    applies."""
    if args and args[0] == "list":
        return cmd_docs_list(reg, args[1:])
    if args and args[0] == "remove":
        return cmd_docs_remove(reg, args[1:])
    if not args or args[0] != "add":
        return _fail(DOCS_USAGE)
    _require_direct_caller("docs add")
    ap = argparse.ArgumentParser(prog="fleetwatch index docs add")
    ap.add_argument("name")
    ap.add_argument("--docs", action="append", required=True, help="a folder of documents")
    ap.add_argument("--include", action="append",
                    help="glob under the folder (repeatable; default **/*.md)")
    ap.add_argument("--exclude", action="append",
                    help="glob of files or folders to leave out, applied after --include "
                         "(repeatable)")
    ap.add_argument("--label", action="append", help="label of the folder (default: its name)")
    ap.add_argument("--deep-ok", action="store_true",
                    help="files below the depth the include globs reach are left out on purpose "
                         "(a folder of vendored trees): `docs list` stops warning about them")
    ap.add_argument("--allow-name", action="append", metavar="FOLDER",
                    help="a folder name holding a never-index word whose contents are not "
                         "private; recorded with who approved it (repeatable; not for a "
                         "protected group)")
    a = ap.parse_args(args[1:])
    r = indexes.refresh()
    name = a.name
    entry = _changeable(reg, name, "docs add")
    group = entry.get("group")
    if indexes.is_protected(group, r.SETTINGS.protected_groups):
        if a.allow_name:
            raise IndexesError("a %s index cannot take --allow-name: a protected index never waives "
                               "the never-index words" % group)
        from .memory.privacy_scan import RuleSet, Scanner
        try:
            deny = entry["privacy"].get("denylist")
            scanner = Scanner(Path(r.CONFIG_ROOT) / entry["privacy"]["allowlist"],
                              Path(r.CONFIG_ROOT) / deny if deny else None,
                              RuleSet(r.SETTINGS.rule_packs))
            problems = r.protection_problems(group, scanner, doc_options=entry.get("doc_options"),
                                             docs=entry.get("docs"))
        except Exception as e:
            problems = ["its scanner could not be loaded (%s)" % e]
        if problems:
            raise IndexesError("a %s index cannot take a docs entry: %s" % (group, "; ".join(problems)))
    from .memory import doc_corpus
    if a.allow_name and indexes.classify_caller().kind != "owner":
        raise Refused("refused: an allowed name waives a privacy guard, so only the owner can add "
                      "one: run this command yourself in a terminal outside any Claude session")
    allow = _allow_items(a.allow_name, doc_corpus.OWNER_APPROVER)
    docs = _docs_entries(a.docs, a.include, a.label, single_label=None, exclude=a.exclude,
                         allow=allow, deep_ok=a.deep_ok)
    for d in docs:
        if not os.path.isdir(os.path.expanduser(d["path"])):
            raise IndexesError("the docs folder %s does not exist" % d["path"])
    entry_file, summary, report = _append_docs(name, docs, include_given=bool(a.include))
    for line in summary:
        print(line)
    print("registry entry: %s" % tilde(entry_file))
    for line in report:
        print(line)
    print("next: fleetwatch index refresh %s" % name)
    return 0


def _session_id_by_name(paths, name):
    """sessionId of the newest session registry file with this name."""
    best, sid = -1, None
    for f in Path(paths["sessions"]).glob("*.json"):
        try:
            d = data.load_json(str(f))
            if isinstance(d, dict) and d.get("name") == name and d.get("sessionId"):
                if f.stat().st_mtime > best:
                    best, sid = f.stat().st_mtime, d["sessionId"]
        except (OSError, ValueError):
            continue
    if sid is None:
        raise IndexesError("no running session named %r; run this from inside it, or pass "
                           "--session-id" % name)
    return sid


def _session_records(sessions_dir, keep_names=()):
    """Known session IDs, their newest names, and whether a recorded process is live.

    A numeric record without a usable sessionId is skipped, as status._registry skips it: it names
    no session, so it can neither be a target nor hide a live one. The exception is a record whose
    name is one in `keep_names` (the owner's), which still refuses, since it could be the owner's."""
    folder = Path(sessions_dir)
    try:
        files = list(folder.iterdir())
    except OSError as e:
        raise Refused("refused: cannot read session records (%s)" % e) from e
    records = {}
    for path in files:
        if not re.fullmatch(r"[0-9]+\.json", path.name):
            continue
        try:
            record = data.load_json(str(path))
            if isinstance(record, dict) and not (isinstance(record.get("sessionId"), str) and record["sessionId"]) \
                    and record.get("name") not in keep_names:
                continue  # no sessionId and not the owner's: it names no session, so skip it
            if not isinstance(record, dict) or not isinstance(record.get("sessionId"), str) \
                    or not record["sessionId"] or not isinstance(record.get("name", ""), str):
                raise ValueError("missing sessionId or invalid name")
            mtime = path.stat().st_mtime_ns
        except (OSError, ValueError) as e:
            raise Refused("refused: cannot identify session record %s (%s)" % (path.name, e)) from e
        sid = record["sessionId"]
        prior = records.get(sid)
        live = prune.live_now({"sessions": str(folder)}, time.time(), sid, "")
        if prior is None or mtime >= prior[2]:
            records[sid] = (record.get("name", ""),
                            live or bool(prior and prior[1]), mtime)
        elif live:
            records[sid] = (prior[0], True, prior[2])
    return records


def _transfer_refusal(reg, name, target, caller, records):
    """Return the failed transfer rule, or None for an authorized direct caller."""
    entry = reg["indexes"][name]
    if caller.kind in ("delegated", "untrusted"):
        return "refused: %s caller may not transfer an index" % ("an untrusted" if caller.kind == "untrusted" else "a delegated")
    if caller.kind == "owner":
        return None
    if caller.kind != "session" or not caller.session:
        return "refused: caller is not an identified session or the owner at a terminal"
    if indexes.is_protected(entry.get("group"), indexes.refresh().SETTINGS.protected_groups):
        return "refused: only the owner at a terminal may transfer an index in a protected group"
    old_id = entry.get("owner_session_id")
    if old_id and old_id == caller.session[1]:
        return None
    if not isinstance(old_id, str) or not old_id:
        return "refused: the index has no owner_session_id to verify as ended"
    if records.get(old_id, (None, False, None))[1]:
        return "refused: the current owner session is still live"
    if target != caller.session[1]:
        return "refused: an orphan may be claimed only by the target session itself"
    why = indexes.read_refusal(reg, indexes.Caller("session", (records[target][0], target)), name)
    if why and why != indexes.NEEDS_PRESENCE:
        return "refused: the target session cannot read the index: %s" % why
    return None


def owned_indexes(session_id, reg=None):
    """Names of the registered indexes whose recorded owner session is `session_id`."""
    if reg is None:
        reg = indexes.load_registry()
    return sorted(n for n, e in reg["indexes"].items()
                  if isinstance(e, dict) and e.get("owner_session_id") == session_id)


def _transfer_access_refusal(before, after, ids, records):
    """Refuse a session transfer that makes any involved session a new reader."""
    for sid in dict.fromkeys(ids):
        caller = indexes.Caller("session", (records.get(sid, ("",))[0], sid))
        for index_name in sorted(indexes.all_entries(after)):
            if (indexes.read_refusal(before, caller, index_name) not in (None, indexes.NEEDS_PRESENCE)
                    and indexes.read_refusal(after, caller, index_name) is None):
                return "refused: session %s would gain read access to index %r" % (sid, index_name)
    return None


def transfer_index(name, to_session, add_transcripts=(), dry_run=False, sessions_dir=None,
                   presence_checked=False, remove_transcripts=()):
    """Hand index `name` to `to_session` under `_transfer_refusal`'s rules; returns the message to
    print. Raises Refused when the transfer is not allowed or cannot be verified. With dry_run it
    makes every check and writes nothing."""
    r = indexes.refresh()
    if r.index_name_problem(name) or name not in indexes.load_registry()["indexes"]:
        raise Refused("refused: unknown index %r" % name)
    if not r.SESSION_ID_RE.fullmatch(to_session):
        raise Refused("refused: malformed target session id %r" % to_session)
    for sid in [*add_transcripts, *remove_transcripts]:
        if not r.SESSION_ID_RE.fullmatch(sid):
            raise Refused("refused: malformed transcript session id %r" % sid)
    overlap = set(add_transcripts) & set(remove_transcripts)
    if overlap:
        raise Refused("refused: cannot both remove and add transcript session %s" % sorted(overlap)[0])
    from . import config
    entry_dir = Path(r.REGISTRY_DIR)
    with (contextlib.nullcontext() if dry_run else _lock(entry_dir)):
        hits = []
        for path in entry_dir.glob("*.yaml"):
            try:
                raw = path.read_bytes()
                parsed = yaml.safe_load(raw.decode("utf-8")) or {}
            except (OSError, UnicodeError, yaml.YAMLError) as e:
                raise Refused("refused: cannot read registry entry %s (%s)" % (path.name, e)) from e
            if isinstance(parsed, dict) and name in (parsed.get("indexes") or {}):
                hits.append((path, raw))
        if len(hits) != 1:
            raise Refused("refused: index %r needs exactly one registry.d entry to transfer"
                          % name)
        entry_file, text = hits[0]
        part, _ = _transfer_entry(text.decode("utf-8"), name, entry_file.name)
        entry = part["indexes"][name]
        # Re-read both authorization inputs while holding the registry writer's lock.
        reg = indexes.load_registry()
        if name not in reg["indexes"]:
            raise Refused("refused: unknown index %r" % name)
        reg["indexes"][name] = entry
        records = _session_records(sessions_dir if sessions_dir is not None
                                   else data.default_paths()["sessions"],
                                   keep_names=[n for n in (entry.get("owner_session"),) if isinstance(n, str) and n])
        if to_session not in records:
            raise Refused("refused: unknown target session %r" % to_session)
        caller = indexes.classify_caller()
        why = _transfer_refusal(reg, name, to_session, caller, records)
        if why:
            raise Refused(why)
        old_name, old_id = entry.get("owner_session"), entry.get("owner_session_id")
        if old_id == to_session and not remove_transcripts and not add_transcripts:
            return "index %s: nothing to change" % name
        transcripts = entry.get("transcripts")
        if not isinstance(transcripts, dict) or not isinstance(transcripts.get("sessions"), list):
            raise Refused("refused: index %r has no transcripts.sessions list to extend" % name)
        if caller.kind != "owner":
            if remove_transcripts:
                raise Refused("refused: only the owner at a terminal may correct transcript access")
            for sid in add_transcripts:
                if sid != old_id:
                    raise Refused("refused: only the owner at a terminal may add other sessions' transcripts")
        protected = r.SETTINGS.protected_groups
        for sid in [to_session] + list(add_transcripts):
            if sid in transcripts["sessions"]:
                continue
            for other_name, other in indexes.all_entries(reg).items():
                if not isinstance(other, dict) or not indexes.is_protected(other.get("group"), protected):
                    continue
                if sid == other.get("owner_session_id") or sid in indexes.listed_session_ids(other):
                    if caller.kind != "owner" or not indexes.is_protected(
                            entry.get("group"), [other.get("group")]):
                        raise Refused("refused: session %s belongs to protected index %r; only the owner at a terminal may add it to an index in the same group" % (sid, other_name))
        changed = copy.deepcopy(part)
        new_entry = changed["indexes"][name]
        new_name = records[to_session][0]
        new_entry["owner_session_id"] = to_session
        new_entry["owner_session"] = new_name
        sessions = new_entry["transcripts"]["sessions"]
        for sid in remove_transcripts:
            if sid == to_session or sid not in sessions:
                raise Refused("refused: removal must name a listed session other than the new owner")
            sessions[:] = [listed for listed in sessions if listed != sid]
        for sid in [to_session] + list(add_transcripts):
            if sid not in sessions:
                sessions.append(sid)
        new_entry.setdefault("transferred", []).append({
            "from": {"name": old_name, "id": old_id},
            "to": {"name": new_name, "id": to_session}, "at": date.today().isoformat()})
        if caller.kind != "owner":
            after = copy.deepcopy(reg)
            after["indexes"][name] = new_entry
            why = _transfer_access_refusal(reg, after, [to_session, *add_transcripts], records)
            if why:
                raise Refused(why)
        if indexes.is_enforced(name, entry.get("group")):
            why = indexes.enforced_refusal(reg, caller, name, "transfer")
            if why and why != indexes.NEEDS_PRESENCE:
                raise Refused(why)
            if not dry_run and not presence_checked and why == indexes.NEEDS_PRESENCE:
                try:
                    presence.require("transfer", "%s to %s" % (name, data.clean(new_name)), caller)
                except presence.PresenceRefused as exc:
                    raise Refused(str(exc)) from exc
        if not dry_run:
            if entry_file.read_bytes() != text:
                raise Refused("refused: registry entry changed during transfer; nothing was changed")
            updated_text = _transfer_text(text.decode("utf-8"), name, entry_file.name, changed)
            _backup(entry_file, text.decode("utf-8"))
            if entry_file.read_bytes() != text:
                raise Refused("refused: registry entry changed during transfer; nothing was changed")
            config.atomic_write(str(entry_file), updated_text)
    if not dry_run:
        from . import index_orphans
        index_orphans.transferred(name, to_session)
    return "%s index %s from %s (%s) to %s (%s), group %s" % (
        "would transfer" if dry_run else "transferred", name, data.clean(old_name), old_id,
        data.clean(new_name), to_session,
        entry.get("group"))


def cmd_transfer(reg, args):
    ap = argparse.ArgumentParser(
        prog="fleetwatch index transfer",
        description="Move an index to a known session. Only the owner at a terminal may transfer a protected index or remove a mistaken transcript ID. A former owner's history remains unless explicitly corrected.")
    ap.add_argument("name")
    ap.add_argument("--to-session", required=True, metavar="SESSION_ID")
    ap.add_argument("--add-transcripts", nargs="+", action="extend", default=[], metavar="ID",
                    help="additional session IDs; a session may name only the current owner ID")
    ap.add_argument("--remove-transcripts", nargs="+", action="extend", default=[], metavar="ID",
                    help="remove mistakenly added session IDs (terminal owner only)")
    a = ap.parse_args(args)
    print(transfer_index(a.name, a.to_session, a.add_transcripts,
                         remove_transcripts=a.remove_transcripts))
    return 0


def cmd_migrate(reg, args):
    ap = argparse.ArgumentParser(prog="fleetwatch index migrate")
    ap.add_argument("name")
    ap.add_argument("--from", dest="old", required=True, metavar="OLD_ROOT")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(args)
    if a.force:
        _require_direct_caller("migrate --force")
    # The live registry's entry first: an index already here is overwritten only by a
    # session the guard lets read it (--force included). The old entry is checked too.
    _guard(reg, a.name)
    old = Path(os.path.expanduser(a.old))
    if (old / "registry.yaml").exists() or (old / "registry.d").is_dir():
        _guard(indexes.refresh().load_registry(old / "registry.yaml", old / "registry.d"), a.name)
    from . import index_migrate
    return index_migrate.migrate(a.name, a.old, a.force)


def cmd_verify(reg, args):
    ap = argparse.ArgumentParser(prog="fleetwatch index verify")
    ap.add_argument("name")
    ap.add_argument("--baseline")
    ap.add_argument("--compare-old", metavar="OLD_ROOT")
    a = ap.parse_args(args)
    _guard(reg, a.name)
    from . import index_migrate
    return 1 if index_migrate.verify(a.name, a.baseline, a.compare_old) else 0


def main(argv):
    argv = list(argv)
    verb, rest = (argv[0], argv[1:]) if argv else ("", [])
    if verb in ("", "-h", "--help"):
        print(USAGE)
        return 0
    if verb == "schedule":
        from . import schedule
        return schedule.main(rest)
    try:
        if verb in ("retag", "triage", "forget"):
            if not rest or rest[0].startswith("-") or (verb == "forget" and len(
                    [a for a in rest if a != "--force"]) != 2):
                return _fail("usage: fleetwatch index %s NAME%s" % (verb, {
                    "retag": " [--all]", "forget": " SESSION_ID [--force]"}.get(verb, "")))
            reg = indexes.load_registry()
            if verb in ("triage", "forget"):
                _guard(reg, rest[0], prompt=False)
                if verb == "forget" and rest[0] in reg["indexes"]:
                    why = indexes.refresh().owner_refusal(reg, rest[0], "forget", prompt=False)
                    if why and why != indexes.NEEDS_PRESENCE:
                        raise Refused(why)
            else:
                _guard(reg, rest[0])
        if verb in ("retag", "discover", "triage", "forget"):
            indexes.refresh().main([verb] + rest)
            return 0
        table = {"list": cmd_list, "status": cmd_status, "refresh": cmd_refresh, "file": cmd_file,
                 "build": cmd_build, "add": cmd_add, "docs": cmd_docs, "transfer": cmd_transfer,
                 "migrate": cmd_migrate, "verify": cmd_verify}
        if verb not in table:
            return _fail("unknown command %r\n%s" % (verb, USAGE))
        return table[verb](indexes.load_registry(), rest) or 0
    except Refused as e:
        return _fail(str(e), 3)
    except IndexesError as e:
        return _fail(("refused: " if verb == "transfer" else "") + str(e),
                     3 if verb == "transfer" else 2)
    except Exception as e:
        if verb == "transfer":
            return _fail("refused: cannot verify or write the transfer (%s)" % e, 3)
        raise
