"""Stand-ins for the commands a persona check runs: gh, slack-scan, zh and a DM scan.

    fake_persona.py ROLE ARGS...

FAKE_PERSONA_FIXTURE names a JSON file read on every call; FAKE_PERSONA_LOG gets one JSON line per call,
[ROLE, ARGS...]. Fixture keys: "prs" and "runs" (gh's JSON), "gh_fail" (true makes every gh call exit 1),
"slack" ({channel: scan output}), "dms" (text), "dm_fail", "board" ({pipeline: text}), "board_fail".
Nothing here opens a connection.
"""
import json
import os
import sys


def main(argv):
    role, args = argv[0], argv[1:]
    with open(os.environ["FAKE_PERSONA_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps([role] + args) + "\n")
    with open(os.environ["FAKE_PERSONA_FIXTURE"], encoding="utf-8") as fh:
        fx = json.load(fh)
    if role == "gh":
        if fx.get("gh_fail"):
            print("gh: could not reach the API (HTTP 502)", file=sys.stderr)
            return 1
        if args[2:4] == ["pr", "list"]:
            print(json.dumps(fx.get("prs", [])))
            return 0
        if args[2:4] == ["run", "list"]:
            print(json.dumps(fx.get("runs", [])))
            return 0
        print("fake gh: unsupported %s" % args, file=sys.stderr)
        return 64
    if role == "slack":
        if args[:1] != ["scan"]:
            print("fake slack-scan: only scan is supported", file=sys.stderr)
            return 64
        ch = args[args.index("-c") + 1]
        body = fx.get("slack", {}).get(ch, {"ok": True, "new": [], "latest_ts": None})
        print(json.dumps(body))
        return 0
    if role == "dm":
        if fx.get("dm_fail"):
            return 1
        sys.stdout.write(fx.get("dms", '{"dm_scan":"done"}\n'))
        return 0
    if role == "zh":
        if fx.get("board_fail"):
            print("zh: no token", file=sys.stderr)
            return 1
        print(fx.get("board", {}).get(args[1], "Pipeline: %s\n" % args[1]))
        return 0
    return 64


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
