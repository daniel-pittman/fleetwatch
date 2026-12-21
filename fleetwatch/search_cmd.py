"""`fleetwatch search`: query a session or plain index.

    fleetwatch search "question" [--similar] [--provider claude|codex|antigravity] [--kind K]
                                 [--tag T] [--level D] [--around N] [--limit N] [--json]
                                 [--index NAME | --all]
    fleetwatch search show ID [ID ...] [--around N] [--full]
    fleetwatch search eval | stats [--index NAME]

Without --index the calling session's own index is searched (found from process ancestry, as
`write-status` finds the session). From inside a session, another index is read only when the
trust guard allows it (indexes.read_refusal). Output is the index CLI's own, flag for flag.
Repeat --provider to match exchanges from any of the named providers.
--all searches every readable index, always reranks with one cross-encoder, and never prompts
for presence. It skips unreadable indexes and those needing a presence check; search those one
at a time with --index NAME. --all cannot be used with --index, show, eval, stats or --no-rerank.
"""
import argparse
import copy
import json
import sqlite3
import sys

import yaml

from . import indexes
from .indexes import IndexesError
from .providers import PROVIDERS

USAGE = __doc__
VALUE_OPTS = frozenset(("--provider", "--kind", "--tag", "--level", "--path", "--around", "--limit"))
ALL_DISALLOWED_VERBS = frozenset(("show", "eval", "stats", "build"))


def take_index(argv):
    """(index name or None, argv without --index)."""
    out, name, i = [], None, 0
    while i < len(argv):
        a = argv[i]
        if a == "--":
            out.extend(argv[i:])
            break
        if a == "--index":
            if i + 1 >= len(argv):
                raise IndexesError("--index needs a name")
            name, i = argv[i + 1], i + 2
        elif a.startswith("--index="):
            name, i = a.split("=", 1)[1], i + 1
        elif a in VALUE_OPTS and i + 1 < len(argv):
            out.extend((a, argv[i + 1]))
            i += 2
        else:
            out.append(a)
            i += 1
    return name, out


def take_target(argv):
    """(index name or None, all_search bool, remaining argv).

    Recognizes --index and --all only in option position: stops after `--` and skips
    values belonging to options that take an argument.
    """
    out, name, all_search, i = [], None, False, 0
    while i < len(argv):
        a = argv[i]
        if a == "--":
            out.extend(argv[i:])
            break
        if a == "--index":
            if i + 1 >= len(argv):
                raise IndexesError("--index needs a name")
            name, i = argv[i + 1], i + 2
        elif a.startswith("--index="):
            name, i = a.split("=", 1)[1], i + 1
        elif a == "--all":
            all_search, i = True, i + 1
        elif a in VALUE_OPTS and i + 1 < len(argv):
            out.extend((a, argv[i + 1]))
            i += 2
        else:
            out.append(a)
            i += 1
    return name, all_search, out


def _first_positional(argv):
    """Return the first positional argument before `--`, or None."""
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--":
            return None
        if a in VALUE_OPTS:
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        return a
    return None


def run_index(loc, argv, config=None):
    """Run the index CLI for a located index with `argv`; raises SystemExit like the CLI."""
    from .memory import session_search
    from .search import cli
    config = config if config is not None else indexes.search_config(loc)
    if loc.is_session:
        session_search.run(loc.cfg_dir, loc.data_dir, argv=argv, config=config)
    else:
        cli.set_env_defaults()
        cli.main(loc.cfg_dir, None, argv, config=config)


def all_parser():
    p = argparse.ArgumentParser(prog="fleetwatch search --all")
    p.add_argument("query")
    p.add_argument("--similar", action="store_true")
    p.add_argument("--provider", action="append", choices=PROVIDERS)
    p.add_argument("--kind")
    p.add_argument("--tag", action="append")
    p.add_argument("--level", type=int)
    p.add_argument("--path")
    p.add_argument("--around", type=int)
    p.add_argument("--full", action="store_true")
    p.add_argument("--all-kinds", action="store_true")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-rerank", action="store_true")
    p.add_argument("--expand", action="store_true")
    p.add_argument("--no-expand", action="store_true")
    p.add_argument("--exact", action="store_true")
    return p


def run_all(reg, caller, argv):
    from .memory import session_search
    from .search import cli, engine
    from .search.errors import SearchError

    if _first_positional(argv) in ALL_DISALLOWED_VERBS:
        raise IndexesError("--all requires a query, positive --limit, and cross-encoder reranking; "
                           "show, eval, stats, build and --no-rerank do not take --all")
    args = all_parser().parse_args(argv)
    if args.query in ALL_DISALLOWED_VERBS or args.no_rerank or args.limit < 1 or (
            args.around is not None and args.around < 0):
        raise IndexesError("--all requires a query, positive --limit, and cross-encoder reranking; "
                           "show, eval, stats, build and --no-rerank do not take --all")
    if not args.query.strip():
        raise IndexesError("--all requires a non-empty query")
    if args.full and args.around is None:
        args.around = 0
    cli.set_env_defaults()
    session_search.arm_memory_cap()
    results = []
    searched = refused = needs_presence = failed = 0
    for name in reg["indexes"]:
        why = indexes.read_refusal(reg, caller, name, prompt=False)
        if why == indexes.NEEDS_PRESENCE:
            needs_presence += 1
            continue
        if why is not None:
            refused += 1
            continue
        try:
            loc = indexes.locate(reg, name)
            config = copy.deepcopy(indexes.search_config(loc))
            if not isinstance(config, dict):
                raise IndexesError("search_config.yaml must be a mapping")
            sim = config.get("similarity")
            if sim is None:
                sim = {}
                config["similarity"] = sim
            elif not isinstance(sim, dict):
                raise IndexesError("search_config.yaml similarity must be a mapping")
            # One reranker gives every index a score on the same scale.
            sim["reranker"] = "BAAI/bge-reranker-base"
            ix = engine.Index(loc.cfg_dir, config)
            opts = cli.options_from_args(args)
            opts.similar = True
            opts.limit = max(args.limit, 5)
            if loc.is_session and not args.all_kinds and args.kind is None:
                opts.kind = "!" + session_search.heartbeat_kind(loc.data_dir)
            res = engine.search(ix, args.query, opts)
            if res.tag.strip() != "ce" and res.results:
                raise SearchError("cross-encoder reranking is unavailable")
            groups = (session_search.group_around(
                res, session_search.ExchangeStore(loc.data_dir), args.around)
                if loc.is_session and args.around is not None else None)
            for rank, (row, score) in enumerate(res.results, 1):
                group = next((g for g in groups if g["result"]["rank"] == rank), None) if groups is not None else None
                if groups is not None and group is None:
                    continue
                results.append((dict(row, index=name), score, group))
            cli.print_notes(res.notes, args.json)
            searched += 1
        except (IndexesError, SearchError, OSError, ValueError, sqlite3.DatabaseError,
                yaml.YAMLError) as exc:
            failed += 1
            print("fleetwatch search: index %r failed: %s" % (name, exc), file=sys.stderr)
    results.sort(key=lambda item: item[1], reverse=True)
    results = results[:args.limit]
    if searched:
        if args.around is not None and args.json:
            print(json.dumps([
                dict(g["result"], rank=i, score=round(score, 4), index=row["index"],
                     exchange=g["exchange"], around=g["around"])
                if g is not None else dict(
                    engine.result_dicts([(row, score)])[0],
                    rank=i, score=round(score, 4), index=row["index"],
                    exchange=None, around=[])
                for i, (row, score, g) in enumerate(results, 1)],
                indent=2, ensure_ascii=False))
        elif args.around is not None and any(g is not None for _, _, g in results):
            for rank, (row, score, group) in enumerate(results, 1):
                print("=" * 78)
                exchange = group["exchange"] if group else None
                cli.tprint("#%d hit in %s%s (%s), score %.4f [%s]" % (
                    rank, exchange or row["path"], cli.provider_label(row),
                    row["heading"], score, row["index"]))
                if exchange:
                    for meta in group["around"]:
                        if meta:
                            session_search.print_exchange(meta, args.full,
                                                          ">" if meta["id"] == exchange else " ")
                else:
                    cli.tprint("    " + session_search.clip(row.get("text", ""), 600))
            print("%d hits" % len(results))
        else:
            cli.print_results([(row, score) for row, score, _ in results], args.query,
                              args.json, tag="ce  ")
    summary = ("fleetwatch search: %d indexes searched, %d skipped as not readable, "
               "%d need a presence check" % (searched, refused, needs_presence))
    if failed:
        summary += ", %d failed" % failed
    if needs_presence:
        summary += "; search presence-check indexes one at a time with --index NAME"
    print(summary, file=sys.stderr)
    if failed:
        return 1
    if searched:
        return 0
    return 3


def main(argv):
    argv = list(argv)
    if not argv or argv in (["-h"], ["--help"]):
        print(USAGE)
        return 0
    try:
        name, all_search, rest = take_target(argv)
        if all_search and name is not None:
            raise IndexesError("--all cannot be used with --index")
        reg = indexes.load_registry()
        caller = indexes.classify_caller()
        if all_search:
            return run_all(reg, caller, rest)
        if name is None:
            name = indexes.own_index(reg, caller.session)
        if name not in reg["indexes"]:
            raise IndexesError("no index %r in the registry (see `fleetwatch index list`)" % name)
        why = indexes.read_refusal(reg, caller, name, prompt=True)
        if why:
            from . import index_orphans
            print("fleetwatch search: " + why + index_orphans.refusal_hint(reg, caller, name), file=sys.stderr)
            return 3
        loc = indexes.locate(reg, name)
        from .memory import session_search
        session_search.arm_memory_cap()
        try:
            run_index(loc, rest)
        except yaml.YAMLError as e:
            filename = ("search_config.yaml" if (loc.cfg_dir / "search_config.yaml").exists()
                        else "search_overrides.yaml")
            raise IndexesError("%s: %s" % (filename, str(e).splitlines()[0])) from e
        return 0
    except (IndexesError, yaml.YAMLError, OSError, ValueError) as e:
        print("fleetwatch search: %s" % e, file=sys.stderr)
        return 2
