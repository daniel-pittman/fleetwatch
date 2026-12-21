import argparse
import sys

from . import __version__, data, migrate


def build_parser():
    p = argparse.ArgumentParser(
        prog="fleetwatch", formatter_class=argparse.RawDescriptionHelpFormatter,
        description="One screen of every Claude session. Live by default on a terminal;\n"
                    "--once prints one snapshot.",
        epilog="commands (run `fleetwatch COMMAND --help` for each):\n"
               "  resume [NAME]       resume, hide, unhide or list hidden sessions\n"
               "  restore [NAME|ID]   copy an archive-only transcript back, without starting it\n"
               "  archive             run | install | uninstall | status: the transcript archive\n"
               "  park [NAME]         mark a session finished for now, with a note\n"
               "  unpark [NAME]       take a session off the parked list\n"
               "  plugins             sweep | schedule: remove the plugin updater's leftover temp clones\n"
               "  prune               move finished sessions' status files to .pruned/\n"
               "  write-status        write this session's status file from JSON on stdin\n"
               "  status              change this session's to-dos, questions, or work\n"
               "  hook                run an agent hook or list the hooks and their settings\n"
               "  handover            --to | --from SESSION: fold this session's work into another\n"
               "  launch record       record a Codex or Antigravity launch from a Claude Code hook\n"
               "  bulletin            add | pending | sent | new: the fleet lessons bulletin\n"
               "  jump [NAME]         raise a running session's iTerm2 tab; no name opens a finder\n"
               "  notify              desktop notifications when something new needs you\n"
               "  watch               run | store | history | report | ack | schedule: GitHub and source watches\n"
               "  persona             check | commit | show: person-registered module reads\n"
               "  iterm               install | status | uninstall the hotkey window\n"
               "  install [--dry-run] install and start every scheduled job, retiring older ones\n"
               "  uninstall           stop and remove every scheduled job\n"
               "  doctor [--fix]      check every job, folder and program fleetwatch relies on\n"
               "  presence            setup | enforce | release | grant | revoke a boundary policy group\n"
               "  search, index       session memory (need the search and memory extras)")
    p.add_argument("--window", type=data.parse_window, default=data.parse_window("24h"),
                   help="activity window, e.g. 90m, 6h, 3d (default 24h)")
    p.add_argument("--horizon", type=data.parse_horizon, default=data.DEFAULT_HORIZON_DAYS,
                   help="COMING UP window, e.g. 30d or 90d (default %dd)" % data.DEFAULT_HORIZON_DAYS)
    p.add_argument("--all", action="store_true", help="include stale records, helpers and orphans")
    p.add_argument("--json", action="store_true", help="emit one JSON snapshot")
    p.add_argument("--once", action="store_true", help="print one snapshot and exit")
    p.add_argument("--groups", action="store_true", help="with --once, add a BY GROUP block")
    p.add_argument("--interval", type=float, default=None, metavar="SECONDS",
                   help="live refresh period (default: settings.toml [board] interval, else %gs)"
                        % data.DEFAULT_INTERVAL_S)
    p.add_argument("--watch", nargs="?", const=-1, type=float, metavar="SECONDS",
                   help="alias for live mode; optional refresh period")
    p.add_argument("--command", help="override the `claude agents --json` command")
    p.add_argument("--sessions-dir")
    p.add_argument("--jobs-dir")
    p.add_argument("--status-dir")
    p.add_argument("--demo", action="store_true",
                   help="run on built-in synthetic data (fictional sessions in a temp folder)")
    p.add_argument("--version", action="version", version="fleetwatch " + __version__)
    return p


def _indexes(verb, rest):
    """The search and index subcommands (the `search` and `memory` extras)."""
    try:
        if verb == "search":
            from . import search_cmd
            return search_cmd.main(rest)
        from . import index_cli
        return index_cli.main(rest)
    except ImportError as e:
        print("fleetwatch %s needs the optional dependencies (%s); install fleetwatch[search,memory]"
              % (verb, e), file=sys.stderr)
        return 2


def _dry_run(argv):
    """A dry run must not trigger startup migration."""
    if "--dry-run" not in argv:
        return False
    if argv[:1] == ["resume"]:
        from . import resume
        args = resume.build_parser().parse_args(argv[1:])
        return args.dry_run and args.older_than is not None and args.name[:1] == ["hide"]
    return argv[:1] in (["handover"], ["presence"])


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["hook"]:
        from . import hooks
        return hooks.main(argv[1:])
    if argv[:1] == ["presence"]:
        if argv[1:2] == ["setup"]:
            from . import presence
            return presence.main(argv[1:])
        from . import policy
        return policy.main(argv[1:])
    if "--demo" not in argv and not _dry_run(argv):
        migrate.migrate_defaults()
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:  # pragma: no cover
        pass
    if argv[:1] == ["iterm"]:
        from . import overlay
        return overlay.main(argv[1:])
    if argv[:1] in (["install"], ["uninstall"], ["doctor"]):
        from . import install_cli
        return getattr(install_cli, argv[0] + "_main")(argv[1:])
    if argv[:1] == ["write-status"]:
        from . import write_status
        return write_status.main(argv[1:])
    if argv[:1] == ["status"]:
        from . import status
        return status.main(argv[1:])
    if argv[:1] == ["handover"]:
        from . import handover
        return handover.main(argv[1:])
    if argv[:1] == ["bulletin"]:
        from . import bulletin
        return bulletin.main(argv[1:])
    if argv[:1] == ["launch"]:
        from . import launch
        return launch.main(argv[1:])
    if argv[:1] == ["watch"]:
        from . import watches
        return watches.main(argv[1:])
    if argv[:1] == ["persona"]:
        from . import persona
        return persona.main(argv[1:])
    if argv[:1] == ["plugins"]:
        from . import plugins
        return plugins.main(argv[1:])
    if argv[:1] == ["prune"]:
        from . import prune
        return prune.main(argv[1:])
    if argv[:1] == ["resume"]:
        from . import resume
        return resume.main(argv[1:])
    # The transcript archive and restoring from it.
    if argv[:1] == ["archive"]:
        from . import archive
        return archive.main(argv[1:])
    if argv[:1] == ["restore"]:
        from . import restore
        return restore.main(argv[1:])
    if argv[:1] == ["notify"]:
        from . import notify
        return notify.main(argv[1:])
    if argv[:1] == ["jump"]:
        from . import jump
        return jump.main(argv[1:])
    if argv[:1] == ["park"]:
        from . import park
        return park.main(argv[1:])
    if argv[:1] == ["unpark"]:
        from . import park
        return park.unpark_main(argv[1:])
    if argv[:1] in (["search"], ["index"]):
        return _indexes(argv[0], argv[1:])
    args = build_parser().parse_args(argv)
    if args.watch is not None and args.watch > 0:
        args.interval = args.watch
    if args.interval is not None:
        args.interval = max(args.interval, 1.0)
    demo_dir = None
    if args.demo:
        from . import demo
        demo_dir, paths = demo.prepare()
    else:
        paths = data.default_paths()
    for key, val in (("command", args.command), ("sessions", args.sessions_dir),
                     ("jobs", args.jobs_dir), ("status", args.status_dir)):
        if val and not args.demo:
            paths[key] = val
    interactive = sys.stdout.isatty() and sys.stdin.isatty()
    if args.once or args.json or not interactive:
        from .render_text import snapshot
        print(snapshot(args.window, args.all, args.horizon, args.json, paths, args.groups))
        return 0
    from .app import run
    chosen = run(paths, args.window, args.horizon, args.interval)
    if chosen is not None:
        from . import resume
        # The gate repeats here: a session can have started since Enter was pressed.
        return resume.go(chosen, paths, True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
