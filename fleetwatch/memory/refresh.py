#!/usr/bin/env python3
"""Refresh every index in the registry (registry.yaml in the index root, settings.toml
[paths] index_root): transcripts and reference documents, scrubbed, tagged and rebuilt only
when something changed.

    refresh_all.py                        refresh every registered index (what launchd runs)
    refresh_all.py --index NAME           refresh one index
    refresh_all.py index-now NAME         same as --index NAME
    refresh_all.py index-now NAME PATH    reconvert one just-filed document, then rebuild
                                          (a plain index reruns its refresh commands)
    refresh_all.py discover               list project folders not in the registry
                                          (nothing is ever indexed from this)
    refresh_all.py status                 last run per index, entries, tags, usage, staleness
    refresh_all.py retag NAME [--all]     re-tag an index without reparsing: entries whose prompt
                                          or taxonomy hash changed (--all: every entry), then
                                          rebuild
    refresh_all.py triage NAME            list person-name candidates not on the allowlist
                                          (counts only; writes no corpus or state)
    refresh_all.py forget NAME SESSION_ID [--force]
                                          remove one session's records, tags and corpus
                                          files from an index, then rebuild

Options for a refresh: --full (reparse everything and embed every window again), --no-tag,
--tag-budget N, --build (force the engine build).

Needs spaCy (the `memory` extra). The engine build runs `fleetwatch index build NAME` (or an
index folder's own search.py) under settings.toml [paths] build_python (default: this Python). Paths, the owner's identity, the
zone, the heartbeat patterns, the rule packs and the protected groups come from settings.toml
(fleetwatch.settings.indexer); an invalid settings.toml stops the run before any index is touched.
Each index has an atomic mkdir lock that records its holder's process ID (broken at once when
that process is gone, or after 60 minutes if it has no recorded holder); one index failing
never stops the others. A whole-registry run takes the index whose last refresh is oldest first,
and at its end tries an index whose build timed out once more.
Only one whole-registry run goes at a time (run_lock); a scheduled run that finds one running
refreshes the indexes it has not reached, from the end of its queue (at most one such helper,
help_lock), and builds of one index file wait for each other (the engine's build_lock). The process exits if its
resident memory passes 4 GB.
"""
import argparse
import contextlib
import fcntl
import glob as globmod
import hashlib
import io
import json
import os
import re
import resource
import secrets
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections import Counter
from datetime import datetime
from pathlib import Path

import yaml

from fleetwatch import migrate, settings as fleetwatch_settings
from fleetwatch.providers import format_counts
from fleetwatch.search import build_progress

from . import antigravity_parse, codex_parse, doc_corpus, routing, session_parse, session_tagger
from .privacy_scan import RuleSet, Scanner, protected_ready

LOCK_STALE_S = 3600


class UnfinishedRefresh(RuntimeError):
    """A partial operation must wait for the full corpus reconciliation."""
# run_one and run_plain return True, False, or SKIPPED when another process holds the index's
# lock. SKIPPED is truthy, so a caller that only asks whether the index failed reads a skip as
# no failure; one that counts successes or failure streaks must test for it.
SKIPPED = "skipped"
BUILTIN_DEFAULTS = dict(schedule_minutes=30, tag=True, tag_budget_per_run=400)
MEM_CAP = 4 << 30


def configure(s=None):
    """Point this module at indexer settings (a fleetwatch.settings.IndexerSettings; default:
    settings.toml). Sets ROOT (each index's data folder), CONFIG_ROOT (the registry and each
    index's config; the same folder as ROOT in a one-root layout), REGISTRY, REGISTRY_DIR, FAILURES_LOG, PROJECTS, BUILD_PY,
    SETTINGS, PARSE_RULES, RULESET and COLUMN_DENYLIST. Raises SettingsError or ValueError
    (a rule pack that cannot be loaded)."""
    global SETTINGS, ROOT, CONFIG_ROOT, REGISTRY, REGISTRY_DIR, FAILURES_LOG, PROJECTS, BUILD_PY
    global PARSE_RULES, RULESET, COLUMN_DENYLIST
    s = s or fleetwatch_settings.indexer()
    rules = RuleSet(s.rule_packs)
    SETTINGS, RULESET = s, rules
    ROOT = s.index_root
    CONFIG_ROOT = s.config_root or ROOT
    REGISTRY, REGISTRY_DIR = CONFIG_ROOT / "registry.yaml", CONFIG_ROOT / "registry.d"
    FAILURES_LOG = ROOT / "logs" / "failures.log"
    PROJECTS, BUILD_PY = s.projects_dir, s.build_python
    PARSE_RULES = session_parse.TranscriptRules.from_settings(s)
    COLUMN_DENYLIST = list(s.column_denylist) if s.column_denylist is not None else list(
        dict.fromkeys(doc_corpus.DEFAULT_OPTS["column_denylist"] + rules.column_denylist))


# Importing never fails, but nothing scrubs under fallback rules: with a bad settings.toml or
# rule pack, main() reports it and stops, and Index refuses to start.
# Importing never moves a folder: the one-time folder migration runs only from a command-line
# entry point (fleetwatch's main, or this file run as a script), so a test or a library caller
# that imports this module never touches a real home.
SETTINGS_ERROR = None


def load_settings():
    """configure() from settings.toml; a bad file sets SETTINGS_ERROR and leaves fallback rules
    in place, which main() and Index refuse to run under."""
    global SETTINGS_ERROR
    SETTINGS_ERROR = None
    try:
        configure()
    except ValueError as e:
        SETTINGS_ERROR = e
        configure(fleetwatch_settings.indexer(raw={}))


load_settings()


def protection_problems(group, scanner, settings=None, doc_options=None, docs=None):
    """Why an index in `group` may not refresh with this scanner, as a list of messages
    (empty when it may). A protected group (settings.toml [groups] protected) needs every
    redaction on: no keep_patterns, person names and anonymous-id pairing on, rule packs that
    supply both institution id patterns and anonymous-id rules (so a pack that went missing
    can never leave its ids in the corpus), and, when the entry's `doc_options` sets its own
    column_denylist, every column the composed list drops. Its `doc_options` may not set a
    column_keep: a keep word re-admits every denied header that also holds it. Its `docs`
    entries may not carry allow_names: a protected index never waives the never-index words."""
    settings = settings or SETTINGS
    if not fleetwatch_settings.is_protected(group, settings.protected_groups):
        return []
    out = []
    if not scanner.person_names:
        out.append("person_names: false is not allowed for a %s index" % group)
    if scanner.keep_res:
        out.append("keep_patterns is not allowed for a %s index; use keep: literals" % group)
    if scanner.rules.anon_res and not scanner.pairing_on:
        out.append("anon_id_pairing: false is not allowed for a %s index" % group)
    ok, reason = protected_ready(scanner.rules)
    if not ok:
        out.append("a %s index: %s" % (group, reason))
    cols = (doc_options or {}).get("column_denylist")
    if cols is not None:
        missing = sorted(set(doc_corpus.column_words(COLUMN_DENYLIST)) - set(doc_corpus.column_words(cols)))
        if missing:
            out.append("doc_options.column_denylist for a %s index must keep every column of the "
                       "composed list; it leaves out %d (add them, or drop the override)"
                       % (group, len(missing)))
    if doc_corpus.column_words((doc_options or {}).get("column_keep")):
        out.append("doc_options.column_keep is not allowed for a %s index; it re-admits denied "
                   "columns" % group)
    if any(isinstance(d, dict) and d.get("allow_names") for d in docs or []):
        out.append("docs allow_names is not allowed for a %s index; it waives the never-index "
                   "words" % group)
    return out


def check_protected(name, group, scanner, settings=None, doc_options=None, docs=None):
    """Raise ValueError naming every protection_problems() entry for index `name`."""
    problems = protection_problems(group, scanner, settings, doc_options, docs)
    if problems:
        raise ValueError("%s: %s" % (name, "; ".join(problems)))


TRANSCRIPT_SOURCES = {"claude": session_parse.ClaudeSource, "codex": codex_parse.CodexSource,
                      "antigravity": antigravity_parse.AntigravitySource}
# Sources whose `transcripts:` block names one folder in `path` instead of `project_dir`.
PATH_SOURCES = ("codex", "antigravity")


def source_name(t):
    """The `source` of a `transcripts:` block: `claude` (the default; the block names
    `project_dir`), or `codex` or `antigravity` (the block names `path`, the folder that
    holds every session of that tool)."""
    name = t.get("source", "claude")
    if name not in TRANSCRIPT_SOURCES:
        raise ValueError("transcripts.source must be one of %s, not %r"
                         % (", ".join(TRANSCRIPT_SOURCES), name))
    return name


def transcript_source(t):
    """The source object for a `transcripts:` block."""
    return TRANSCRIPT_SOURCES[source_name(t)]()


def agent_sources():
    """Provider-agnostic map of routable external agent sources ({provider_name: source_cls}).
    Any source registered in TRANSCRIPT_SOURCES that implements run_meta() participates."""
    return {name: cls for name, cls in TRANSCRIPT_SOURCES.items()
            if cls is not session_parse.ClaudeSource and callable(getattr(cls, "run_meta", None))}


def routing_cache_path():
    # Leading dot keeps the cache out of logs/ and guarantees it can never collide with an index name.
    return ROOT / ".routing-cache.json"


def resolve_routing(reg, ledger_path=None, git_cmd=None):
    return routing.resolve_all(
        reg, SETTINGS, agent_sources(), ledger_path=ledger_path,
        git_cmd=git_cmd, cache_path=routing_cache_path(), project_dirs_fn=project_dirs,
        placement_path=Path(fleetwatch_settings.state_dir()) / "placements.json")


def _merge_session_records(groups_of_records):
    """Merge records from Claude and routed agent sources while keeping each session's exchanges
    contiguous in chronological order by session start time."""
    by_session = {}
    order = []
    for recs in groups_of_records:
        for r in recs:
            key = (r.get("provider") or "", r["session"])
            if key not in by_session:
                by_session[key] = []
                order.append(key)
            by_session[key].append(r)
    by_key = sorted(order, key=lambda k: (by_session[k][0].get("ts") or "", k[1], k[0]))
    out = []
    for k in by_key:
        out.extend(by_session[k])
    return out


def load_routed_runs(runs, provider, src_cls, provider_state, scanner, opts, rules,
                     full=False, triage=None, on_missing="hold", all_present_sids=None,
                     unreadable_sids=None):
    """Parse and scrub routed agent runs assigned to one index for one provider.

    Constraint: a previously stored run that still exists on disk but resolved to a different
    index (or unplaced) is always removed here, so no run stays indexed in two indexes.
    """
    if on_missing not in session_parse.ON_MISSING:
        raise ValueError("transcripts.on_missing must be one of %s, not %r"
                         % (", ".join(session_parse.ON_MISSING), on_missing))
    sess = provider_state / "sessions"
    if not runs and not sess.is_dir():
        return [], dict(sessions=0, new=0, files_reparsed=0, removed=0, held=0, dropped_new=0)
    sess.mkdir(parents=True, exist_ok=True)
    source = src_cls()
    sig = "%s|%s" % (scanner.version, session_parse.opts_sig(opts))
    keep = sorted(((r.start_time or 0.0, r.session_id, r.path) for r in runs),
                  key=lambda item: (item[0], item[1]))
    keep_sids = {sid for _, sid, _ in keep}
    present_sids = set(all_present_sids or ()) | keep_sids
    unreadable_sids = set(unreadable_sids or ())

    held, removed = [], set()
    tally = {}
    for p in sorted(sess.glob("*.jsonl")) + sorted(sess.glob("*.cursor.json")):
        sid = p.name.split(".")[0]
        if sid in keep_sids:
            continue
        moved_elsewhere = sid in present_sids and sid not in unreadable_sids
        if sid in unreadable_sids or (not moved_elsewhere and on_missing == "hold"):
            if p.name == sid + ".jsonl" and triage is None:
                recs = session_parse.hold_records(sess, sid, scanner, sig, full, opts, tally)
                if recs:
                    held.append((recs[0]["ts"], sid, recs))
            continue
        removed.add(sid)
        if triage is None:
            p.unlink()

    allrecs, n_new, n_files = [], 0, 0
    for _ts0, sid, path in sorted(keep + held, key=lambda k: (str(k[0]), k[1])):
        sp = sess / (sid + ".jsonl")
        curp = sess / (sid + ".cursor.json")
        if isinstance(path, list):
            allrecs += session_parse.drop_replays(path)
            continue
        old, cursor = [], None
        rescan = False
        if sp.exists() and curp.exists() and not full and triage is None:
            cursor = json.loads(curp.read_text())
            if cursor.get("scan_version") != sig:
                cursor = None
                rescan = True
            else:
                old = session_parse.read_records(sp)
        elif sp.exists() and full and triage is None:
            rescan = True
        recs, cur, old = source.parse(path, cursor, old, opts, rules)
        if cur is None and not recs and not old and rescan and sp.exists() and triage is None:
            allrecs += session_parse.drop_replays(
                session_parse.hold_records(sess, sid, scanner, sig, full, opts, tally))
            continue
        for r in recs:
            r.pop("seen", None)
            r["session"] = sid
            r["id"] = session_parse.exchange_id(sid, r.get("ex", "EX"), r["n"], opts,
                                                source.id_stem(sid))
            r.setdefault("provider", provider)
        session_parse.withhold_matching(recs, opts.get("withhold_patterns"))
        if recs:
            n_files += 1
            scanner.scan_records(recs, triage)
            tally["dropped_new"] = tally.get("dropped_new", 0) + sum(
                1 for r in recs if r.get("dropped"))
        n_new += len(recs)
        merged = old + recs
        if triage is None and (recs or (getattr(source, "keep_empty", False)
                                        and cur is not None and cur is not cursor)):
            tmp = sp.with_suffix(".tmp")
            with open(tmp, "w") as fh:
                for r in merged:
                    fh.write(json.dumps(r, ensure_ascii=False) + "\n")
            os.replace(tmp, sp)
            cur["scan_version"] = sig
            curp.write_text(json.dumps(cur))
        part = session_parse.drop_replays(merged)
        try:
            recent = path.stat().st_mtime > time.time() - 900
        except OSError:
            recent = False
        if part and recent:
            part[-1]["open"] = True
        allrecs += part
    return allrecs, dict(sessions=len(keep), new=n_new, files_reparsed=n_files,
                         removed=len(removed), held=len(held),
                         dropped_new=tally.get("dropped_new", 0), **source.stats())


def project_dirs(t):
    """An index's transcript folders. For a Claude index `project_dir` is one folder or a
    list of them; a list covers a session whose working directory moved, which starts a new
    project folder. A Codex or Antigravity index names its sessions folder in `path`."""
    name = source_name(t)
    if name in PATH_SOURCES:
        if not t.get("path"):
            raise ValueError("transcripts.path is required when transcripts.source is %s" % name)
        return [Path(os.path.expanduser(t["path"]))]
    pd = t["project_dir"]
    return [Path(os.path.expanduser(p)) for p in (pd if isinstance(pd, list) else [pd])]


def arm_memory_cap(limit=MEM_CAP):
    """macOS refuses RLIMIT_AS, so a watchdog enforces the cap on peak resident size."""
    scale = 1 if sys.platform == "darwin" else 1024

    def watch():
        while True:
            if resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * scale > limit:
                sys.stderr.write("memory cap of %d GB reached; exiting\n" % (limit >> 30))
                os._exit(70)
            time.sleep(0.5)
    threading.Thread(target=watch, daemon=True).start()


def load_registry(registry=None, registry_dir=None):
    """registry.yaml holds defaults, groups and older entries. Each file in registry.d/ holds
    one session's own entries under `indexes:`, so sessions joining at the same time never
    edit the same file.

    While a session moves its entry out of registry.yaml, both copies exist for a moment: the
    registry.d copy wins and the inline one is ignored with a warning. A name defined in two
    registry.d files is ambiguous, so that one index is skipped with an error and every other
    index still refreshes; one session's mistake never stops the job for everyone.

    `registry` and `registry_dir` default to REGISTRY and REGISTRY_DIR."""
    registry = REGISTRY if registry is None else Path(registry)
    registry_dir = REGISTRY_DIR if registry_dir is None else Path(registry_dir)
    reg = (yaml.safe_load(registry.read_text()) or {}) if registry.exists() else {}
    reg.setdefault("defaults", dict(BUILTIN_DEFAULTS))
    inline = dict(reg.get("indexes") or {})
    dropins, owners, ambiguous = {}, {}, set()
    if registry_dir.is_dir():
        for f in sorted(registry_dir.glob("*.yaml")):
            try:
                part = yaml.safe_load(f.read_text()) or {}
            except yaml.YAMLError as e:
                print("registry.d/%s does not parse, skipped: %s" % (f.name, e), file=sys.stderr)
                continue
            for name, entry in (part.get("indexes") or {}).items():
                if name in dropins:
                    ambiguous.add(name)
                    print("index %r is defined in both registry.d/%s and registry.d/%s; skipped"
                          % (name, owners[name], f.name), file=sys.stderr)
                    continue
                dropins[name], owners[name] = entry, f.name
    for name in sorted(set(inline) & set(dropins)):
        print("index %r is in registry.yaml and registry.d/%s; using registry.d (remove the "
              "inline copy)" % (name, owners[name]), file=sys.stderr)
    merged = {**inline, **dropins}
    for name in ambiguous:
        merged.pop(name, None)
    # An entry with a name no index may have is never acted on, but it stays in
    # reg["invalid"]: it still names an owner, a group and a name that ownership, the trust
    # guard and the duplicate checks must see.
    invalid = {}
    for name in sorted(merged, key=str):
        why = index_name_problem(name)
        if why:
            print("%s; that index is skipped" % why, file=sys.stderr)
            invalid[name] = merged.pop(name)
    reg["indexes"], reg["invalid"] = merged, invalid
    return reg

INDEX_NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]*")
# Names of what fleetwatch keeps beside the index folders: the registry and logs under the
# roots, and its own files when a root is set to the config or data folder itself. An index
# of one of these names would have that file or folder as its own, and `migrate --force`
# replaces an index's own folder.
RESERVED_INDEX_NAMES = frozenset({
    "registry.yaml", "registry.d", "logs", "indexes", "settings.toml", "groups.toml",
    "state.json", "prune.toml", "parked.json", "resume-cache.json", "probes.yaml",
    "search_config.yaml"})


def index_name_problem(name):
    """Why `name` cannot name an index, or None. An index name becomes a folder under the
    config and data roots and a registry.d file name, so it is a single path component:
    lowercase letters, digits, '.', '-' and '_', starting with a letter or digit, never '..',
    and never one of RESERVED_INDEX_NAMES."""
    name = str(name)
    if not INDEX_NAME_RE.fullmatch(name) or ".." in name:
        return ("index name %r is not valid: use lowercase letters, digits, '.', '-' and '_', "
                "starting with a letter or digit, without '..'" % name)
    if name in RESERVED_INDEX_NAMES:
        return ("index name %r is not valid: it is reserved for fleetwatch's own files beside "
                "the index folders" % name)
    return None


def now_iso():
    return datetime.now(PARSE_RULES.tz).isoformat(timespec="seconds")


# A refresh run holds its run lock for its whole life, and the kernel frees that lock only when
# the run ends, so a build that never returns would stop every later scheduled run. Each build
# command is therefore bounded; on timeout its whole process group is killed, so a grandchild
# (the engine build a refresh command starts) cannot keep the index's writer lock either.
# BUILD_TIMEOUT_S is the longest a build may go without reporting progress (build_progress), so a
# slow build that advances finishes; a command that never reports gets that long in total.
# BUILD_CEILING_S ends a build that would advance forever.
BUILD_TIMEOUT_S = 1800
BUILD_CEILING_S = 4 * 3600
# How often a running build's progress is read.
PROGRESS_POLL_S = 1.0


class BuildTimedOut(RuntimeError):
    """A build command was stopped for taking too long, so the same command may succeed later."""


def _kill_group(proc):
    try:
        os.killpg(proc.pid, 9)
    except ProcessLookupError:
        pass
    proc.communicate()


def run_bounded(argv, cwd, timeout=None, env=None, progress=None, beat=lambda: None):
    """subprocess.run(argv, capture_output=True, text=True) in its own session, killed with its
    whole process group after `timeout` seconds (BUILD_TIMEOUT_S by default) without progress.
    `progress` is the file the command reports its progress to; `beat` is called when it has
    grown, and BUILD_CEILING_S then bounds the whole run. Without a report the limit is the
    command's total time. A timeout raises BuildTimedOut naming the command, which fails that
    index only."""
    timeout = BUILD_TIMEOUT_S if timeout is None else timeout
    proc = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, start_new_session=True, env=env)
    started = time.monotonic()
    stop = started + timeout
    seen = 0
    try:
        while True:
            try:
                out, err = proc.communicate(
                    timeout=min(PROGRESS_POLL_S, max(stop - time.monotonic(), 0)))
                break
            except subprocess.TimeoutExpired:
                now = time.monotonic()
            advances = build_progress.advances(progress) if progress else 0
            if advances > seen:
                seen = advances
                stop = min(now + timeout, started + BUILD_CEILING_S)
                beat()
            if now >= stop:
                why = ("%ds" % BUILD_CEILING_S if now >= started + BUILD_CEILING_S
                       else "%ds without progress" % timeout if seen else "%ds" % timeout)
                raise BuildTimedOut("timed out after %s: %s" % (why, " ".join(str(a) for a in argv[1:])))
    except BaseException:
        # A timeout, Ctrl-C, or launchd stopping the job: the build runs in its own session, so it
        # would otherwise keep running, and keep holding the index's writer lock, after this run ends.
        _kill_group(proc)
        raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


LOCK_PID_FILE = "pid"


def pid_alive(pid):
    """Whether process `pid` exists (one owned by another user counts as alive)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def lock_holder(path):
    """The process ID a refresh lock folder records, or None when it records none (a lock taken
    by an earlier release, or one whose holder has not written it yet)."""
    try:
        pid = int((Path(path) / LOCK_PID_FILE).read_text().strip())
    except (OSError, ValueError):
        return None
    return pid if pid > 0 else None


class Lock:
    """An index's refresh lock: the folder state/refresh.lock.d, made with an atomic mkdir, holding
    the holder's process ID. A lock whose recorded holder is gone (a SIGKILLed refresh) is broken
    at once; one with no recorded holder is broken once it is LOCK_STALE_S old. A live PID
    protects its lock regardless of age."""

    def __init__(self, state):
        self.path = state / "refresh.lock.d"
        self.held = False

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not (self._take() or (self._break_stale() and self._take())):
            return None
        self.held = True
        return self

    def _take(self):
        try:
            self.path.mkdir()
        except FileExistsError:
            return False
        try:
            (self.path / LOCK_PID_FILE).write_text("%d\n" % os.getpid())
        except OSError:
            shutil.rmtree(self.path, ignore_errors=True)
            raise
        return True

    def _stale(self):
        holder = lock_holder(self.path)
        if holder is not None:
            return not pid_alive(holder)
        try:
            return time.time() - self.path.stat().st_mtime > LOCK_STALE_S
        except FileNotFoundError:
            return None

    def _break_stale(self):
        """Serialize stale removal and check the current holder again before removing it."""
        if self._stale() is False:
            return False
        guard = self.path.with_name(self.path.name + ".break")
        try:
            fd = os.open(guard, os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        except OSError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            stale = self._stale()
            if stale is not True:
                return stale is None
            shutil.rmtree(self.path, ignore_errors=True)
            return not self.path.exists()
        finally:
            os.close(fd)

    def touch(self):
        """Refresh the lock's age for readers that show how recently a run made progress."""
        if self.held:
            try:
                os.utime(self.path)
            except OSError:
                pass

    def __exit__(self, *exc):
        if self.held and lock_holder(self.path) in (os.getpid(), None):
            shutil.rmtree(self.path, ignore_errors=True)


def build_env(afresh):
    """The environment of a build command; `afresh` makes it embed every window again."""
    from fleetwatch.search.engine import EMBED_AFRESH_ENV
    return dict(os.environ, **({EMBED_AFRESH_ENV: "1"} if afresh else {}))


class Index:
    # Set by refresh() for the build it ends with: a build outside a refresh reuses vectors and
    # has no lock to keep fresh.
    embed_afresh = False
    beat = staticmethod(lambda: None)

    def __init__(self, name, entry, defaults):
        self.name, self.entry, self.defaults = name, entry, defaults
        self.dir = ROOT / name              # data: corpus, index, state
        self.cdir = CONFIG_ROOT / name      # config: tags, probes, allowlist, scripts
        self.state = self.dir / "state"
        if SETTINGS_ERROR is not None:
            raise ValueError("settings: %s" % SETTINGS_ERROR)
        # The packs load again for every index, so a pack file removed or broken since import
        # stops this index instead of scrubbing without it.
        self.scanner = Scanner(CONFIG_ROOT / entry["privacy"]["allowlist"],
                               CONFIG_ROOT / entry["privacy"]["denylist"]
                               if entry["privacy"].get("denylist") else None,
                               RuleSet(SETTINGS.rule_packs))
        check_protected(name, entry.get("group"), self.scanner, doc_options=entry.get("doc_options"),
                        docs=entry.get("docs"))
        self.tc = session_tagger.TagConfig(yaml.safe_load((CONFIG_ROOT / entry["tags"]).read_text()),
                                           SETTINGS.default_guidance,
                                           source_name(entry.get("transcripts") or {}))
        self.index_file = self.dir / "index" / ("%s.sqlite" % name)

    # ------------------------------------------------------------------ pieces

    def docs_specs(self):
        return self.entry.get("docs") or []

    def current_docs_specs(self):
        """The docs entries as the registry holds them now (current_entry), checked against the
        protected-group rules like the entry this Index started from; the entry's own when the
        registry no longer defines the index."""
        now = current_entry({"indexes": {self.name: self.entry}}, self.name) or self.entry
        docs = now.get("docs") or []
        if docs != self.docs_specs():
            check_protected(self.name, self.entry.get("group"), self.scanner,
                            doc_options=self.entry.get("doc_options"), docs=docs)
        return docs

    def doc_options(self):
        """The index's doc_options over the column denylist the settings compose."""
        return dict(dict(column_denylist=COLUMN_DENYLIST), **(self.entry.get("doc_options") or {}))

    def transcripts(self, plan=None, **kw):
        t = self.entry.get("transcripts")
        if t:
            opts = session_parse.parse_opts(t)
            self.state.mkdir(parents=True, exist_ok=True)
            (self.state / "parse_options.json").write_text(json.dumps(opts, sort_keys=True))
            records, skipped, st = session_parse.load_transcripts(
                project_dirs(t), self.state, self.scanner,
                sessions=t.get("sessions", "all"),
                exclude_automated=t.get("exclude_automated", True), opts=opts, rules=PARSE_RULES,
                on_missing=t.get("on_missing", "hold"), source=transcript_source(t), **kw)
        else:
            records, skipped = [], {}
            st = dict(sessions=0, new=0, files_reparsed=0, removed=0, held=0, dropped_new=0)
        if self.entry.get("kind") != "plain" and (not t or source_name(t) == "claude"):
            if plan is None and (REGISTRY.exists() or REGISTRY_DIR.is_dir()):
                reg = load_registry()
                if self.name in reg["indexes"]:
                    plan = resolve_routing(reg)
            if plan is not None:
                agent_counts = plan.counts_for(self.name)
                runs_by_provider = plan.runs_for(self.name)
                agents_root = self.state / "agents"
                existing = ({p.name for p in agents_root.iterdir() if p.is_dir()}
                            if agents_root.is_dir() else set())
                routed_opts = dict(session_parse.parse_opts(t), bare_exchange_ids=False)
                on_missing = (t or {}).get("on_missing", "hold")
                sources = agent_sources()
                extra_groups = []
                for provider in sorted(set(runs_by_provider) | existing):
                    src_cls = sources.get(provider)
                    if src_cls is None:
                        continue
                    r_recs, rst = load_routed_runs(
                        runs_by_provider.get(provider, []), provider, src_cls,
                        agents_root / provider, self.scanner, routed_opts, PARSE_RULES,
                        full=kw.get("full", False), triage=kw.get("triage"),
                        on_missing=on_missing, all_present_sids=plan.all_present.get(provider),
                        unreadable_sids=plan.unreadable.get(provider))
                    if r_recs:
                        extra_groups.append(r_recs)
                    for key, value in rst.items():
                        if isinstance(value, dict):
                            counts = st.setdefault(key, {})
                            for item, count in value.items():
                                counts[item] = counts.get(item, 0) + count
                        elif isinstance(value, (int, float)):
                            st[key] = st.get(key, 0) + value
                        elif isinstance(value, list):
                            st.setdefault(key, []).extend(value)
                if extra_groups:
                    records = _merge_session_records([records] + extra_groups)
                st["agent_runs"] = agent_counts
            else:
                st.setdefault("agent_runs", {routing.REASON_LAUNCH: 0, routing.REASON_FOLDER: 0,
                                             routing.REASON_CATCH_ALL: 0})
        return records, skipped, st

    def rules_fingerprint(self):
        """A digest of every privacy rule the corpus is built under: the scanner version (rules,
        rule packs, allowlist, denylist), the parse options (withhold patterns) and the document
        options (column denylist). The build records it beside the database, so a later run can
        tell whether the database was built under the rules this run applies."""
        t = self.entry.get("transcripts")
        parse = session_parse.opts_sig(session_parse.parse_opts(t)) if t else ""
        docs = json.dumps(self.doc_options(), sort_keys=True, default=str)
        return hashlib.sha1(("%s|%s|%s" % (self.scanner.version, parse, docs)).encode()
                            ).hexdigest()[:16]

    def build_rules_file(self):
        return self.state / "build-rules.json"

    def built_under_other_rules(self):
        """True when the database exists and was not built under this run's privacy rules."""
        if not self.index_file.exists():
            return False
        identity = self.published_build()
        if identity:
            return identity["fingerprint"] != self.rules_fingerprint()
        try:
            return json.loads(self.build_rules_file().read_text()).get("fingerprint") \
                != self.rules_fingerprint()
        except (OSError, ValueError, AttributeError):
            return True

    def build_marker(self):
        """Present from just before any corpus write until the matching engine build succeeds:
        a crash or failed build leaves it, so search warns or refuses stale data and the next
        refresh rebuilds even when the corpus has not changed since."""
        return self.state / "build-pending"

    @staticmethod
    def marker_says(marker, key):
        """Whether the pending build's marker sets `key` (additive_only or embed_afresh)."""
        try:
            return bool(json.loads(marker.read_text()).get(key))
        except (OSError, ValueError, AttributeError):
            return False

    def write_build_marker(self, identity, additive_only=False):
        """Write state/build-pending atomically so a crash never leaves a half-written file."""
        self.state.mkdir(parents=True, exist_ok=True)
        marker = self.build_marker()
        doc = dict(identity, started=now_iso(), writer_pid=os.getpid())
        if additive_only:
            doc["additive_only"] = True
        if self.embed_afresh:
            doc["embed_afresh"] = True
        tmp = marker.with_name(marker.name + ".tmp")
        tmp.write_text(json.dumps(doc) + "\n")
        os.replace(tmp, marker)

    @staticmethod
    def build_identity(data):
        if isinstance(data, dict) and all(isinstance(data.get(k), str) and data[k]
                                         for k in ("build_id", "fingerprint")):
            return {k: data[k] for k in ("build_id", "fingerprint")}
        return None

    def published_build(self):
        """Read the refresh identity from the same SQLite file as the published corpus."""
        try:
            uri = self.index_file.absolute().as_uri() + "?mode=ro"
            with contextlib.closing(sqlite3.connect(uri, uri=True)) as con:
                row = con.execute("SELECT value FROM meta WHERE key = 'refresh_build'").fetchone()
            return self.build_identity(json.loads(row[0])) if row else None
        except (sqlite3.Error, ValueError):
            return None

    def finish_build(self, marker, identity):
        self.build_rules_file().write_text(json.dumps({"fingerprint": identity["fingerprint"]}))
        marker.unlink(missing_ok=True)

    def build_if(self, needed, *, additive_only=False, prior_pending=None, pending_identity=None):
        """Build when `needed` or when an earlier build failed. Returns (built, seconds, line,
        retried) and raises what build() raises, leaving the marker for the next run."""
        marker = self.build_marker()
        retried = (marker.exists() and not self.published_since(marker)
                   if prior_pending is None else prior_pending)
        if not (needed or retried):
            return False, 0, "", False
        identity = pending_identity or {
            "build_id": secrets.token_hex(16),
            "fingerprint": self.rules_fingerprint(),
        }
        self.write_build_marker(identity, additive_only=additive_only)
        build_s, line = self.build()
        self.finish_build(marker, identity)
        return True, build_s, line, retried

    def published_since(self, marker):
        """Finish a refresh whose surviving engine published the build named in its marker."""
        try:
            pending = self.build_identity(json.loads(marker.read_text()))
        except (OSError, ValueError):
            return False
        if pending is None or pending != self.published_build():
            return False
        self.check_docs_built()
        self.finish_build(marker, pending)
        return True

    def build(self):
        from fleetwatch.search.engine import REFRESH_BUILD_ENV

        t = time.time()
        wrapper = self.dir / "search.py"
        # The build never runs from the caller's folder: -P keeps it off sys.path for the
        # module form (a script's own folder leads the path instead), and cwd is the index's
        # data folder, so a module file where refresh was started is never imported.
        argv = ([BUILD_PY, str(wrapper), "build"] if wrapper.exists()
                else [BUILD_PY, "-P", "-m", "fleetwatch", "index", "build", self.name])
        marker = self.build_marker()
        identity = self.build_identity(json.loads(marker.read_text())) if marker.exists() else None
        env = build_env(self.embed_afresh)
        if identity:
            env[REFRESH_BUILD_ENV] = json.dumps(identity)
        with tempfile.TemporaryDirectory() as tmp:
            progress = Path(tmp) / "progress"
            progress.touch()
            env[build_progress.PROGRESS_ENV] = str(progress)
            p = run_bounded(argv, self.dir, env=env, progress=progress, beat=self.beat)
        if p.returncode != 0:
            raise RuntimeError("engine build failed: " + p.stderr.strip()[-400:])
        if identity and identity != self.published_build():
            raise RuntimeError("engine build did not publish the pending refresh")
        self.check_docs_built()
        line = next((ln for ln in p.stdout.splitlines() if ln.startswith("Indexed")), "")
        return round(time.time() - t, 1), line

    # A converted document shorter than this is never counted as expected to chunk (an empty
    # note's "(empty)"); a longer one counts only when the engine's own chunker yields a chunk
    # for it, since an outline of bare headings can be long and still hold none.
    DOCS_CHECK_MIN_BYTES = 200

    def docs_chunker_config(self):
        """The resolved engine config the build used for this index, else one with the
        engine's defaults when the registry does not define the index."""
        from fleetwatch import indexes
        from fleetwatch.search import engine
        try:
            loc = indexes.locate(indexes.load_registry(), self.name)
            return engine.resolve_config(dict(indexes.search_config(loc)))
        except Exception:
            return engine.resolve_config({"corpus_root": str(self.dir), "index_path": "index.sqlite"})

    def docs_expected_to_chunk(self, docs):
        """Whether the engine's own chunker yields at least one chunk from a document of
        corpus/docs, so a corpus of documents that legitimately hold none never fails a build."""
        from fleetwatch.search import engine
        files = [f for f in sorted(doc_corpus.converted_files(docs)) if f.stat().st_size >= self.DOCS_CHECK_MIN_BYTES]
        if not files:
            return False
        try:
            cfg = self.docs_chunker_config()
            root_cfg = {"name": "docs", "default_kind": "other"}
            return any(engine.scan_markdown_file(cfg, root_cfg, f, f.relative_to(self.dir))
                       for f in files)
        except Exception:
            return True     # a chunker that cannot be run here: the size rule stands

    def check_docs_built(self):
        """Raise RuntimeError when corpus/docs holds converted documents the engine's chunker
        yields chunks from but the index just built has none from them: a search config whose
        roots leave out the docs corpus would otherwise count every document as changed while
        none is searchable. The database is dropped with the failure, so a failed run never
        leaves a replaced database behind; the next refresh rebuilds it."""
        docs = self.dir / "corpus" / "docs"
        if not docs.is_dir() or not self.index_file.exists():
            return
        try:
            con = sqlite3.connect("file:%s?mode=ro" % self.index_file, uri=True)
            try:
                n = con.execute("SELECT count(*) FROM chunks WHERE path LIKE 'corpus/docs/%'").fetchone()[0]
            finally:
                con.close()
        except sqlite3.Error:
            return      # an index file of another layout; its own build reports its roots
        if not n and self.docs_expected_to_chunk(docs):
            self.index_file.unlink(missing_ok=True)
            raise RuntimeError("the engine build indexed no chunk from corpus/docs although it holds "
                               "converted documents; check `roots` in the index's "
                               "search_overrides.yaml or search_config.yaml")

    def write_report(self, records, skipped, doc_cats, docs_dropped=()):
        cats, per_cat = {}, {}
        for r in records:
            for c, n in (r.get("scan") or {}).items():
                cats[c] = cats.get(c, 0) + n
                per_cat.setdefault(c, []).append(r["id"])
        order = ("secret", "email", "numeric-id", "keyed-id", "person-name", "anon-id-pairing",
                 "private-path-mention")
        out = ["# Privacy scan report", "",
               "Generated %s by session-indexer over %d exchanges (scan version %s)."
               % (time.strftime("%Y-%m-%d %H:%M"), len(records), self.scanner.version),
               "Redacted values are never written here, only the category and the exchange id.",
               "`kept-*` rows count spans left alone by the allowlist `keep` and `keep_patterns` "
               "entries, by the category the span would have been redacted under; a large count "
               "means a keep entry is too broad.", "",
               "| Category | Redactions or flags | Exchanges | Documents |", "|---|---|---|---|"]
        kept_cats = sorted({c for c in list(cats) + list(doc_cats) if c.startswith("kept-")})
        for c in list(order) + kept_cats:
            out.append("| %s | %d | %d | %d |" % (c, cats.get(c, 0), len(per_cat.get(c, [])),
                                                  doc_cats.get(c, 0)))
        out += ["", "Dropped exchanges: %s." % (", ".join(
            "%s" % r["id"] for r in records if r.get("dropped")) or "none")]
        if docs_dropped:
            out.append("Dropped documents (never written to the corpus; reason in "
                       "state/docs-manifest.json): %d." % len(docs_dropped))
        out.append("")
        for c in list(order) + kept_cats:
            ids = per_cat.get(c, [])
            out += ["## %s" % c, ""]
            out += ([", ".join(ids[:400]) + (" ... (%d more)" % (len(ids) - 400) if len(ids) > 400 else "")]
                    if ids else ["None."])
            out.append("")
        out += ["## Sessions not indexed (automated one-shot runs)", "",
                "%d transcript files are CI security reviews, readiness probes or judge calls, "
                "not the session's conversation." % len(skipped), ""]
        (self.dir / "scan-report.md").write_text("\n".join(out) + "\n")

    # ------------------------------------------------------------------- refresh

    def refresh(self, opts, beat=lambda: None, plan=None):
        t0 = time.time()
        private_dirs(ROOT, self.dir)
        self.state.mkdir(parents=True, exist_ok=True)
        marker = self.build_marker()
        prior_pending = marker.exists() and not self.published_since(marker)
        # A --full stopped before its build finished is still owed to the index: the vectors in the
        # database are the ones it was asked to replace.
        self.beat, self.embed_afresh = beat, bool(
            opts.full or prior_pending and self.marker_says(marker, "embed_afresh"))
        prior_stale = prior_pending and not self.marker_says(marker, "additive_only")
        pending_identity = [None]
        pending_unsafe = [prior_stale]

        def mark_pending(changes_existing=False):
            unsafe = bool(changes_existing or prior_stale or rules_changed or st.get("removed")
                          or st.get("dropped_new") or withheld_tags or rescrubbed or orphaned)
            if pending_identity[0] is None or (unsafe and not pending_unsafe[0]):
                pending_unsafe[0] = unsafe
                if pending_identity[0] is None:
                    pending_identity[0] = {
                        "build_id": secrets.token_hex(16),
                        "fingerprint": self.rules_fingerprint(),
                    }
                self.write_build_marker(pending_identity[0], additive_only=not unsafe)

        info = dict(index=self.name, started=now_iso())
        cfgd = self.defaults
        records, skipped, st = self.transcripts(full=opts.full, plan=plan)
        beat()
        t_parse = time.time()
        for r in records:
            r["hash"] = session_tagger.tag_hash(r)
        live = [r for r in records if not r.get("dropped")]
        provider = source_name(self.entry.get("transcripts") or {})
        exchanges_by_provider = Counter(r.get("provider") or provider for r in live)
        tags_path, usage_path = self.state / "tags.jsonl", self.state / "usage.jsonl"
        first_run = not tags_path.exists()
        cache = session_tagger.load_tags(tags_path)
        # A withheld exchange's cached summary and topics describe the text the policy hides,
        # so they are purged whether or not this run tags.
        withheld_tags = [r["id"] for r in records if r.get("withheld") and r["id"] in cache]
        for k in withheld_tags:
            del cache[k]
        rescrubbed = [rec for rec in cache.values() if rec.get("sv") != self.scanner.version]
        for rec in rescrubbed:      # tags written under older scan rules are scrubbed again
            self.scanner.scrub_tag(rec)
            rec["topics"] = session_tagger.normalize_topics(rec.get("topics"))
        tag_stats = dict(attempted=0, tagged=0, failed=0, deferred=0)
        do_tag = cfgd.get("tag", True) and not opts.no_tag and bool(self.entry.get("transcripts") or live)
        if do_tag:
            budget = opts.tag_budget if opts.tag_budget is not None else (
                self.entry.get("first_run_tag_budget", cfgd["tag_budget_per_run"]) if first_run
                else self.entry.get("tag_budget_per_run", cfgd["tag_budget_per_run"]))
            tag_stats = session_tagger.tag_records(live, cache, self.tc, tags_path, usage_path,
                                                   budget, str(self.dir), self.scanner,
                                                   force=opts.retag_all, beat=beat,
                                                   tz=PARSE_RULES.tz, index_name=self.name)
            if tag_stats["tagged"] or first_run or rescrubbed or withheld_tags:
                session_tagger.compact_tags(tags_path, cache)
        elif rescrubbed or withheld_tags:
            session_tagger.compact_tags(tags_path, cache)
        beat()
        t_tag = time.time()

        corpus_session = self.dir / "corpus" / "session"
        rules_changed = self.built_under_other_rules()
        sess_changed = 0
        n_live = len(live)
        # The corpus is compared with the files the live records name, whatever this run parsed:
        # a file no live record backs (a session that left the index, or stored records an
        # earlier run dropped) is `orphaned`, and the rewrite removes it; a live record with no
        # file yet is `unwritten`. The rewrite keeps every live and held session.
        on_disk = set(doc_corpus.converted_files(corpus_session)) if corpus_session.exists() else set()
        paths = [(session_tagger.corpus_file(r, corpus_session, PARSE_RULES), r) for r in live]
        wanted = {p for p, _ in paths}
        orphaned, unwritten = bool(on_disk - wanted), bool(wanted - on_disk)
        replaced = set()
        if prior_pending or st["new"] or st.get("removed") or orphaned or unwritten or tag_stats["tagged"] \
                or rescrubbed or withheld_tags or rules_changed or opts.full or not corpus_session.exists():
            n_live, sess_changed = session_tagger.write_corpus(live, cache, self.tc, corpus_session,
                                                               PARSE_RULES, replaced=replaced,
                                                               before_write=mark_pending,
                                                               force=prior_pending)
        withheld_text = any(r.get("withheld") and p in replaced for p, r in paths)
        beat()
        t_write = time.time()

        docs = dict(changed=[], removed=[], unchanged=0, errors=[], categories={},
                    by_type={}, skipped=[], dropped_columns={})
        # With no docs entries left, the pass still runs when an earlier run filed documents,
        # so the documents of a removed entry leave the index with their reason.
        # The docs entries are read from the registry again here, just before the pass that
        # removes what no entry selects, so an entry added since the run read the registry is
        # converted, never pruned.
        specs = self.current_docs_specs()
        if specs or (self.state / "docs-manifest.json").exists():
            docs = doc_corpus.convert_docs(specs, self.dir / "corpus" / "docs",
                                           self.state / "docs-manifest.json", self.scanner,
                                           full=opts.full, check_files=prior_pending,
                                           opts=self.doc_options(), root=self.dir,
                                           missing_hold_s=SETTINGS.docs_missing_hold_hours * 3600,
                                           before_write=mark_pending)
        beat()
        t_docs = time.time()
        if st["new"] or st.get("removed") or docs["changed"] or docs["removed"] or docs.get("dropped"):
            self.write_report(live, skipped, docs["categories"], docs.get("dropped", ()))

        changed = sess_changed + len(docs["changed"]) + len(docs["removed"])
        beat()
        # Read from the folder: a document that is skipped every run counts as unchanged too.
        has_corpus = any(doc_corpus.converted_files(self.dir / "corpus"))
        unsafe_old_db = bool(
            st.get("removed") or withheld_text or withheld_tags or rescrubbed or orphaned
            or docs["removed"] or rules_changed or st.get("dropped_new") or docs.get("dropped")
            or docs.get("other_rules")
            # The unfinished run may be the one that dropped it, so the old index may hold it.
            or prior_stale and docs.get("still_dropped")
        )
        if has_corpus:
            try:
                built, build_s, idx_line, retried = self.build_if(
                    changed or opts.build or opts.full or rules_changed or not self.index_file.exists(),
                    additive_only=not unsafe_old_db and not pending_unsafe[0],
                    prior_pending=prior_pending,
                    pending_identity=pending_identity[0],
                )
            except BaseException:
                # The old index still holds what this run removed or scrubbed: a session that
                # left, a corpus file no live record backs, withheld or rescrubbed records, an
                # exchange the scan dropped (one that grew can be dropped for text its indexed
                # part already held), a never-index, deleted or dropped document. A failed or
                # interrupted rebuild, such as one whose remaining corpus yields no chunks, must
                # not leave that searchable, so after a removal the old index goes and the next
                # refresh rebuilds it (the build-pending marker stays). The same goes when the
                # privacy rules changed since the database was built: it holds text the new
                # rules redact. A run that only added exchanges, grew one, or added or updated
                # documents under the same rules keeps the old index: it is older than the
                # corpus, never wider, and the next refresh rebuilds it.
                if unsafe_old_db:
                    self.index_file.unlink(missing_ok=True)
                raise
        else:
            if self.index_file.exists():
                self.index_file.unlink()
            marker.unlink(missing_ok=True)
            built, build_s, idx_line, retried = False, 0, "", False
        info.update(
            finished=now_iso(), wall_s=round(time.time() - t0, 1),
            parse_s=round(t_parse - t0, 1), tag_s=round(t_tag - t_parse, 1),
            write_s=round(t_write - t_tag, 1), docs_s=round(t_docs - t_write, 1),
            build_s=build_s, built=built, index_line=idx_line, build_retried=retried,
            sessions=st["sessions"], new_exchanges=st["new"], exchanges=n_live,
            exchanges_by_provider=dict(exchanges_by_provider),
            **{k: st[k] for k in ("files_read", "files_failed", "files_vanished", "lines_skipped",
                                  "zst_skipped", "conversations_read", "conversations_skipped",
                                  "conversations_vanished", "steps_skipped", "unknown_steps")
               if k in st},
            sessions_removed=st.get("removed", 0), sessions_held=st.get("held", 0),
            agent_runs=st.get("agent_runs", {routing.REASON_LAUNCH: 0, routing.REASON_FOLDER: 0,
                                             routing.REASON_CATCH_ALL: 0}),
            corpus_files_changed=sess_changed, tags=tag_stats, tags_cached=len(cache),
            docs_changed=len(docs["changed"]), docs_removed=len(docs["removed"]),
            docs_unchanged=docs["unchanged"], docs_held=docs.get("held", 0), doc_errors=docs["errors"],
            doc_removed_reasons=docs.get("removed_reasons", {}),
            doc_entries=docs.get("entries", {}),
            doc_converted_by_type=docs["by_type"],
            doc_skipped=[list(x) for x in docs["skipped"]],
            doc_never_index=docs.get("never_index", 0),
            doc_columns_dropped=docs["dropped_columns"],
            doc_recalculated=docs.get("recalculated", 0),
            doc_recalc_failed=docs.get("recalc_failed", 0), ok=True)
        (self.state / "last_run.json").write_text(json.dumps(info, indent=1))
        return info

    def forget(self, sid):
        """Remove one session from this index: its stored records and cursor, its tag
        records, its automated-run note, and every corpus file whose header names it; then
        rebuild. Returns counts only."""
        marker = self.build_marker()
        prior_pending = marker.exists() and not self.published_since(marker)
        if prior_pending:
            raise UnfinishedRefresh("unfinished refresh; run fleetwatch index refresh %s first" % self.name)
        sess = self.state / "sessions"
        sess_dirs = [sess]
        agents_root = self.state / "agents"
        if agents_root.is_dir():
            sess_dirs += [p / "sessions" for p in sorted(agents_root.iterdir()) if (p / "sessions").is_dir()]
        ids = set()
        stored = 0
        for sd in sess_dirs:
            sp = sd / (sid + ".jsonl")
            if sp.exists():
                ids.update(r["id"] for r in session_parse.read_records(sp))
            for f in (sp, sd / (sid + ".cursor.json")):
                if f.exists():
                    f.unlink()
                    stored += 1
        skip_path = self.state / "skipped-sessions.json"
        if skip_path.exists():
            skipped = json.loads(skip_path.read_text())
            if skipped.pop(sid, None) is not None:
                skip_path.write_text(json.dumps(skipped, indent=1))
        tags_path = self.state / "tags.jsonl"
        cache = session_tagger.load_tags(tags_path)
        gone = [k for k in cache if k in ids]
        for k in gone:
            del cache[k]
        n_tags = len(gone)
        if n_tags:
            session_tagger.compact_tags(tags_path, cache)
        # Exchange ids may be bare (EX-0001) and shared across sessions, so a file is matched
        # by the Session: line its header carries, not by its name.
        header = re.compile(r"(?m)^Session: %s$" % re.escape(sid))
        n_files = 0
        pending_identity = [None]

        def mark_pending(changes_existing=False):
            if pending_identity[0] is None:
                pending_identity[0] = {
                    "build_id": secrets.token_hex(16),
                    "fingerprint": self.rules_fingerprint(),
                }
                self.write_build_marker(pending_identity[0], additive_only=False)

        corpus = self.dir / "corpus" / "session"
        for f in sorted(doc_corpus.converted_files(corpus)) if corpus.exists() else []:
            if header.search(f.read_text().partition("\n\n## ")[0]):
                mark_pending()
                f.unlink()
                n_files += 1
        if not any(doc_corpus.converted_files(self.dir / "corpus")):
            self.index_file.unlink(missing_ok=True)
            marker.unlink(missing_ok=True)
            built, build_s = False, 0
        else:
            built, build_s, _line, _retried = self.build_if(
                bool(n_files or ids), additive_only=False,
                prior_pending=prior_pending, pending_identity=pending_identity[0])
        return dict(index=self.name, session=sid, stored_files=stored, exchanges=len(ids),
                    corpus_files=n_files, tags=n_tags, built=built, build_s=build_s)

    def index_now(self, path, opts):
        t0 = time.time()
        marker = self.build_marker()
        prior_pending = marker.exists() and not self.published_since(marker)
        if prior_pending:
            raise UnfinishedRefresh("unfinished refresh; run fleetwatch index refresh %s first" % self.name)
        pending_identity = [None]
        pending_unsafe = [False]

        def mark_pending(changes_existing=False):
            unsafe = changes_existing or self.built_under_other_rules()
            if pending_identity[0] is None or (unsafe and not pending_unsafe[0]):
                pending_unsafe[0] = unsafe
                if pending_identity[0] is None:
                    pending_identity[0] = {
                        "build_id": secrets.token_hex(16),
                        "fingerprint": self.rules_fingerprint(),
                    }
                self.write_build_marker(pending_identity[0], additive_only=not unsafe)

        docs = doc_corpus.convert_docs(self.docs_specs(), self.dir / "corpus" / "docs",
                                       self.state / "docs-manifest.json", self.scanner, only=path,
                                       opts=self.doc_options(), root=self.dir,
                                       before_write=mark_pending)
        unsafe = bool(docs["removed"] or docs.get("dropped"))
        built, build_s, _line, _retried = self.build_if(
            bool(docs["changed"] or docs["removed"]),
            additive_only=not unsafe and not pending_unsafe[0],
            prior_pending=prior_pending, pending_identity=pending_identity[0])
        return dict(index=self.name, path=path, reconverted=docs["changed"],
                    unchanged=docs["unchanged"], errors=docs["errors"], built=built,
                    build_s=build_s, wall_s=round(time.time() - t0, 1))


class UnknownIndex(KeyError):
    def __str__(self):
        return self.args[0]


def selected(reg, name):
    idxs = reg["indexes"]
    if name and name not in idxs:
        raise UnknownIndex("no index %r in registry (have: %s)" % (name, ", ".join(idxs)))
    return [name] if name else list(idxs)


# A plain index has no transcripts, tagging or scrub: it is a hand-maintained
# document index (a methodology library, a knowledge base) with its own
# rebuild commands. The refresher runs those commands, in order, only when a
# source file is newer than the index file, and records the run like any other.
# Its scripts locate the corpus beside themselves, so the whole index (scripts,
# search_config.yaml, probes, corpus/, index/, state/) is one folder in the data home.
PYTHON_TOKEN = "{python}"


def plain_dir(name):
    """The folder of plain index `name`: ROOT/<name>. A plain index whose search_config.yaml
    is only in the config home (config and data split like a session index) is found there."""
    d, split = ROOT / name, CONFIG_ROOT / name
    if not (d / "search_config.yaml").exists() and (split / "search_config.yaml").exists():
        return split
    return d


def plain_argv(cmd):
    """One refresh command as run: the {python} token becomes the running interpreter, so
    the commands follow whichever venv runs the refresher; other arguments get ~ expanded."""
    return [sys.executable if a == PYTHON_TOKEN else os.path.expanduser(str(a)) for a in cmd]


def plain_source_files(entry):
    """Every file a plain index's sources name: a path, a glob (** allowed), or a
    directory walked recursively, skipping hidden entries and `skip_dirs`."""
    skip = set(entry.get("skip_dirs", []))
    state_root = Path(fleetwatch_settings.state_dir()).resolve()
    for pattern in entry["sources"]:
        for m in globmod.glob(os.path.expanduser(pattern), recursive=True):
            m = Path(m)
            if m.is_file():
                if not m.resolve().is_relative_to(state_root):
                    yield m
            elif m.is_dir():
                for dirpath, dirnames, filenames in os.walk(m):
                    dirnames[:] = [d for d in dirnames if not d.startswith(".") and d not in skip]
                    for f in filenames:
                        if not f.startswith(".") and not (Path(dirpath) / f).resolve().is_relative_to(state_root):
                            yield Path(dirpath) / f


def run_plain(name, entry, opts):
    state = ROOT / name / "state"
    state.mkdir(parents=True, exist_ok=True)
    with Lock(state) as lock:
        if lock is None:
            print("[%s] refresh already running; skipped" % name)
            return SKIPPED
        return _run_plain_locked(name, entry, opts, state, lock)


def _run_plain_locked(name, entry, opts, state, lock):
    index_file = Path(os.path.expanduser(entry["index_file"]))
    built_at = index_file.stat().st_mtime if index_file.exists() else 0
    newer = []
    for p in plain_source_files(entry):
        try:
            if p.stat().st_mtime > built_at:
                newer.append(p.name)
        except OSError:
            continue
    t0 = time.time()
    if not newer and not opts.build and not opts.full:
        print("[%s] plain: sources checked, none newer than the index; build skipped" % name)
        info = dict(index=name, kind="plain", finished=now_iso(), ok=True, built=False,
                    changed=[], wall_s=0.0)
    else:
        for cmd in entry["refresh"]:
            lock.touch()
            argv = plain_argv(cmd)
            # A command that times out or cannot start is recorded like one that exits nonzero:
            # doctor, the board and the streak alert read only last_run.json.
            try:
                r = run_bounded(argv, plain_dir(name), env=build_env(opts.full))
            except (RuntimeError, OSError) as e:
                (state / "last_error.log").write_text(
                    "%s\n%s\n%s: %s\n" % (now_iso(), " ".join(argv), type(e).__name__, e))
                (state / "last_run.json").write_text(json.dumps(dict(
                    index=name, kind="plain", finished=now_iso(), ok=False, error=str(e),
                    timed_out=isinstance(e, BuildTimedOut)), indent=1))
                print("[%s] FAILED: %s (detail in %s)" % (name, e, state / "last_error.log"))
                return False
            if r.returncode != 0:
                (state / "last_error.log").write_text(
                    "%s\n%s\nexit %d\n%s\n%s" % (now_iso(), " ".join(argv), r.returncode,
                                                 r.stdout[-4000:], r.stderr[-4000:]))
                (state / "last_run.json").write_text(json.dumps(dict(
                    index=name, kind="plain", finished=now_iso(), ok=False,
                    error="exit %d from %s" % (r.returncode, " ".join(argv[1:]))), indent=1))
                print("[%s] FAILED: %s exited %d (detail in %s)"
                      % (name, " ".join(argv[1:]), r.returncode, state / "last_error.log"))
                return False
        info = dict(index=name, kind="plain", finished=now_iso(), ok=True, built=True,
                    changed=sorted(set(newer)), wall_s=round(time.time() - t0, 1))
        print("[%s] plain: rebuilt in %.1fs; %d source(s) newer than the index: %s"
              % (name, info["wall_s"], len(info["changed"]), ", ".join(info["changed"][:8])))
    (state / "last_run.json").write_text(json.dumps(info, indent=1))
    return True


def print_docs_detail(name, info):
    """The docs lines of a run summary. Files the never-index rule skips are counted, never
    named."""
    if info.get("doc_converted_by_type") or info.get("doc_skipped") or info.get("doc_errors"):
        print("[%s] docs converted by type %s; %d skipped, %d failed, %d columns dropped"
              % (name, json.dumps(info.get("doc_converted_by_type", {}), sort_keys=True),
                 len(info.get("doc_skipped", [])), len(info.get("doc_errors", [])),
                 sum((info.get("doc_columns_dropped") or {}).values())))
        for fn, why in info.get("doc_skipped", []):
            print("[%s]   skipped %s (%s)" % (name, fn, why))
    if info.get("doc_never_index"):
        n = info["doc_never_index"]
        print("[%s] skipped %d file%s by the never-index rule (folder or file name)"
              % (name, n, "" if n == 1 else "s"))
    for why, n in sorted((info.get("doc_removed_reasons") or {}).items()):
        print("[%s] removed %d doc%s: %s" % (name, n, "" if n == 1 else "s", why))


def local_time(epoch):
    """An epoch time as YYYY-MM-DD HH:MM in the settings' zone."""
    return datetime.fromtimestamp(epoch, PARSE_RULES.tz).strftime("%Y-%m-%d %H:%M")


def missing_text(path, st):
    """A warning line's text for a docs entry whose folder is missing, from its run counts: how
    many documents are held and until when, or that they were removed."""
    if st.get("remove_after"):
        n = st.get("held", 0)
        return ("the folder %s is missing (since %s); its %d document%s stay in the index until %s "
                "and are removed if it is still missing then"
                % (path, local_time(st.get("missing_since") or 0), n, "" if n == 1 else "s",
                   local_time(st["remove_after"])))
    return "the folder %s is missing; its documents are not in the index" % path


def docs_entry_warnings(entry, info):
    """Warning lines about an index's docs entries from a run's per-entry counts: an allowed
    name that waives nothing, and a docs folder that is missing. Files in subfolders no include
    glob reaches are counted only by `index docs list` and `index docs add` (doc_corpus.uncovered
    walks the whole folder, which a refresh never does)."""
    out = []
    stats = info.get("doc_entries") or {}
    for d in entry.get("docs") or []:
        if not isinstance(d, dict) or not d.get("path"):
            continue
        st = stats.get(doc_corpus.entry_key(d["path"])) or {}
        label = d.get("label") or Path(os.path.expanduser(str(d["path"]))).name
        for n in doc_corpus.ignored_allow_names(d):
            out.append("docs %s: allowed name %s ignored: it was not approved by the owner at a "
                       "terminal, so the never-index rule still applies to it" % (label, n))
        if st.get("missing"):
            out.append("docs %s: %s" % (label, missing_text(d["path"], st)))
    return out


def run_one(reg, name, opts, plan=None):
    if plan is None:
        plan = getattr(opts, "routing_plan", None)
    request = ROOT / name / "state" / "refresh_requested"
    requested_at = request.stat().st_mtime_ns if request.exists() else None
    if reg["indexes"][name].get("kind") == "plain":
        try:
            plain_opts = argparse.Namespace(**vars(opts))
            if requested_at is not None:
                plain_opts.build = True
            result = run_plain(name, reg["indexes"][name], plain_opts)
            if result is True and request.exists() and request.stat().st_mtime_ns == requested_at:
                request.unlink()
                _clear_source_refresh_request(name)
            return result
        except Exception as e:
            print("[%s] FAILED: %s: %s" % (name, type(e).__name__, e))
            return False
    try:
        ix = Index(name, reg["indexes"][name], reg["defaults"])
    except Exception as e:        # a bad registry entry fails this index only
        print("[%s] FAILED: %s: %s" % (name, type(e).__name__, e))
        return False
    with Lock(ix.state) as lock:
        if lock is None:
            print("[%s] refresh already running; skipping" % name)
            return SKIPPED
        try:
            info = ix.refresh(opts, lock.touch, plan=plan)
        except Exception as e:
            ix.state.mkdir(parents=True, exist_ok=True)
            (ix.state / "last_error.log").write_text("%s\n%s" % (now_iso(), traceback.format_exc()))
            (ix.state / "last_run.json").write_text(json.dumps(
                dict(index=name, finished=now_iso(), ok=False, error="%s: %s" % (type(e).__name__, e),
                     timed_out=isinstance(e, BuildTimedOut)), indent=1))
            print("[%s] FAILED: %s: %s (traceback in %s)" % (name, type(e).__name__, e,
                                                           ix.state / "last_error.log"))
            return False
    t = info["tags"]
    print("[%s] %d exchanges (%d new) over %d sessions; docs %d changed, %d removed, %d unchanged"
          % (name, info["exchanges"], info["new_exchanges"], info["sessions"],
             info["docs_changed"], info["docs_removed"], info["docs_unchanged"]))
    ar = info.get("agent_runs") or {}
    if any(ar.values()):
        print("[%s] agent runs: %d by launch, %d by folder, %d by catch-all"
              % (name, ar.get(routing.REASON_LAUNCH, 0), ar.get(routing.REASON_FOLDER, 0),
                 ar.get(routing.REASON_CATCH_ALL, 0)))
    if info.get("sessions_removed") or info.get("sessions_held"):
        print("[%s] sessions without a transcript: %d held from stored records, %d removed "
              "from the index" % (name, info.get("sessions_held", 0), info.get("sessions_removed", 0)))
    print_docs_detail(name, info)
    for line in docs_entry_warnings(reg["indexes"][name], info):
        print("[%s] warning: %s" % (name, line))
    print("[%s] tags: %d attempted, %d tagged, %d failed, %d deferred (%d cached)"
          % (name, t["attempted"], t["tagged"], t["failed"], t["deferred"], info["tags_cached"]))
    if t.get("usage"):
        u = t["usage"]
        print("[%s] tag usage: %d calls, input %d + cache-read %d + cache-creation %d, output %d, $%.4f"
              % (name, t["calls"], u["input_tokens"], u["cache_read_tokens"],
                 u["cache_creation_tokens"], u["output_tokens"], u["cost_usd"]))
    if "files_read" in info:
        print("[%s] codex rollouts read: %d plain, %d compressed; %d unreadable, %d moved during "
              "the run; %d malformed lines skipped"
              % (name, info["files_read"]["plain"], info["files_read"]["zst"],
                 len(info["files_failed"]), len(info["files_vanished"]), info["lines_skipped"]))
        if info.get("zst_skipped"):
            print("[%s] codex: %d compressed rollouts skipped because zstd is not installed; "
                  "install it (macOS: brew install zstd) and refresh again"
                  % (name, info["zst_skipped"]))
    if "conversations_read" in info:
        skipped = info["conversations_skipped"]
        reasons = {}
        for _, why in skipped:
            reasons[why] = reasons.get(why, 0) + 1
        print("[%s] antigravity conversations read: %d; %d skipped%s; %d deleted during the run; "
              "%d malformed steps skipped"
              % (name, info["conversations_read"], len(skipped),
                 " (%s)" % ", ".join("%s %d" % kv for kv in sorted(reasons.items()))
                 if reasons else "", len(info["conversations_vanished"]), info["steps_skipped"]))
        for fn, why in skipped:
            print("[%s]   skipped %s (%s)" % (name, fn, why))
        if info.get("unknown_steps"):
            print("[%s] antigravity step types not in the mapping for agy %s, ignored: %s"
                  % (name, antigravity_parse.MAPPED_VERSION,
                     ", ".join("%s x%d" % kv for kv in sorted(info["unknown_steps"].items()))))
    if info.get("build_retried"):
        print("[%s] build: retried, because the previous build failed" % name)
    print("[%s] build: %s; total %ss (parse %ss, tag %ss, write %ss, docs %ss, build %ss)"
          % (name, "ran. " + info["index_line"] if info["built"] else "skipped, no corpus change",
             info["wall_s"], info["parse_s"], info["tag_s"], info["write_s"], info["docs_s"],
             info["build_s"]))
    if requested_at is not None and request.exists() and request.stat().st_mtime_ns == requested_at:
        request.unlink()
        _clear_source_refresh_request(name)
    return True


def _clear_source_refresh_request(name):
    """Clear source flags after the scheduled index refresh consumes its request."""
    from fleetwatch import watches
    for path in Path(watches.state_dir()).glob("*.json"):
        sid = path.stem
        if not watches.SID.fullmatch(sid):
            continue
        with watches.locked(sid):
            doc = watches.load_state(sid)
            changed = False
            for parent in doc["watches"].values():
                if not isinstance(parent, dict) or parent.get("kind") != "source":
                    continue
                for ws in (parent, parent.get("child")):
                    if not isinstance(ws, dict) or name not in (ws.get("refresh_requested") or []):
                        continue
                    remaining = [item for item in ws["refresh_requested"] if item != name]
                    if remaining:
                        ws["refresh_requested"] = remaining
                    else:
                        ws.pop("refresh_requested", None)
                        ws["index_pending"] = False
                    changed = True
            if changed:
                watches.save_state(doc)


# ------------------------------------------------------------------------ commands

def cmd_discover(reg):
    registered = set()
    for e in reg["indexes"].values():
        t = e.get("transcripts")
        if t:
            registered.update(d.resolve() for d in project_dirs(t))
    rows = []
    for d in sorted(PROJECTS.iterdir()):
        if not d.is_dir() or d.resolve() in registered:
            continue
        top = list(d.glob("*.jsonl"))
        if not top:
            continue
        size = sum(f.stat().st_size for f in top)
        newest = max(f.stat().st_mtime for f in top)
        guess = next((g for pat, g in SETTINGS.group_guess if pat in d.name + "-"), "unknown")
        rows.append((size, newest, d.name, guess, len(top)))
    rows.sort(reverse=True)
    print("%d unregistered project folders with transcripts (never indexed; register by hand)\n"
          % len(rows))
    print("%9s  %-10s  %-20s  %5s  %s" % ("MB", "last used", "probable group", "files", "folder"))
    for size, newest, name, guess, n in rows[:40]:
        print("%9.1f  %-10s  %-20s  %5d  %s" % (size / 1e6, datetime.fromtimestamp(newest).strftime("%Y-%m-%d"),
                                              guess, n, name))
    if len(rows) > 40:
        print("... %d smaller folders not shown" % (len(rows) - 40))


def cmd_status(reg, full_reg=None):
    plan, routing_err = None, None
    try:
        plan = resolve_routing(full_reg if full_reg is not None else reg)
    except ValueError as exc:
        routing_err = str(exc)
    for name, e in reg["indexes"].items():
        d = ROOT / name
        lr = d / "state" / "last_run.json"
        print("== %s (group %s)" % (name, e["group"]))
        if (d / "state" / "build-pending").exists():
            print("   build pending: the last engine build did not finish; the next refresh rebuilds")
        is_plain = e.get("kind") == "plain"
        if not lr.exists():
            print("   never run")
            if not is_plain and plan is not None:
                ar = plan.counts_for(name)
                print("   agent runs: %d by launch, %d by folder, %d by catch-all"
                      % (ar[routing.REASON_LAUNCH], ar[routing.REASON_FOLDER], ar[routing.REASON_CATCH_ALL]))
            continue
        j = json.loads(lr.read_text())
        if not j.get("ok"):
            print("   last run FAILED at %s: %s" % (j.get("finished"), j.get("error")))
            continue
        if j.get("kind") == "plain":
            print("   plain index, last check %s, %s" % (
                j["finished"], "rebuilt (%s)" % ", ".join(j["changed"]) if j["built"] else "no change"))
            continue
        fin = datetime.fromisoformat(j["finished"])
        age = (datetime.now(fin.tzinfo) - fin).total_seconds() / 60
        t = j["tags"]
        print("   last run %s (%.0f min ago), %ss, build %s"
              % (j["finished"], age, j["wall_s"], "ran %ss" % j["build_s"] if j["built"] else "skipped"))
        print("   %d exchanges (%d new last run), docs: %d changed / %d removed / %d unchanged"
              % (j["exchanges"], j["new_exchanges"], j["docs_changed"], j["docs_removed"], j["docs_unchanged"]))
        for line in docs_entry_warnings(e, j):
            print("   warning: " + line)
        if isinstance(j.get("exchanges_by_provider"), dict):
            print("   exchanges by provider: " + format_counts(j["exchanges_by_provider"]))
        ar = j.get("agent_runs") if isinstance(j.get("agent_runs"), dict) else (
            plan.counts_for(name) if plan is not None else None)
        if ar is not None:
            print("   agent runs: %d by launch, %d by folder, %d by catch-all"
                  % (ar.get(routing.REASON_LAUNCH, 0), ar.get(routing.REASON_FOLDER, 0),
                     ar.get(routing.REASON_CATCH_ALL, 0)))
        print("   tags last run: %d tagged, %d failed, %d deferred; %d cached"
              % (t["tagged"], t["failed"], t["deferred"], j["tags_cached"]))
        up = d / "state" / "usage.jsonl"
        if up.exists():
            tot, calls, cost = {}, 0, 0.0
            for ln in session_parse.jsonl_lines(up.read_text()):
                u = json.loads(ln)
                calls += u.get("calls", 0)
                cost += u.get("total_cost_usd", 0)
                for m, v in (u.get("modelUsage") or {}).items():
                    a = tot.setdefault(m, dict(input=0, cache_read=0, cache_creation=0, output=0))
                    a["input"] += v.get("inputTokens", 0)
                    a["cache_read"] += v.get("cacheReadInputTokens", 0)
                    a["cache_creation"] += v.get("cacheCreationInputTokens", 0)
                    a["output"] += v.get("outputTokens", 0)
            print("   usage to date: %d calls, $%.2f, %s" % (calls, cost, json.dumps(tot)))
        td = e.get("transcripts")
        if td:
            newest = transcript_source(td).newest_mtime(project_dirs(td))
            lag = newest - fin.timestamp()
            print("   staleness: transcript %s the last run by %.0f min"
                  % ("is newer than" if lag > 0 else "is older than", abs(lag) / 60))
    if routing_err:
        if full_reg is not None and set(reg["indexes"]) != set(full_reg["indexes"]):
            print("agent routing unavailable")
        else:
            print("agent routing error: %s" % routing_err)
    elif plan is not None:
        print("unplaced agent runs: %d" % len(plan.unplaced))


def cmd_triage(reg, name):
    ix = Index(name, reg["indexes"][name], reg["defaults"])
    # Triage prints names found in documents, so it reads only the documents a refresh would
    # index: the rule packs' private_paths apply, and a scanner without rules stops it here.
    private_re = ix.scanner.rules.private_path_re
    tri = {}
    _, _, st = ix.transcripts(triage=tri)
    texts = []
    for spec in ix.docs_specs():
        ctx = doc_corpus.Ctx(ix.doc_options(), ix.state)
        for p, _label, _rel in doc_corpus.discover(spec, ctx.opts, private_path_re=private_re):
            try:
                texts.append([doc_corpus.to_markdown(p, ctx)])
            except Exception:
                pass
    if texts:
        ix.scanner.scan_groups(texts, tri)
    print("%d exchanges scanned over %d sessions; %d docs; name candidates not allowlisted "
          "(count of exchanges or documents):" % (st["new"], st["sessions"], len(texts)))
    for n, c in sorted(tri.items(), key=lambda kv: (-kv[1], kv[0])):
        print("  %5d  %s" % (c, n))


def guard(reg, name, action="read"):
    """Exit 3 unless the calling session may read index `name`. triage prints raw name
    candidates, so it runs the trust guard even when this module is run as a script rather
    than through `fleetwatch index`."""
    from fleetwatch import indexes
    caller = indexes.classify_caller()
    why = indexes.read_refusal(dict(reg, groups=reg.get("groups") or {}),
                               caller, name, SETTINGS.protected_groups)
    if why == indexes.NEEDS_PRESENCE:
        why = indexes.enforced_refusal(reg, caller, name, action, prompt=True)
    if why:
        print(why, file=sys.stderr)
        sys.exit(3)


def owner_refusal(reg, name, action="remove sessions from", prompt=True):
    """Why the calling session may not change index `name` (`action` names the change in the
    refusal), or None. Reading is not enough: only the owner at an interactive terminal or the
    session that owns the index may."""
    from fleetwatch import indexes
    caller = indexes.classify_caller()
    if caller.kind in ("untrusted", "delegated"):
        return ("refused: index %r cannot be changed because the caller was not identified "
                "as a Claude session or the owner (%s)" % (name, caller.sign))
    owner_id = (indexes.all_entries(reg).get(name) or {}).get("owner_session_id")
    # An explicit owner id names the one session that may change the index; a session merely
    # listed in its transcripts.sessions may read it but not change it.
    if caller.kind == "session" and owner_id and str(owner_id) != str(caller.session[1]):
        return ("refused: index %r is not owned by this session; only the session its "
                "owner_session_id names, or the owner at a terminal, may %s it" % (name, action))
    if caller.kind == "owner" or (caller.kind == "session" and
                                   name in indexes.owned_by(reg, *caller.session)):
        group = (indexes.all_entries(reg).get(name) or {}).get("group")
        if indexes.is_enforced(name, group):
            return indexes.enforced_refusal(reg, caller, name, action, prompt=prompt)
        return None
    return ("refused: index %r is not owned by this session; only its owner session, or the "
            "owner at a terminal, may %s it" % (name, action))


def owner_guard(reg, name):
    """Exit 3 unless owner_refusal allows the calling session to change index `name`."""
    why = owner_refusal(reg, name, "forget")
    if why:
        print(why, file=sys.stderr)
        sys.exit(3)


SESSION_ID_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z-]*")


def forget_session(reg, name, sid, force=False):
    """Remove session `sid` from index `name` (Index.forget). Refuses while the session's
    transcript is still in a registered folder, since the next refresh would parse it back,
    unless `force`."""
    entry = reg["indexes"][name]
    t = entry.get("transcripts")
    if not t and name != SETTINGS.catch_all_index:
        sys.exit("[%s] has no transcripts, so there is no session to forget" % name)
    if not SESSION_ID_RE.fullmatch(sid):
        sys.exit("not a session id: %r" % sid)
    present = transcript_source(t).present(project_dirs(t), sid) if t else False
    if not present:
        plan = resolve_routing(reg)
        present = any(sid in ids for ids in plan.all_present.values())
    if present and not force:
        sys.exit("[%s] the transcript of session %s is still in a registered folder, so the next "
                 "refresh would index it again; remove it first, or pass --force" % (name, sid))
    ix = Index(name, entry, reg["defaults"])
    with Lock(ix.state) as lock:
        if lock is None:
            sys.exit("[%s] refresh already running; try again shortly" % name)
        res = ix.forget(sid)
    res["transcript_still_present"] = bool(present)
    return res


PRIVATE_UMASK = 0o077


def private_dirs(*dirs):
    """Index data (scrubbed corpora, the search index, state) is for its owner alone: each
    folder is created, or tightened, to 0700. A folder owned by someone else is left as it is."""
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass


def not_selected_hint(argv, reg=None):
    """For `index-now NAME PATH` refused because no docs entry selects PATH: the command that
    adds it to an index the caller owns (empty for any other command). A file inside a folder the
    index already lists widens that entry with a glob that names the file alone, so the folder's
    other documents stay out; any other file adds its folder."""
    if len(argv) < 3 or argv[0] != "index-now":
        return ""
    path = Path(os.path.abspath(os.path.expanduser(argv[2])))
    if not path.parent.is_dir():
        return ""
    folder, glob = path.parent, "**/*" + (path.suffix or ".md")
    entry = ((reg or {}).get("indexes") or {}).get(argv[1]) or {}
    for d in entry.get("docs") or []:
        try:
            base = Path(os.path.expanduser(str(d["path"]))).resolve()
            rel = path.resolve().relative_to(base)
        except (KeyError, TypeError, ValueError, OSError):
            continue
        folder, glob = Path(os.path.expanduser(str(d["path"]))), globmod.escape(rel.as_posix())
        break
    return ("\nTo index it, the index's owner session adds it:\n"
            "  fleetwatch index docs add %s --docs %s --include %s"
            % (shlex.quote(argv[1]), shlex.quote(str(folder)), shlex.quote(glob)))


@contextlib.contextmanager
def _sigterm_as_exit():
    """Turn SIGTERM into SystemExit so run_bounded kills the build's process group and Lock
    releases before exit. Restores the previous handler on return; no-op off the main thread."""
    sigterm = getattr(signal, "SIGTERM", None)
    if sigterm is None or threading.current_thread() is not threading.main_thread():
        yield
        return

    def _on_sigterm(signum, _frame):
        raise SystemExit(128 + signum)

    prev = signal.signal(sigterm, _on_sigterm)
    try:
        yield
    finally:
        signal.signal(sigterm, prev)


def main(argv=None):
    """CLI entry point. Library failures that today's commands report as a message and exit
    1 (an unknown index name, a path no docs entry selects) are caught here. Everything it
    writes, and every child it starts, gets owner-only modes (PRIVATE_UMASK)."""
    os.umask(PRIVATE_UMASK)
    arm_memory_cap()
    if SETTINGS_ERROR is not None:
        sys.exit("settings: %s" % SETTINGS_ERROR)
    with _sigterm_as_exit():
        try:
            return _main(sys.argv[1:] if argv is None else list(argv))
        except (doc_corpus.NeverIndexed, doc_corpus.Excluded) as e:
            sys.exit(str(e))
        except doc_corpus.NotSelected as e:
            try:
                reg = load_registry()
            except Exception:
                reg = None
            sys.exit(str(e) + not_selected_hint(sys.argv[1:] if argv is None else list(argv), reg))
        except (UnknownIndex, routing.RoutingError, UnfinishedRefresh) as e:
            sys.exit(str(e))


def _main(argv):
    reg = load_registry()
    if argv and argv[0] == "discover":
        return cmd_discover(reg)
    if argv and argv[0] == "status":
        from fleetwatch import indexes
        caller = indexes.classify_caller()
        verdicts = {name: indexes.read_refusal(reg, caller, name, SETTINGS.protected_groups)
                    for name in reg["indexes"]}
        visible = {name: entry for name, entry in reg["indexes"].items()
                   if verdicts[name] in (None, indexes.NEEDS_PRESENCE)}
        needs = sorted(name for name in visible if verdicts[name] == indexes.NEEDS_PRESENCE)
        if needs:
            print("needs presence: %s" % ", ".join(needs))
        return cmd_status(dict(reg, indexes=visible), full_reg=reg)
    if argv and argv[0] == "triage":
        if len(argv) < 2:
            sys.exit("usage: refresh_all.py triage NAME")
        selected(reg, argv[1])
        guard(reg, argv[1], "triage")
        return cmd_triage(reg, argv[1])
    if argv and argv[0] == "forget":
        rest = [a for a in argv[1:] if a != "--force"]
        if len(rest) != 2:
            sys.exit("usage: refresh_all.py forget NAME SESSION_ID [--force]")
        selected(reg, rest[0])
        owner_guard(reg, rest[0])
        print(json.dumps(forget_session(reg, rest[0], rest[1], "--force" in argv), indent=1))
        return
    if argv and argv[0] == "retag":
        if len(argv) < 2:
            sys.exit("usage: refresh_all.py retag NAME [--all]")
        name = argv[1]
        selected(reg, name)
        o = argparse.Namespace(index=name, full=False, no_tag=False, build=True,
                               tag_budget=10 ** 9, retag_all="--all" in argv[2:])
        sys.exit(0 if run_one(reg, name, o) else 1)
    if argv and argv[0] == "index-now":
        if len(argv) < 2:
            sys.exit("usage: refresh_all.py index-now NAME [PATH]")
        name = argv[1]
        selected(reg, name)
        if len(argv) == 2:
            argv = ["--index", name]
        elif reg["indexes"][name].get("kind") == "plain":
            # A plain index has no per-document conversion and no privacy block; its
            # refresh commands rebuild the whole corpus, so PATH only names what changed.
            o = argparse.Namespace(full=False, build=True)
            res = run_plain(name, reg["indexes"][name], o)
            if res == SKIPPED:
                sys.exit("[%s] refresh already running; try again shortly" % name)
            sys.exit(0 if res else 1)
        else:
            ix = Index(name, reg["indexes"][name], reg["defaults"])
            with Lock(ix.state) as lock:
                if lock is None:
                    sys.exit("[%s] refresh already running; try again shortly" % name)
                print(json.dumps(ix.index_now(argv[2], None), indent=1))
            return
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--index")
    ap.add_argument("--full", action="store_true")
    ap.add_argument("--no-tag", action="store_true")
    ap.add_argument("--tag-budget", type=int)
    ap.add_argument("--build", action="store_true")
    opts = ap.parse_args(argv)
    opts.retag_all = False
    names = selected(reg, opts.index)
    from fleetwatch import indexes
    caller = indexes.classify_caller()
    if indexes.is_agent_caller(caller) and any(fleetwatch_settings.is_protected(reg["indexes"][name].get("group"),
                                                        SETTINGS.protected_groups) for name in names):
        sys.exit(3)
    if opts.index:
        return _run_all(reg, names, opts, caller=caller)
    with run_lock() as held:
        if not held:
            return _help_running_run(reg, opts, caller)
        # Routing can write sticky session placements, so it runs under the run lock.
        _run_all(reg, stalest_first(names), opts, caller=caller)


def last_finished(name):
    """When index `name`'s last refresh finished (ok or not), as epoch seconds; 0 when it never
    ran or its record cannot be read."""
    try:
        info = json.loads((ROOT / name / "state" / "last_run.json").read_text())
        return datetime.fromisoformat(str(info["finished"])).timestamp()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return 0.0


def stalest_first(names):
    """`names` in the order a whole-registry run takes them: the index whose last refresh is
    oldest first, one that never ran before any, ties in registry order. A run cut short, or
    one so long that scheduled runs only help it, then still reaches the indexes waiting longest."""
    return sorted(names, key=last_finished)


@contextlib.contextmanager
def run_lock():
    """One whole-registry run at a time: an flock on logs/refresh-run.lock, held for the run's
    lifetime. The kernel drops it when the process exits, however it exits (SIGTERM, the memory
    cap's os._exit, SIGKILL), so it needs no staleness rule and a run of any length keeps it.
    open() makes the descriptor non-inheritable, so a child build never holds it past the run."""
    with _flock("refresh-run.lock") as held:
        yield held


@contextlib.contextmanager
def help_lock():
    """One helping run at a time (_help_running_run): an flock on logs/refresh-help.lock, with
    run_lock's lifetime rules."""
    with _flock("refresh-help.lock") as held:
        yield held


@contextlib.contextmanager
def _flock(name):
    path = ROOT / "logs" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def _resolve_and_log_routing(reg, opts, names=None):
    """Run resolve_routing(reg), store the plan on opts, and log start, per-index, and end lines."""
    print("[routing] started %s" % now_iso(), flush=True)
    r0 = time.monotonic()
    plan = resolve_routing(reg)
    routing_s = round(time.monotonic() - r0, 1)
    opts.routing_plan = plan
    if isinstance(plan, routing.RoutingPlan):
        allowed = set(names) if names is not None else None
        for idx_name in sorted(plan.index_durations):
            if allowed is not None and idx_name not in allowed:
                continue
            n_routed = len(plan.by_index.get(idx_name, ()))
            print("[%s] routing: %d sessions in %.2fs"
                  % (idx_name, n_routed, plan.index_durations[idx_name]), flush=True)
        total_sessions = (sum(len(plan.by_index.get(idx_name, ())) for idx_name in allowed)
                          if allowed is not None else len(plan.placements))
        print("[routing] finished %s: %d sessions in %.1fs (cache hits %d, misses %d, unplaced %d)" % (
            now_iso(), total_sessions, routing_s,
            plan.cache_hits, plan.cache_misses, len(plan.unplaced)), flush=True)
    else:
        print("[routing] finished %s: in %.1fs" % (now_iso(), routing_s), flush=True)
    return routing_s


def read_run_marker():
    """logs/refresh_run.json as a dict, or None when it is missing or unreadable."""
    try:
        doc = json.loads((ROOT / "logs" / "refresh_run.json").read_text())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _marker_left(marker):
    """The index names a running whole-registry run has not reached yet, from its marker; []
    when the marker shows no run under way."""
    if not marker or marker.get("ended") is not None or not isinstance(marker.get("left"), list):
        return []
    return [n for n in marker["left"] if isinstance(n, str)]


def _run_desc(marker, left):
    """"started TIME, N indexes left" for a running run's marker, or None without a start time."""
    try:
        started = datetime.fromtimestamp(float(marker["started"]), PARSE_RULES.tz).isoformat(
            timespec="seconds")
    except (TypeError, KeyError, ValueError, OverflowError, OSError):
        return None
    return "started %s, %d index%s left" % (started, len(left), "" if len(left) == 1 else "es")


def _busy_line(marker, left, helped=False, covered=False):
    """The line a scheduled run prints when it starts nothing: `helped` when another helping run
    holds help_lock, `covered` when every index left was refreshed since the run started."""
    desc = _run_desc(marker, left)
    if desc is None:
        return "a refresh run is already in progress; nothing started"
    why = (", and another run is already refreshing them" if helped
           else ", each refreshed by another run since it started" if covered else "")
    return "a refresh run is already in progress (%s%s); nothing started" % (desc, why)


def _help_running_run(reg, opts, caller=None):
    """A whole-registry run that finds another one holding the run lock. It refreshes the
    indexes that run has not reached, from the end of its queue, so one long run does not leave
    every other index waiting for it; at most one such helper runs at a time (help_lock). Two
    refreshes of one index never overlap: the index's own Lock refuses the second, and each run
    passes over an index the other has reached (the marker's `left` list, refreshed_since)."""
    marker = read_run_marker()
    left = [n for n in _marker_left(marker) if n in reg["indexes"]]
    with help_lock() as free:
        # An index an earlier helping run (or a refresh by hand) refreshed since the running run
        # started is not refreshed again.
        try:
            started = float(marker["started"])
            started_ns = marker.get("started_ns")
            if started_ns is None:
                started_ns = int(started * 10**9)
        except (TypeError, KeyError, ValueError, OverflowError):
            started = started_ns = None
        todo = [n for n in left if started_ns is None or not refreshed_since(n, started_ns)]
        if not todo or not free:
            print(_busy_line(marker, left, helped=bool(left) and not free,
                             covered=bool(left) and free))
            sys.exit(0)
        plan = routing.read_plan(ROOT / ".routing-plan.json", started)
        if plan is None:
            print("a refresh run is already in progress; its routing plan is unavailable; nothing started")
            sys.exit(0)
        opts.routing_plan = plan
        print("a refresh run is already in progress (%s); this run refreshes the indexes it has "
              "not reached, from the end of its queue" % _run_desc(marker, left), flush=True)
        _run_all(reg, list(reversed(todo)), opts, caller=caller, helping=marker)


def protected_groups_now():
    """The protected groups as the settings say now: those this process loaded, and those
    settings.toml names at this moment (it may have changed during a long run)."""
    try:
        fresh = fleetwatch_settings.indexer().protected_groups
    except Exception:
        fresh = frozenset()
    return frozenset(SETTINGS.protected_groups) | frozenset(fresh)


def _run_all(reg, names, opts, caller=None, helping=None):
    """Refresh `names` in order. A whole-registry run (no opts.index) writes the run marker and
    passes over an index another run refreshed since it started; once it has been through every
    index, it tries those that timed out once more, and the two attempts count as one run in the
    failure streak. A helper reuses the main run's plan and takes only indexes the same run's
    marker still lists as not reached."""
    from fleetwatch import indexes
    started_ns, done = time.time_ns(), []
    started = started_ns / 10**9
    mark = not opts.index and not helping
    agent = indexes.is_agent_caller(caller if caller is not None else indexes.classify_caller())
    print("=== run started %s (%d indexes)" % (now_iso(), len(names)), flush=True)
    if mark:
        write_run_marker(started_ns, None, done, left=names)
    routing_s = 0.0
    if not helping:
        try:
            routing_s = _resolve_and_log_routing(reg, opts, names)
            if mark and isinstance(opts.routing_plan, routing.RoutingPlan):
                routing.save_plan(ROOT / ".routing-plan.json", started, opts.routing_plan)
        except BaseException as e:
            if mark:
                write_run_marker(started_ns, time.time(), done, error=str(e) or type(e).__name__)
            raise
    failed, skipped, timed_out = [], [], []

    def attempt(name, second=False):
        """run_one's result for `name`, or SKIPPED when this run must pass over it. A second
        attempt only finishes the build: the first one spent the run's tag budget, and a plain
        index's first commands may already have made its index file newer than its sources."""
        if helping:
            running = read_run_marker()
            if name not in _marker_left(running) or running.get("started") != helping["started"]:
                print("[%s] the running refresh run has reached it; skipped" % name, flush=True)
                return SKIPPED
        if mark and not (getattr(opts, "full", False) or getattr(opts, "build", False)) \
                and refreshed_since(name, started_ns):
            print("[%s] refreshed by another run since this run started; skipped" % name, flush=True)
            return SKIPPED
        entry = current_entry(reg, name)
        if entry is None:
            print("[%s] removed from the registry since this run started; skipped" % name, flush=True)
            return SKIPPED
        # The run was checked against the trust guard when it started; an index moved into a
        # protected group since then is checked again before it is touched.
        if agent and fleetwatch_settings.is_protected(entry.get("group"), protected_groups_now()):
            print("[%s] refused: its group is protected and an agent started this run; skipped"
                  % name, flush=True)
            return SKIPPED
        run_opts = opts
        if second:
            run_opts = argparse.Namespace(**dict(vars(opts), no_tag=True,
                                                 build=getattr(opts, "build", False)
                                                 or entry.get("kind") == "plain"))
        return run_one(dict(reg, indexes=dict(reg["indexes"], **{name: entry})), name, run_opts)

    def still_failed(name):
        """Whether an index whose attempt failed in this run still counts as failed: no other run
        has refreshed it since, and it has not left the registry (one that cannot be read
        removes nothing)."""
        if refreshed_since(name, started_ns):
            return False
        try:
            return current_entry(reg, name) is not None
        except Exception:
            return True

    def settle(name, res):
        """Count the final result of `name` in this run."""
        if res == SKIPPED:
            skipped.append(name)
        elif res:
            record_streak(name, None)
            if refreshed_since(name, started_ns):
                done.append(name)
        else:
            failed.append(name)
            record_streak(name, last_error(name))

    closed = False
    error = None
    try:
        if mark:
            write_run_marker(started_ns, None, done, routing_s=routing_s, left=names)
        for i, name in enumerate(names):
            if mark:
                write_run_marker(started_ns, None, done, routing_s=routing_s, current=name, left=names[i + 1:])
            res = attempt(name)
            if not res and not opts.index and last_run_since(name, started_ns).get("timed_out"):
                timed_out.append(name)
            else:
                settle(name, res)
        while timed_out:
            name = timed_out[0]
            if mark:
                # `left` stays empty: a helping run that took one of these would count a second failure.
                write_run_marker(started_ns, None, done, routing_s=routing_s, current=name)
            print("[%s] its build timed out; trying once more" % name, flush=True)
            res = attempt(name, second=True)
            if res == SKIPPED and still_failed(name):
                res = False
            timed_out.pop(0)
            settle(name, res)
        t_end = time.time()
        if mark:
            write_run_marker(started_ns, t_end, done, routing_s=routing_s)
            closed = True
    except BaseException as e:
        if isinstance(e, SystemExit):
            error = "interrupted (exit %s)" % e.code if e.code else "interrupted"
        else:
            error = str(e) or type(e).__name__
        raise
    finally:
        for name in filter(still_failed, timed_out):    # stopped before its second attempt ended
            record_streak(name, last_error(name))
        if mark and not closed:
            write_run_marker(started_ns, time.time(), done, routing_s=routing_s,
                             error=error or "interrupted")
    total_s = round(t_end - started, 1)
    print("=== run finished %s: %d ok, %d skipped, %d failed%s (total %.1fs, routing %.1fs)" % (
        now_iso(), len(names) - len(failed) - len(skipped), len(skipped), len(failed),
        " (%s)" % ", ".join(failed) if failed else "", total_s, routing_s), flush=True)
    sys.exit(0 if not failed else 1)


def current_entry(reg, name):
    """Index `name`'s registry entry as the registry files hold it now, or None when the files
    no longer define it. A whole-registry run can reach an index hours after it started; an entry
    read at the start would miss a docs entry added since, and convert_docs removes every
    document a docs entry it is not given would have selected. With no registry on disk (a
    caller that passed `reg` in), `reg`'s own entry is used. Load warnings were printed when the
    run started, so they are not repeated per index."""
    if not (REGISTRY.exists() or REGISTRY_DIR.is_dir()):
        return reg["indexes"].get(name)
    with registry_read_lock(), contextlib.redirect_stderr(io.StringIO()):
        fresh = load_registry()
    return fresh["indexes"].get(name)


# The lock `fleetwatch index docs add|remove` holds (exclusively) while it rewrites a registry.d
# file; index_cli._lock opens the same name. A refresh takes it shared to read the registry.
REGISTRY_LOCK_NAME = ".docs-add.lock"


@contextlib.contextmanager
def registry_read_lock():
    """A shared flock on the registry.d write lock while the registry is read, so a read never
    lands between a docs change's read and its write. Opened without following a link and never
    truncated; when the lock cannot be opened, the read goes ahead unlocked (each registry file
    is replaced atomically, so it never sees half a file)."""
    try:
        fd = os.open(REGISTRY_DIR / REGISTRY_LOCK_NAME, os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError:
        yield
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


def last_run_since(name, started_ns):
    """last_run.json of `name` when it was written at or after the start of this run, else {}."""
    try:
        with (ROOT / name / "state" / "last_run.json").open() as fh:
            info = json.load(fh)
            fresh = isinstance(info, dict) and os.fstat(fh.fileno()).st_mtime_ns >= started_ns
    except (OSError, ValueError):
        return {}
    return info if fresh else {}


def refreshed_since(name, started_ns):
    """Whether a successful last_run.json was written at or after the start of this run."""
    return bool(last_run_since(name, started_ns).get("ok"))


def write_run_marker(started_ns, ended, finished, routing_s=None, error=None, current=None, left=()):
    """logs/refresh_run.json: when the last `refresh --all` run started and ended (None while it runs),
    how long routing took, the index names it finished, the index it is refreshing (`current`), the
    names it has not reached (`left`), and an error if routing failed. Times and names only (plus any
    routing error). The board reads it to tell a long run in progress from a stopped schedule, and a
    scheduled run that finds this one running reads `left`. Written atomically, so a reader never sees
    half a file."""
    path = ROOT / "logs" / "refresh_run.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        doc = dict(started=started_ns / 10**9, started_ns=started_ns, ended=ended,
                   finished=list(finished), routing_s=routing_s,
                   current=current, left=list(left))
        if error is not None:
            doc["error"] = str(error)
        tmp.write_text(json.dumps(doc, indent=1))
        os.replace(tmp, path)
    except OSError:
        pass


# Failures are appended to logs/failures.log, one line each with the index's
# consecutive-failure count, so a broken index is visible without reading every
# run's output (FAILURES_LOG, set by configure). No notification: the owner checks the log.


def last_error(name):
    try:
        info = json.loads((ROOT / name / "state" / "last_run.json").read_text())
        return info.get("error") or "failed"
    except Exception:
        return "failed (no last_run.json)"


def record_streak(name, error):
    """logs/streaks/NAME holds "RUNS SINCE": the failed runs in a row and the epoch second the streak began.
    fleetwatch.index_health.read_streak reads it (a count-only file gets a start time on the next failure)."""
    streak_file = ROOT / "logs" / "streaks" / name
    try:
        parts = streak_file.read_text().split() if streak_file.exists() else []
        streak = int(parts[0]) if parts else 0
        since = int(float(parts[1])) if len(parts) > 1 else None
    except ValueError:
        streak, since = 0, None
    if error is None:
        if streak:
            with open(FAILURES_LOG, "a") as f:
                f.write("%s %s recovered after %d failed run(s)\n" % (now_iso(), name, streak))
            streak_file.unlink()
        return
    if not streak or since is None:
        since = int(time.time())
    streak += 1
    streak_file.parent.mkdir(parents=True, exist_ok=True)
    streak_file.write_text("%d %d" % (streak, since))
    with open(FAILURES_LOG, "a") as f:
        f.write("%s %s FAILED (%d in a row): %s\n" % (now_iso(), name, streak, error))


if __name__ == "__main__":
    if migrate.migrate_defaults():
        load_settings()     # the settings folder may have just moved under the new name
    main()
