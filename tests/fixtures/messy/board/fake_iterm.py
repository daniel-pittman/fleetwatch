"""Stand-ins for `osascript` (driving a pretend iTerm2) and `ps -axo pid=,tty=`, read from one world file.

The world file (FAKE_ITERM_WORLD) is JSON: {"ttys": {"<pid>": "/dev/ttysNNN"}, "iterm": {"/dev/ttysNNN":
"session label"}}. `ps` prints the pid table. `osascript -` reads the script on stdin: the session list
script prints every iTerm2 tty; the jump script succeeds only when an iTerm2 session is on the tty it is
given, and fails with iTerm2's own error otherwise. Every start is logged to FAKE_ITERM_LOG as one line:
`list`, `jump <tty> <label or ->`, or `other <first script line>`.
"""
import json
import os
import sys


def main(argv):
    with open(os.environ["FAKE_ITERM_WORLD"], encoding="utf-8") as fh:
        world = json.load(fh)
    if argv[:1] == ["ps"]:
        for pid, tty in world["ttys"].items():
            print("%s %s" % (pid, tty.replace("/dev/", "")))
        return 0
    script = sys.stdin.read()
    args = argv[2:] if argv[1:2] == ["-"] else argv[1:]
    first = next((line.strip() for line in script.splitlines() if line.strip()), "")
    log = open(os.environ["FAKE_ITERM_LOG"], "a", encoding="utf-8")
    if "tty of sessions of tabs of windows" in script:
        log.write("list\n")
        print("\n".join(world["iterm"]))
        return 0
    if "select s" in script and args:
        label = world["iterm"].get(args[0])
        log.write("jump %s %s\n" % (args[0], label or "-"))
        if label is None:
            print("0:10: execution error: no iTerm2 session on that terminal (-2700)", file=sys.stderr)
            return 1
        print("ok")
        return 0
    log.write("other %s\n" % first[:60])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
