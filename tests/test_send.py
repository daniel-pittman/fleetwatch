"""Send a message to a session from its board row: which session a row means, the checks that stand
between a typed message and a terminal, and the board's `t`."""
import asyncio
import json
import os
import random
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import timedelta
from unittest import mock

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")
sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import rowkeys  # noqa: E402
import standin  # noqa: E402
from test_app import TTY, boot, refresh  # noqa: E402
from test_resume import AppWorld, Tree, sid  # noqa: E402
from waiting import settle  # noqa: E402
from fleetwatch import app as fapp, config, data, iterm, park, resume, send, views  # noqa: E402
from textual import events  # noqa: E402
from textual.widgets import Input, Static  # noqa: E402

YESTERDAY = (data.datetime.fromtimestamp(standin.NOW, data.LOCAL_TZ).date() - timedelta(days=1)).isoformat()


class Fleet(Tree):
    """Registry rows and status files on disk, and the view the board builds from them."""

    def setUp(self):
        super().setUp()
        self.ppids = dict(standin.PPIDS)

    def status_file(self, fname, name, session, **body):
        doc = {"session": name, "updated": standin.iso(-60)}
        if session is not None:
            doc["sessionId"] = session
        with open(os.path.join(self.paths["status"], fname), "w") as fh:
            json.dump(dict(doc, **body), fh)

    def bare(self, fname, name, pid, cwd="/x"):
        """A registry row that names no session ID."""
        with open(os.path.join(self.paths["sessions"], fname), "w") as fh:
            json.dump({"name": name, "sessionId": None, "pid": pid, "kind": "interactive", "cwd": cwd,
                       "status": "idle", "statusUpdatedAt": standin.ms(-60), "updatedAt": standin.ms(-60)}, fh)

    def reg_old(self, name, session, cwd="/x"):
        """A registry row for a session that exited days ago: no row on the board, only what it left."""
        with open(os.path.join(self.paths["sessions"], "%s.json" % session), "w") as fh:
            json.dump({"name": name, "sessionId": session, "pid": standin.DEAD_PID, "kind": "interactive", "cwd": cwd,
                       "status": "idle", "statusUpdatedAt": standin.ms(-9 * 86400), "updatedAt": standin.ms(-9 * 86400)}, fh)

    def view(self):
        recs = data.build_records(self.paths, standin.NOW, [], ppids=self.ppids)
        sections, stale = data.classify(recs, standin.NOW, 24 * 3600, True)
        return data.build_view(sections, standin.NOW, 21, stale)

    def row(self, view, session):
        return next(x for x in view["rows"] if x["r"].get("sessionId") == session)


def todo(what, **more):
    return dict({"what": what, "due": YESTERDAY, "yours": True}, **more)


class Reported(Fleet):
    """What each question and item says about the session that reported it."""

    def test_a_question_keeps_its_identity_when_the_one_before_it_clears(self):
        s = sid()
        self.reg("Alpha", s)
        self.status_file("a.json", "Alpha", s, questions=[{"q": "first?", "id": "q-1"}, {"q": "second?", "id": "q-2"}])
        before = self.row(self.view(), s)
        self.status_file("a.json", "Alpha", s, questions=[{"q": "second?", "id": "q-2"}])
        after = self.row(self.view(), s)
        self.assertEqual(len(set(before["q_keys"])), 2)
        self.assertEqual(after["q_keys"], [before["q_keys"][1]])

    def test_a_question_with_no_id_is_known_by_its_text_and_time(self):
        s = sid()
        self.reg("Alpha", s)
        asked = [{"q": "first?", "since": standin.iso(-600)}, "second?"]
        self.status_file("a.json", "Alpha", s, questions=asked)
        before = self.row(self.view(), s)["q_keys"]
        self.status_file("a.json", "Alpha", s, questions=asked[1:])
        self.assertEqual(self.row(self.view(), s)["q_keys"], [before[1]])
        self.status_file("a.json", "Alpha", s, questions=["second, reworded?"])
        self.assertNotIn(self.row(self.view(), s)["q_keys"][0], before)

    def test_two_questions_that_cannot_be_told_apart_still_get_two_keys(self):
        s = sid()
        self.reg("Alpha", s)
        self.status_file("a.json", "Alpha", s, questions=["same?", "same?", {"q": "x", "id": "d"}, {"q": "y", "id": "d"}])
        keys = self.row(self.view(), s)["q_keys"]
        self.assertEqual(len(set(keys)), 4, keys)

    def test_a_question_is_keyed_and_addressed_by_the_session_that_asked_it(self):
        parent, helper = sid(), sid()
        self.reg("Alpha", parent)
        self.reg("wt-helper", helper, pid=standin.CHILD_PID)
        self.status_file("a.json", "Alpha", parent, questions=[{"q": "mine?", "id": "q-1"}])
        self.status_file("h.json", "wt-helper", helper, questions=[{"q": "the helper's?", "id": "q-1"}])
        x = self.row(self.view(), parent)
        self.assertEqual([q[0] for q in x["qs"]], ["mine?", "the helper's?"])
        self.assertEqual([k[0] for k in x["q_keys"]], [("s", parent), ("s", helper)])
        self.assertEqual(x["q_tell"], [(parent, "Alpha", True), (helper, "wt-helper", True)])

    def test_a_helpers_item_is_owned_by_the_helper_and_sits_under_its_parent(self):
        parent, helper = sid(), sid()
        self.reg("Alpha", parent)
        self.reg("wt-helper", helper, pid=standin.CHILD_PID)
        self.status_file("h.json", "wt-helper", helper, remind=["the helper's reminder"], upcoming=[todo("its item")])
        x = self.row(self.view(), parent)
        self.assertEqual({t["what"]: t["owners"] for t in x["tasks"]},
                         {"the helper's reminder": [(helper, "wt-helper", True)], "its item": [(helper, "wt-helper", True)]})

    def test_a_status_file_that_names_no_session_id_establishes_no_owner(self):
        a, b = sid(), sid()
        self.reg("Alpha", a)
        self.reg("Alpha", b, pid=os.getppid())
        self.status_file("a.json", "Alpha", None, upcoming=[todo("whose is this")], questions=["who asked?"])
        view = self.view()
        for s in (a, b):
            x = self.row(view, s)
            self.assertEqual([t["owners"] for t in x["tasks"]], [[(None, "Alpha", True)]], "no owner for %s" % s)
            self.assertEqual(x["q_tell"], [(None, "Alpha", True)])
        shared = data.timeline_rows(view["timeline"])[0]
        self.assertEqual({owner[0] for _home, owner in shared["owners"]}, {None})

    def test_a_status_file_that_names_another_session_id_establishes_no_owner(self):
        # A registry row with no ID takes a namesake's status file by name; the file is not its own.
        self.bare("bare.json", "Alpha", standin.PARENT_PID)
        self.status_file("a.json", "Alpha", sid(), upcoming=[todo("whose is this")])
        x = self.view()["rows"][0]
        self.assertEqual([t["owners"] for t in x["tasks"]], [[(None, "Alpha", True)]])

    def test_each_of_two_sessions_of_one_name_keeps_its_own_task(self):
        a, b = sid(), sid()
        self.reg("Alpha", a)
        self.reg("Alpha", b, pid=os.getppid())
        self.status_file("a.json", "Alpha", a, upcoming=[todo("the first's"), todo("shared")])
        self.status_file("b.json", "Alpha", b, upcoming=[todo("the second's"), todo("shared")])
        view = self.view()
        self.assertEqual({t["what"]: t["owners"] for t in self.row(view, a)["tasks"]},
                         {"the first's": [(a, "Alpha", True)], "shared": [(a, "Alpha", True)]})
        self.assertEqual({t["what"]: t["owners"] for t in self.row(view, b)["tasks"]},
                         {"the second's": [(b, "Alpha", True)], "shared": [(b, "Alpha", True)]})
        shared = next(r for r in data.timeline_rows(view["timeline"]) if r["what"] == "shared")
        self.assertEqual(sorted(owner[0] for _home, owner in shared["owners"]), sorted([a, b]))

    def test_a_stopped_namesakes_item_sits_under_the_running_row_once_and_names_its_own_owner(self):
        live, old = sid(), sid()
        self.reg("Alpha", live)
        self.reg_old("Alpha", old)
        self.status_file("live.json", "Alpha", live, upcoming=[todo("shared")])
        self.status_file("old.json", "Alpha", old, updated=standin.iso(-9 * 86400), upcoming=[todo("shared"), todo("old only")])
        view = self.view()
        self.assertEqual([x["name"] for x in view["for_you"]], ["Alpha"])
        tasks = {t["what"]: t["owners"] for t in self.row(view, live)["tasks"]}
        self.assertEqual(len(self.row(view, live)["tasks"]), 2, "one row per item")
        self.assertEqual(tasks["old only"], [(old, "Alpha", False)])
        self.assertEqual(sorted(tasks["shared"], key=lambda o: not o[2]), [(live, "Alpha", True), (old, "Alpha", False)])


FAKE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_send_tools.py")
PID = 4242
SID = "aa11bb22-0000-4000-8000-0000000000aa"
OTHER_SID = "bb22cc33-0000-4000-8000-0000000000bb"
HOSTILE = 'say "hi" \\ back; do shell script "touch /tmp/never"\'; end tell -- `x` $(y)'


def py(*args):
    return " ".join(shlex.quote(a) for a in (sys.executable, FAKE) + args)


# Claude Code's executable is named for its version, so its ucomm is a version and only its argv says claude.
CLAUDE_UCOMM = "2.1.330"


def row(pid, pgid, tpgid, stat, args, ucomm=None):
    """One `ps -o pid=,pgid=,tpgid=,stat=,ucomm=,args=` row; ucomm defaults to the argv's program."""
    if ucomm is None:
        ucomm = os.path.basename(args.split()[0]).lstrip("-")
    return "%d %d %d %s %s %s" % (pid, pgid, tpgid, stat, ucomm, args)


def claude_rows(pid, *members):
    """`ps -t` rows for a terminal whose foreground group Claude (pid) leads, with members in it. A member
    is its argv, or (ucomm, argv) when the executable's own name differs from the argv's."""
    rows = [row(pid, pid, pid, "S+", "claude --resume x", CLAUDE_UCOMM)]
    for i, m in enumerate(members):
        ucomm, args = m if isinstance(m, tuple) else (None, m)
        rows.append(row(pid + 1 + i, pid, pid, "S+", args, ucomm))
    return "\n".join(rows)


class Rig:
    """The fake commands and the files they read. Tests change the files, then call deliver or press t."""

    def start(self, root, pid, tty_path, status="idle", fg_row=None):
        self.root = root
        self.sessions = os.path.join(root, "sessions")
        os.makedirs(self.sessions, exist_ok=True)
        self.fg = os.path.join(root, "fg.txt")
        self.log, self.fail = os.path.join(root, "osascript.log"), os.path.join(root, "fail.txt")
        self.then = os.path.join(root, "then.json")
        self.tty_path, self.pid = tty_path, pid
        self.agents_ran = os.path.join(root, "agents-ran")
        # `claude agents` is never read at send time; this one leaves a mark if it is.
        self.paths = {"sessions": self.sessions, "command": py("osascript", self.agents_ran, self.fail, self.then, "--")}
        self.registry(status=status)
        self.foreground(fg_row or claude_rows(pid))
        open(self.fail, "w").close()
        self.env = mock.patch.dict(os.environ, {
            "FLEETWATCH_OSASCRIPT": py("osascript", self.log, self.fail, self.then, "--"),
            "FLEETWATCH_FG_CMD": py("show", self.fg, "-t")})
        self.env.start()
        self.settle = mock.patch.object(send, "SETTLE_S", 0)
        self.settle.start()

    def stop(self):
        self.settle.stop()
        self.env.stop()

    def registry_row(self, status="idle", pid=None, session=SID, name="Alpha"):
        return json.dumps({"name": name, "sessionId": session, "pid": pid or self.pid, "kind": "interactive",
                           "cwd": "/x", "status": status, "statusUpdatedAt": 1, "updatedAt": 1})

    def registry(self, fname="r.json", **row):
        with open(os.path.join(self.sessions, fname), "w") as fh:
            fh.write(self.registry_row(**row))

    def foreground(self, rows, tty=None):
        with open(self.fg, "w") as fh:
            fh.write(rows + "\n")
        with open(self.fg + ".tty", "w") as fh:
            fh.write((tty or self.tty_path)[len("/dev/"):])

    def after_first_call(self, changes):
        """Files to rewrite once the first osascript call (the typing) has run."""
        with open(self.then, "w") as fh:
            json.dump(changes, fh)

    def calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as fh:
            return [json.loads(ln) for ln in fh if ln.strip()]


class Deliver(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.rig = Rig()
        self.rig.start(self.tmp.name, PID, "/dev/ttys007")
        self.addCleanup(self.rig.stop)
        self.addCleanup(self.tmp.cleanup)

    def go(self, text="please move that to-do to tomorrow", sid_=SID, tty="/dev/ttys007"):
        return send.deliver("Alpha", PID, sid_, tty, text, self.rig.paths)

    def sent(self, text="please move that to-do to tomorrow", **kw):
        ok, reason = self.go(text, **kw)
        self.assertTrue(ok, reason)
        calls = self.rig.calls()
        self.assertEqual(len(calls), 2, calls)
        os.remove(self.rig.log)
        return calls

    def refused(self, text="hello", containing=None, **kw):
        ok, reason = self.go(text, **kw)
        self.assertFalse(ok, reason)
        self.assertEqual(self.rig.calls(), [], "nothing may reach osascript")
        if containing:
            self.assertIn(containing, reason)
        return reason

    def test_a_clean_send_types_the_text_then_sends_the_return(self):
        typed, submitted = self.sent("Reply with the single word pong.")
        self.assertEqual(typed["argv"], ["-", "/dev/ttys007", "Reply with the single word pong."])
        self.assertEqual(typed["script"], iterm.ITERM_TYPE_SCRIPT)
        self.assertEqual(submitted["argv"], ["-", "/dev/ttys007"])
        self.assertEqual(submitted["script"], iterm.ITERM_SUBMIT_SCRIPT)

    def test_hostile_text_reaches_osascript_only_as_an_argument(self):
        typed, submitted = self.sent(HOSTILE)
        self.assertEqual(typed["argv"], ["-", "/dev/ttys007", HOSTILE])
        for call in (typed, submitted):
            self.assertIn(call["script"], iterm.SEND_SCRIPTS)
            self.assertNotIn("touch /tmp/never", call["script"])
        self.assertNotIn(HOSTILE, submitted["argv"])

    def test_the_scripts_are_constant_and_do_not_steal_focus(self):
        self.assertEqual(len(iterm.SEND_SCRIPTS), 2)
        for script in iterm.SEND_SCRIPTS:
            with self.subTest(script=script[-120:]):
                self.assertNotIn("%", script)
                for word in ("activate", "select ", "create window", "create tab", "launch"):
                    self.assertNotIn(word, script)
                self.assertIn("newline no", script)
                # One write, addressed by the terminal itself and by window ID, never by a place found earlier.
                self.assertEqual(script.count("write text"), 1)
                self.assertIn("tell (first session of tab t of window id wid whose tty is target) to write text", script)
                self.assertNotIn("of window w", script)
                self.assertIn("set target to item 1 of argv", script)
        self.assertIn("write text (item 2 of argv) newline no", iterm.ITERM_TYPE_SCRIPT)
        self.assertIn("write text (character id 13) newline no", iterm.ITERM_SUBMIT_SCRIPT)
        self.assertNotIn("item 2 of argv", iterm.ITERM_SUBMIT_SCRIPT)

    def test_a_session_at_a_prompt_is_refused_whichever_word_the_registry_uses(self):
        for status in ("blocked", "waiting"):
            self.rig.registry(status=status)
            self.refused(containing="is at a prompt; answer it in its tab")

    def test_working_and_idle_sessions_are_sent_to(self):
        for status in ("idle", "busy", "shell"):
            self.rig.registry(status=status)
            self.sent()

    def test_a_state_that_is_not_known_to_be_safe_is_refused(self):
        for status in ("compacting", "unknown"):
            with self.subTest(status=status):
                self.rig.registry(status=status)
                self.refused(containing="cannot tell whether Alpha is at a prompt (state %s)" % status)

    def test_an_empty_registry_status_is_refused_without_asking_claude_agents(self):
        for status in (None, ""):
            with self.subTest(status=status):
                self.rig.registry(status=status)
                self.assertEqual(self.refused(), "cannot tell whether Alpha is at a prompt: its status is "
                                                 "unknown; check its tab")
        self.assertFalse(os.path.exists(self.rig.agents_ran), "claude agents was run")

    def test_a_send_that_names_no_session_id_is_refused(self):
        # A registry row with no ID on the right pid, idle: nothing but the pid says it is the target.
        self.rig.registry(session=None)
        for sid_ in (None, "", 7):
            with self.subTest(sid=sid_):
                self.refused(containing="cannot tell which session this is", sid_=sid_)

    def test_two_registry_rows_for_the_session_that_disagree_are_refused(self):
        self.rig.registry("a.json", status="idle")
        for status, why in ((None, "its status is unknown"), ("busy", "its status is unknown"),
                            ("blocked", "its status is unknown")):
            with self.subTest(status=status):
                self.rig.registry("b.json", status=status)
                self.refused(containing=why)
        self.rig.registry("b.json", status="idle")
        self.sent()

    def test_another_sessions_row_on_the_same_process_is_refused_whatever_it_says(self):
        for status in ("waiting", "idle"):
            with self.subTest(status=status):
                self.rig.registry("z.json", status=status, session=OTHER_SID)
                self.refused(containing="cannot tell which session is in Alpha's terminal")
        self.rig.registry("z.json", status="idle", session=None)
        self.refused(containing="cannot tell which session is in Alpha's terminal")

    def test_the_same_session_registered_on_another_running_process_is_refused(self):
        self.rig.registry("z.json", pid=os.getpid())
        self.refused(containing="cannot tell which session is in Alpha's terminal")

    def test_a_row_the_session_left_behind_on_a_process_that_ended_does_not_refuse(self):
        self.rig.registry("z.json", pid=standin.DEAD_PID, status="waiting")
        self.sent()

    def test_a_terminal_running_something_else_is_refused_and_named(self):
        for args, shown in (("/bin/zsh", "zsh"), ("-zsh", "zsh"), ("less", "less"), ("vim", "vim"),
                            ("/usr/bin/ssh host", "ssh"), ("/opt/tools/claude-helper --x", "claude-helper"),
                            ("/opt/My Tools/claude", "My")):
            self.rig.foreground(row(4242, 4242, 4242, "S+", args, CLAUDE_UCOMM))
            reason = self.refused(containing="not Claude Code")
            self.assertIn("running " + shown, reason)

    def test_anything_in_the_group_that_is_not_a_known_helper_is_refused_and_named(self):
        for member, shown in (("vim", "vim"), ("/usr/bin/nvim", "nvim"), ("nvim --embed", "nvim"),
                              ("/usr/bin/less -R", "less"), ("man ls", "man"), ("nano", "nano"),
                              ("/bin/ed", "ed"), ("joe x.txt", "joe"), ("pico", "pico"), (("vim", "view"), "vim"),
                              ("vimdiff a b", "vimdiff"), ("emacsclient -t", "emacsclient"), ("ssh host", "ssh"),
                              ("fzf", "fzf"), (("Electron", "/opt/My Editor/editor --wait"), "Electron")):
            with self.subTest(member=member):
                self.rig.foreground(claude_rows(PID, "caffeinate -i -t 300", member))
                self.assertEqual(self.refused(containing="finish there first"),
                                 "%s is running in Alpha; finish there first" % shown)

    def test_an_editor_nobody_listed_is_refused_with_no_editor_variable_set(self):
        self.rig.foreground(claude_rows(PID, "/opt/bin/myedit --wait"))
        env = {k: v for k, v in os.environ.items() if k not in ("EDITOR", "VISUAL")}
        with mock.patch.dict(os.environ, env, clear=True):
            self.refused(containing="myedit is running in Alpha")

    def test_a_shell_in_the_group_is_refused_whatever_its_arguments(self):
        # A command string proves nothing: `bash -c 'read x'` reads the terminal, and zsh takes
        # `-onoclobber` as one option that holds a c.
        for member in ("-bash", "/bin/zsh", "bash -i -c x", "-bash -i -c claude", "-zsh -c x", "bash script.sh -c",
                       "bash -o pipefail -c x", "/bin/zsh -ic x", "/bin/bash -c ls", "bash -lc 'x y'",
                       "/bin/zsh -c -l 'eval x'", "sh -ec x", "bash --norc -c x", "bash -c 'read x'",
                       "zsh -onoclobber", "zsh -oautocd", "zsh --interactive -c x", ("dash", "sh -c x"),
                       "fish -c x", ("ksh", "/bin/ksh -c x"), "tcsh -c x"):
            with self.subTest(member=member):
                self.rig.foreground(claude_rows(PID, "caffeinate -i -t 300", member))
                self.assertEqual(self.refused(), "Alpha is running a command; try again when it finishes")

    def test_a_shell_that_starts_while_the_text_is_typed_stops_the_return(self):
        self.rig.after_first_call({self.rig.fg: claude_rows(PID, "/bin/bash -c ls") + "\n"})
        ok, reason = self.go("yes")
        self.assertFalse(ok)
        self.assertEqual(reason, "typed but not submitted: Alpha is running a command; try again when it "
                                 "finishes; check its tab")
        self.assertEqual(len(self.rig.calls()), 1)

    def test_the_helpers_seen_in_live_sessions_do_not_refuse(self):
        self.rig.foreground(claude_rows(
            PID, "caffeinate -i -t 300", ("python3.11", "/opt/tools/venv/bin/python -m server"),
            ("python3.14", "/opt/cache/bin/python"), ("python", "python mcp"),
            ("node", "npm exec @scope/mcp@latest"), ("node", "node /opt/x/index.js --stdio"),
            ("slack-mcp-server", "/opt/x/bin/slack-mcp-server-darwin-arm64 --transport stdio"),
            ("uv", "/opt/homebrew/bin/uv tool uvx x"), ("dart", "/opt/dart-sdk/bin/dart mcp-server")))
        self.sent()

    def with_settings(self, text):
        cfg = os.path.join(self.tmp.name, "config")
        os.makedirs(cfg, exist_ok=True)
        with open(os.path.join(cfg, "settings.toml"), "w") as fh:
            fh.write(text)
        patch = mock.patch.dict(os.environ, {"FLEETWATCH_CONFIG_DIR": cfg})
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_helper_named_in_settings_joins_the_built_in_list(self):
        self.with_settings("")
        self.rig.foreground(claude_rows(PID, "caffeinate -i -t 300", ("docker", "docker run -i server")))
        self.assertEqual(self.refused(), "docker is running in Alpha; finish there first")
        self.with_settings('[send]\nhelpers = ["docker"]\n')
        self.sent()

    def test_a_shell_named_in_settings_is_still_refused(self):
        self.with_settings('[send]\nhelpers = ["zsh", "bash"]\n')
        for member in ("/bin/zsh", "bash -c x"):
            with self.subTest(member=member):
                self.rig.foreground(claude_rows(PID, member))
                self.assertEqual(self.refused(), "Alpha is running a command; try again when it finishes")

    def test_an_invalid_helpers_setting_adds_nothing(self):
        for text in ('[send]\nhelpers = "docker"\n', '[send]\nhelpers = [1, "docker"]\n', 'send = 3\n',
                     '[send]\nhelpers = ["docker"\n'):
            with self.subTest(text=text):
                self.with_settings(text)
                self.rig.foreground(claude_rows(PID, ("docker", "docker run -i server")))
                self.refused(containing="docker is running in Alpha")

    def test_python_is_a_helper_in_any_case_and_version(self):
        # A framework build on macOS names its executable Python, with a capital P.
        for ucomm in ("Python", "python", "python3", "Python3.14", "python3.11", "PYTHON"):
            with self.subTest(ucomm=ucomm):
                self.rig.foreground(claude_rows(PID, (ucomm, "/usr/bin/python3 -m server")))
                self.sent()
        for ucomm in ("ipython", "bpython", "Pythonista", "python-editor"):
            with self.subTest(ucomm=ucomm):
                self.rig.foreground(claude_rows(PID, (ucomm, "/usr/bin/python3 -m server")))
                self.assertEqual(self.refused(), "%s is running in Alpha; finish there first" % ucomm)

    def test_an_editor_outside_the_foreground_group_does_not_refuse(self):
        self.rig.foreground(claude_rows(PID) + "\n" + row(5000, 5000, PID, "Ss", "vim"))
        self.sent()

    def test_a_line_that_does_not_parse_is_refused(self):
        self.rig.foreground(claude_rows(PID) + "\n5000 5000 %d Ss" % PID)
        self.refused(containing="cannot read what is running on Alpha's terminal")

    def test_a_stopped_or_exited_claude_is_refused(self):
        for stat, why in (("T+", "is stopped"), ("Z+", "has exited")):
            self.rig.foreground(row(4242, 4242, 4242, stat, "claude", CLAUDE_UCOMM))
            self.refused(containing="Alpha's Claude Code " + why)

    def test_a_foreground_group_led_by_another_claude_is_refused(self):
        self.rig.foreground(row(4242, 4242, 9999, "S", "claude") + "\n" + row(9999, 9999, 9999, "S+", "claude"))
        self.refused(containing="another Claude Code")

    def test_a_claude_path_is_accepted(self):
        self.rig.foreground(row(4242, 4242, 4242, "Ss+", "/home/someone/.local/bin/claude --resume x", CLAUDE_UCOMM))
        self.sent()

    def test_no_foreground_group_is_refused(self):
        self.rig.foreground(row(4242, 4242, 0, "S", "claude"))
        self.refused(containing="nothing is running in the foreground")

    def test_a_session_that_left_the_terminal_is_refused(self):
        self.rig.foreground(row(5555, 5555, 5555, "S+", "claude"))
        self.refused(containing="no longer on that terminal")

    def test_the_terminal_read_names_the_tty(self):
        self.rig.foreground(claude_rows(PID), tty="/dev/ttys009")
        self.refused(containing="no longer on that terminal")

    def test_a_registry_row_for_another_session_is_refused(self):
        self.rig.registry(session=OTHER_SID)
        self.refused(containing="no longer registered")

    def test_a_registry_row_for_the_session_on_another_process_is_refused(self):
        self.rig.registry(pid=standin.DEAD_PID)
        self.refused(containing="no longer registered")

    def test_a_missing_registry_row_is_refused(self):
        os.remove(os.path.join(self.rig.sessions, "r.json"))
        self.refused(containing="no longer registered")

    def test_the_terminal_is_checked_before_the_prompt_state(self):
        self.rig.foreground(row(4242, 4242, 4242, "S+", "/bin/zsh"))
        self.rig.registry(status="blocked")
        self.refused(containing="running zsh")

    def test_a_prompt_that_opens_while_the_text_is_typed_stops_the_return(self):
        self.rig.after_first_call({os.path.join(self.rig.sessions, "r.json"): self.rig.registry_row(status="waiting")})
        ok, reason = self.go("yes")
        self.assertFalse(ok)
        self.assertEqual(reason, "typed but not submitted: Alpha is at a prompt; answer it in its tab; check its tab")
        self.assertEqual([c["script"] for c in self.rig.calls()], [iterm.ITERM_TYPE_SCRIPT])

    def test_an_editor_that_opens_while_the_text_is_typed_stops_the_return(self):
        self.rig.after_first_call({self.rig.fg: claude_rows(PID, "vim") + "\n"})
        ok, reason = self.go("yes")
        self.assertFalse(ok)
        self.assertTrue(reason.startswith(send.TYPED + ": vim is running in Alpha"), reason)
        self.assertEqual(len(self.rig.calls()), 1)

    def test_a_failed_return_says_the_text_was_typed(self):
        self.rig.after_first_call({self.rig.fail: "0:20: execution error: no iTerm2 session on that terminal (-2700)\n"})
        ok, reason = self.go("yes")
        self.assertFalse(ok)
        self.assertEqual(reason, "typed but not submitted: no iTerm2 session on that terminal (-2700); check its tab")
        self.assertEqual(len(self.rig.calls()), 2)

    def test_iterm_not_running_is_refused_with_its_reason(self):
        with open(self.rig.fail, "w") as fh:
            fh.write("0:20: execution error: iTerm2 is not running (-2700)\n")
        ok, reason = self.go()
        self.assertFalse(ok)
        self.assertEqual(reason, "iTerm2 is not running (-2700)")
        self.assertEqual(len(self.rig.calls()), 1, "no return after a failed typing")

    def test_a_timeout_while_typing_says_the_text_may_be_typed(self):
        with mock.patch.object(iterm, "type_into_tty", return_value=(False, iterm.TIMED_OUT)), \
                mock.patch.object(iterm, "submit_tty") as submit:
            ok, reason = self.go("yes")
        self.assertFalse(ok)
        self.assertEqual(reason, "typed but not submitted: timed out talking to iTerm2; check its tab")
        submit.assert_not_called()

    def test_a_timeout_never_quotes_the_command_line(self):
        def slow(argv, **kw):
            raise subprocess.TimeoutExpired(argv, 10)
        with mock.patch.object(iterm.subprocess, "run", slow):
            ok, reason = iterm.type_into_tty("/dev/ttys007", "the secret plan")
        self.assertFalse(ok)
        self.assertEqual(reason, "timed out talking to iTerm2")

    def test_a_tty_that_is_not_a_terminal_device_never_reaches_osascript(self):
        for call in (lambda: iterm.type_into_tty("/dev/ttys1; rm -rf", "hi"),
                     lambda: iterm.submit_tty("/dev/ttys1; rm -rf"),
                     lambda: self.go(tty="/dev/ttys1; rm -rf")):
            ok, reason = call()
            self.assertFalse(ok)
            self.assertEqual(reason, "not a terminal device")
        self.assertEqual(self.rig.calls(), [])

    def test_text_that_may_not_be_sent(self):
        cases = {"": "type a message first", "   ": "type a message first", "  \t ": "one line only",
                 "two\nlines": "one line only", "a\rb": "one line only", "a\tb": "one line only",
                 "esc\x1b[201~": "one line only", "del\x7f": "one line only", "next\x85line": "one line only",
                 "sep x": "one line only", "para x": "one line only",
                 "x" * (send.MAX_LEN + 1): "too long"}
        for text, why in cases.items():
            with self.subTest(text=repr(text[:12])):
                self.refused(text, containing=why)

    def test_the_limit_itself_is_allowed(self):
        self.sent("x" * send.MAX_LEN)

    def test_accented_and_wide_text_is_allowed(self):
        self.assertEqual(self.sent("déjà vu 日本語 🙂")[0]["argv"][2], "déjà vu 日本語 🙂")


class Terminal(unittest.TestCase):
    PS_CLAUDE = """ 37482 46022 46022 S+   caffeinate       caffeinate -i -t 300
 45743 45743 46022 Ss   bash             /opt/homebrew/bin/bash -c sleep 9
 46022 46022 46022 R+   2.1.330          claude --resume x
 46119 46022 46022 S+   python3.11       /opt/tools/venv/bin/python -m server
 46120 46022 46022 S+   vim              vim /tmp/claude-prompt.md
"""
    PS_SHELL_AFTER_CLAUDE = """ 45743 45743 45743 Ss+  bash             -bash
 46022 46022 45743 T    2.1.330          claude
"""
    PS_SPACES = " 700 700 700 S+ claude /Applications/My App.app/Contents/MacOS/claude --x\n"

    def test_the_leader_and_the_other_members_of_the_foreground_group(self):
        term = send.parse_terminal(self.PS_CLAUDE)
        self.assertEqual(term["pids"], {37482, 45743, 46022, 46119, 46120})
        self.assertFalse(term["bad"])
        fg = term["fg"]
        self.assertEqual((fg["leader"], fg["stat"], fg["command"]), (46022, "R+", "claude --resume x"))
        self.assertEqual(fg["members"], [(37482, "caffeinate", "caffeinate -i -t 300"),
                                         (46119, "python3.11", "/opt/tools/venv/bin/python -m server"),
                                         (46120, "vim", "vim /tmp/claude-prompt.md")])
        self.assertEqual(send.foreign_member(fg["members"]), "vim")

    def test_a_shell_at_its_prompt(self):
        fg = send.parse_terminal(self.PS_SHELL_AFTER_CLAUDE)["fg"]
        self.assertEqual((fg["leader"], fg["command"], fg["members"]), (45743, "-bash", []))

    def test_a_command_with_spaces_stays_whole(self):
        fg = send.parse_terminal(self.PS_SPACES)["fg"]
        self.assertEqual(fg["command"], "/Applications/My App.app/Contents/MacOS/claude --x")

    def test_nothing_in_the_foreground(self):
        self.assertIsNone(send.parse_terminal("")["fg"])
        self.assertIsNone(send.parse_terminal(" 12 12 0 Ss bash -bash\n")["fg"])
        self.assertIsNone(send.parse_terminal("garbage\n")["fg"])
        self.assertTrue(send.parse_terminal("garbage\n")["bad"])
        self.assertEqual(send.parse_terminal(" 12 12 0 Ss bash -bash\n")["pids"], {12})


def all_nodes(nodes):
    for n in nodes:
        yield n
        yield from all_nodes(n.children)


class Rows(Fleet):
    """What each kind of row carries for `t`: the session its own data came from, set where it is read."""

    def tabs(self):
        recs = data.build_records(self.paths, standin.NOW, [], ppids=self.ppids)
        sections, stale = data.classify(recs, standin.NOW, 24 * 3600, True)
        view = data.build_view(sections, standin.NOW, 21, stale)
        return views.build_tabs(view, stale, standin.NOW)[0]

    def one(self, nodes, pick, what):
        found = [n for n in all_nodes(nodes) if pick(n)]
        self.assertEqual(len(found), 1, "%s: %s" % (what, [n.key for n in found]))
        return found[0]

    def family(self, helper_name="wt-helper"):
        """A session, and a helper of it with a status file of its own."""
        parent, helper = sid(), sid()
        self.reg("Alpha", parent, cwd=self.folder)
        self.reg(helper_name, helper, pid=standin.CHILD_PID, cwd=self.folder)
        self.status_file("a.json", "Alpha", parent, questions=[{"q": "mine?", "id": "q-1"}], upcoming=[todo("my item")])
        self.status_file("h.json", helper_name, helper, questions=[{"q": "the helper's?", "id": "q-1"}],
                         remind=["the helper's reminder"])
        return parent, helper

    def test_session_rows_carry_their_own_session(self):
        parent, helper = self.family()
        needs, _todos, sessions = self.tabs()
        mine = ((parent, "Alpha", True),)
        self.assertEqual(self.one(needs, lambda n: n.key == rowkeys.needs(parent), "the Needs row").tell, mine)
        self.assertEqual(self.one(sessions, lambda n: n.key == rowkeys.ses(parent), "the Sessions row").tell, mine)

    def test_helper_rows_carry_the_helper_and_never_its_parent(self):
        parent, helper = self.family()
        with open(os.path.join(self.paths["sessions"], "%s.json" % helper)) as fh:
            row = json.load(fh)
        with open(os.path.join(self.paths["sessions"], "%s.json" % helper), "w") as fh:
            json.dump(dict(row, status="waiting"), fh)
        needs, _todos, sessions = self.tabs()
        its = ((helper, "wt-helper", True),)
        self.assertEqual(self.one(sessions, lambda n: n.key == rowkeys.ses(parent, helper), "the helper line").tell, its)
        self.assertEqual(self.one(needs, lambda n: "stuck on a prompt" in n.head.plain and n.helper, "the stuck line").tell, its)
        self.assertEqual(self.one(needs, lambda n: "the helper's?" in n.head.plain and not n.children, "its question").tell, its)
        self.assertEqual(self.one(needs, lambda n: "the helper's reminder" in n.head.plain, "its reminder").tell, its)

    def test_a_helper_whose_name_cleans_to_nothing_is_still_the_helper(self):
        parent, helper = self.family(helper_name="\x1b")
        needs, _todos, sessions = self.tabs()
        its = ((helper, "", True),)
        for node in (self.one(sessions, lambda n: n.key == rowkeys.ses(parent, helper), "the helper line"),
                     self.one(needs, lambda n: "the helper's?" in n.head.plain and not n.children, "its question"),
                     self.one(needs, lambda n: "the helper's reminder" in n.head.plain, "its reminder")):
            self.assertEqual(node.tell, its, node.key)
            self.assertNotIn(parent, [t[0] for t in node.tell])

    def test_a_question_row_is_keyed_by_who_asked_and_which_question_never_by_its_place(self):
        parent, helper = self.family()
        needs = self.tabs()[0]
        mine = self.one(needs, lambda n: "mine?" in n.head.plain and not n.children, "the session's question")
        its = self.one(needs, lambda n: "the helper's?" in n.head.plain and not n.children, "the helper's question")
        self.assertEqual(mine.key, rowkeys.question(parent, parent, "q-1"))
        self.assertEqual(its.key, rowkeys.question(parent, helper, "q-1"))
        self.assertEqual((mine.question, its.question), ((("s", parent), ("id", "q-1")), (("s", helper), ("id", "q-1"))))
        self.assertEqual(mine.tell, ((parent, "Alpha", True),))
        # The session's own question clears: the helper's keeps its key, so the cursor cannot slide onto it.
        self.status_file("a.json", "Alpha", parent, upcoming=[todo("my item")])
        keys = [n.key for n in all_nodes(self.tabs()[0])]
        self.assertIn(its.key, keys)
        self.assertNotIn(mine.key, keys)

    def test_item_rows_carry_every_session_that_reported_them(self):
        parent, helper = self.family()
        other = sid()
        self.reg("Beta", other, pid=os.getppid(), cwd=self.mkdir("elsewhere"))
        self.status_file("b.json", "Beta", other, upcoming=[todo("my item")])
        needs, todos, _sessions = self.tabs()
        shared = self.one(todos, lambda n: n.todo and "my item" in n.head.plain, "the shared to-do")
        self.assertEqual(sorted(shared.tell), sorted([(parent, "Alpha", True), (other, "Beta", True)]))
        under = {n.session: n.tell for n in all_nodes(needs) if n.todo and "my item" in n.head.plain}
        self.assertEqual(under, {"Alpha": ((parent, "Alpha", True),), "Beta": ((other, "Beta", True),)})
        reminder = self.one(todos, lambda n: n.todo and "the helper's reminder" in n.head.plain, "the reminder")
        self.assertEqual(reminder.tell, ((helper, "wt-helper", True),))

    def test_rows_of_sessions_that_are_not_running_say_so(self):
        gone, stale = sid(), sid()
        self.status_file("gone.json", "Left", gone, updated=standin.iso(-9 * 86400), upcoming=[todo("left behind")])
        self.reg_old("Old", stale)
        needs, todos, sessions = self.tabs()
        self.assertEqual(self.one(needs, lambda n: n.session == "Left" and n.children, "the Needs row").tell,
                         ((gone, "Left", False),))
        for tab in (needs, todos):
            # A file with no registry row behind it has no record that carries its ID: nobody owns the item.
            self.assertEqual(self.one(tab, lambda n: n.todo and "left behind" in n.head.plain, "its item").tell,
                             ((None, "Left", False),))
        self.assertEqual(self.one(sessions, lambda n: n.key.startswith("stale:") and "Old" in n.head.plain, "the stale row").tell,
                         ((stale, "Old", False),))

    def test_an_unattached_helper_carries_its_own_session(self):
        h = sid()
        self.reg("wt-loose", h, pid=standin.PARENT_PID)
        sessions = self.tabs()[2]
        self.assertEqual(self.one(sessions, lambda n: n.key.startswith("orph:"), "the orphan").tell, ((h, "wt-loose", True),))

    def test_headers_carry_nothing(self):
        self.family()
        for tab in self.tabs():
            for n in all_nodes(tab):
                self.assertEqual(bool(n.tell), not n.section, n.key)


class Generated(Tree):
    """Boards made at random, and for each one what is true of it, kept apart from what the board
    works out: who wrote each question and item, and which terminal each session is on."""

    FOLDERS = ("/work/one", "/work/two")
    TOKEN = re.compile(r"\b(?:ask|item|note|both)-[a-z0-9]+-\d+\b")

    @classmethod
    def setUpClass(cls):
        cls.sleepers = [subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"]) for _ in range(4)]
        cls.live = [standin.PARENT_PID, os.getpid(), os.getppid()] + [p.pid for p in cls.sleepers]

    @classmethod
    def tearDownClass(cls):
        for p in cls.sleepers:
            p.kill()
            p.wait()

    def build(self, rng):
        """Write one board's files. Returns (ppids, jump, the process and tty of each session ID that
        is running in an iTerm2 tab, the session IDs that wrote each text token, for each top-level
        session ID its family: itself and its helpers, and the session IDs whose own status file a
        file that names no ID may have displaced: the board keeps one file per session, so what such a
        session wrote may not be on the board at all)."""
        for d in ("sessions", "status"):
            for f in os.listdir(self.paths[d]):
                os.remove(os.path.join(self.paths[d], f))
        pids = list(self.live)
        rng.shuffle(pids)
        ppids, ttys, sendable, allowed, people, family = {}, {}, {}, {}, [], {}

        def add(tag, name, parent=None, stopped=False, old=False):
            session = None if rng.random() < 0.15 else "%s-%s" % (tag, sid())
            pid = standin.DEAD_PID if stopped or not pids else pids.pop()
            age = 9 * 86400 if old else 60
            with open(os.path.join(self.paths["sessions"], "%s.json" % tag), "w") as fh:
                json.dump({"name": name, "sessionId": session, "pid": pid, "kind": "interactive",
                           "cwd": rng.choice(self.FOLDERS), "status": rng.choice(("idle", "busy", "waiting")),
                           "statusUpdatedAt": standin.ms(-age), "updatedAt": standin.ms(-age)}, fh)
            if pid != standin.DEAD_PID:
                if parent is not None:
                    ppids[pid] = parent["pid"]
                if rng.random() < 0.8:
                    ttys[pid] = "/dev/ttys%03d" % (100 + len(ttys))
                    if session:
                        sendable[session] = (pid, ttys[pid])
            person = {"tag": tag, "name": name, "sid": session, "pid": pid}
            people.append(person)
            if session:
                family.setdefault((parent or person)["sid"], set()).add(session)
            return person

        tops = [add("t%d" % i, rng.choice(("Alpha", "Alpha", "Beta", "wt-loose")), stopped=rng.random() < 0.25,
                    old=rng.random() < 0.3) for i in range(rng.randint(2, 4))]
        # A helper's report is read through its parent's row. An unattached helper has no row, and two
        # registry rows with one name and no ID are one session to the board, so neither gets helpers
        # here: that keeps "what was written, and under whom" the same as "what the board was given".
        running = [t for t in tops if t["pid"] != standin.DEAD_PID and t["name"] != "wt-loose" and t["sid"]]
        for i in range(rng.randint(0, 3) if running else 0):
            add("h%d" % i, rng.choice(("wt-h", "wt-h", "\x1b", "Alpha")), parent=rng.choice(running))
        # A session that left only its status file.
        ghosts = [{"tag": "g0", "name": rng.choice(("Alpha", "Gone")), "sid": "g0-" + sid(), "pid": None}] \
            if rng.random() < 0.5 else []
        shared = ["both-%d-0" % k for k in range(2)]
        owned, unowned = [], set()
        for who in people + ghosts:
            if rng.random() < 0.2:
                continue
            # "own": the file names its writer's session ID. Otherwise it names none, and nothing in it
            # says which session of that name wrote it.
            own = rng.random() < 0.7 and who["sid"] is not None
            doc = {"session": who["name"], "updated": standin.iso(-9 * 86400 if who in ghosts else -60)}
            if own:
                doc["sessionId"] = who["sid"]
                owned.append(who)
            else:
                unowned.add(who["name"])
            texts = {kind: ["%s-%s-%d" % (kind, who["tag"], n) for n in range(rng.randint(0, 2))]
                     for kind in ("ask", "item", "note")}
            texts["item"] += [t for t in shared if rng.random() < 0.5]
            doc["questions"] = [{"q": t, "id": "q%d" % n} if rng.random() < 0.5 else t for n, t in enumerate(texts["ask"])]
            doc["upcoming"] = [todo(t) for t in texts["item"]]
            doc["remind"] = texts["note"]
            for t in texts["ask"] + texts["item"] + texts["note"]:
                allowed.setdefault(t, set())
                if own:
                    allowed[t].add(who["sid"])
            with open(os.path.join(self.paths["status"], "%s.json" % who["tag"]), "w") as fh:
                json.dump(doc, fh)
        jump = {"ttys": ttys, "iterm": set(ttys.values()), "err": None}
        return ppids, jump, sendable, allowed, family, {w["sid"] for w in owned if w["name"] in unowned}

    def row_owners(self, node, allowed, family):
        """(the session IDs a row may send to, the ones it must offer when they can be typed into), from
        what the row shows: the writers of the question or item it prints, else the session its key
        names (a row keyed by a name names none). A task under a session's Needs-you row is that
        family's copy of the item, so it must offer only the writers in that family."""
        parts = node.key.split(":")
        tokens = self.TOKEN.findall(node.head.plain)
        if not tokens:
            last = max(i for i, part in enumerate(parts) if part in ("s", "n"))
            named = {parts[last + 1]} if parts[last] == "s" else set()
            return named, named
        self.assertEqual(len(tokens), 1, node.head.plain)
        wrote = allowed[tokens[0]]
        if parts[0] == "needs" and node.todo:
            return wrote, wrote & family.get(parts[2], set()) if parts[1] == "s" else set()
        return wrote, wrote

    def test_t_on_any_row_refuses_or_reaches_only_the_sessions_that_rows_own_data_names(self):
        sent = refused = picked = 0
        for seed in range(300):
            rng = random.Random(seed)
            ppids, jump, sendable, allowed, family, displaced = self.build(rng)
            recs = data.build_records(self.paths, standin.NOW, [], ppids=ppids)
            sections, stale = data.classify(recs, standin.NOW, 24 * 3600, True)
            snap = fapp.Snapshot(sections, stale, standin.NOW, [], 21, jump, config.Groups(), None, None,
                                 resume.held_map(recs))
            for grouping, todo_group in ((None, None), (snap.grouping, "time"), (snap.grouping, "folder")):
                tabs = views.build_tabs(snap.view, snap.stale, snap.now, grouping=grouping, todo_group=todo_group,
                                        folders=snap.grouping)[0]
                for tab in tabs:
                    nodes = list(all_nodes(tab))
                    keys = [n.key for n in nodes]
                    self.assertEqual(len(set(keys)), len(keys), "seed %d: two rows share a key" % seed)
                    for node in nodes:
                        where = "seed %d, row %s (%s)" % (seed, node.key, node.head.plain)
                        choices = snap.send_choices(node)
                        if node.section:
                            self.assertEqual(choices, [], where)
                            continue
                        owners, due = self.row_owners(node, allowed, family)
                        reached = {}
                        for c in choices:
                            self.assertEqual(c["tty"] is None, c["reason"] is not None, where)
                            if c["tty"] is not None:
                                reached[c["sid"]] = (c["rec"]["pid"], c["tty"])
                                self.assertEqual(c["rec"]["sessionId"], c["sid"], where)
                        # Never a session the row's own data does not name, and never another's terminal.
                        self.assertLessEqual(set(reached), owners, where)
                        for s, there in reached.items():
                            self.assertEqual(there, sendable[s], where)
                        # And nothing held back: every named session that can be typed into is offered.
                        self.assertLessEqual({s for s in due if s in sendable and s not in displaced},
                                             set(reached), where)
                        sent += len(reached) == 1 and len(choices) == 1
                        picked += len(choices) > 1
                        refused += not reached
        # The boards exercised each outcome many times over; a generator that made none would prove nothing.
        self.assertGreater(min(sent, refused, picked), 200, (sent, refused, picked))


class Board(AppWorld):
    """`t` on the board, with the fake commands under it. Every row is reached with the real cursor."""

    TTY2, TTY3, TTY4 = "/dev/ttys098", "/dev/ttys097", "/dev/ttys096"

    def setUp(self):
        super().setUp()
        self.ppids = dict(standin.PPIDS)
        self.extra_ttys = {}
        self.rig = Rig()
        self.rig.start(self.root, standin.PARENT_PID, TTY)
        os.remove(os.path.join(self.rig.sessions, "r.json"))     # the board's own registry rows stand in
        self.s = sid()
        self.reg("Live One", self.s, pid=standin.PARENT_PID, cwd=self.folder)
        self.status_file("live.json", "Live One", self.s)
        self.addCleanup(self.rig.stop)

    def status_file(self, fname, name, session, what="send the form", **more):
        doc = {"session": name, "updated": standin.iso(-60), "upcoming": [todo(what)] if what else []}
        if session is not None:
            doc["sessionId"] = session
        with open(os.path.join(self.paths["status"], fname), "w") as fh:
            json.dump(dict(doc, **more), fh)

    def snapshot(self):
        recs = data.build_records(self.paths, standin.NOW, [], ppids=self.ppids)
        sections, stale = data.classify(recs, standin.NOW, 24 * 3600, True)
        ttys = {standin.PARENT_PID: TTY, **self.extra_ttys}
        jump = {"ttys": ttys, "iterm": set(ttys.values()), "err": None}
        groups, bad = config.load_groups()
        return fapp.Snapshot(sections, stale, standin.NOW, [], 21, jump, groups, bad, None, resume.held_map(recs))

    def proc(self, parent=None):
        """The pid of a live process this test owns, standing in for a session's Claude process; with
        `parent`, a helper started by that pid."""
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        if parent is not None:
            self.ppids[p.pid] = parent
        return p.pid

    def reg_status(self, status, session=None):
        path = os.path.join(self.paths["sessions"], "%s.json" % (session or self.s))
        with open(path) as fh:
            row = json.load(fh)
        row["status"] = status
        with open(path, "w") as fh:
            json.dump(row, fh)

    def drive_tab(self, key, body):
        async def go():
            app = self.app()
            async with app.run_test(size=(120, 30)) as pilot:
                await boot(app, pilot)
                await settle(pilot, lambda: app.resume_data is not None, "the resume data to load")
                await pilot.press(key)
                await settle(pilot, lambda: app.active == int(key) - 1, "tab " + key)
                await body(app, pilot)
        asyncio.run(go())

    def drive_needs(self, body):
        self.drive_tab("1", body)

    def screen_name(self, app):
        return type(app.screen).__name__

    def box(self, app, part):
        """One line of the send box: to-name, to-where, to-folder, to-about or problem."""
        return str(app.screen.query_one("#" + part, Static).render())

    def problem(self, app):
        return self.box(app, "problem")

    async def open_box(self, app, pilot):
        await pilot.press("t")
        await settle(pilot, lambda: self.screen_name(app) == "SendScreen", "the send box")

    async def send_text(self, app, pilot, text):
        await pilot.press(*text)
        await pilot.press("enter")

    def cursor_text(self, app):
        """What the highlighted lines say: the row the user sees the cursor on."""
        return " ".join(line.plain.strip() for key, line in app.current._lines if key == app.current.cursor)

    async def walk_to(self, app, pilot, pick, what):
        """Open every row, then move the cursor from the top row down, one arrow key at a time, onto the
        first row pick() takes."""
        app.current.set_all(True)
        app.current.move_to(app.current._order[0])
        self.assertEqual(len(set(app.current._order)), len(app.current._order), "two rows share a key")
        for _ in range(len(app.current._order)):
            node = app.current.current()
            if node is not None and pick(node):
                self.assertIn(node.head.plain.strip().split("\n")[0], self.cursor_text(app), "the cursor is drawn elsewhere")
                return node
            await pilot.press("down")
        self.fail("no row for " + what)

    async def refused(self, app, pilot, pick, what, expect):
        """t on the row pick() takes says `expect` in the footer and opens nothing."""
        await self.walk_to(app, pilot, pick, what)
        app.status_text = ""
        await pilot.press("t")
        await settle(pilot, lambda: bool(app.status_text), "a footer for " + what)
        self.assertEqual(app.status_text, expect, what)
        self.assertEqual(self.screen_name(app), "Screen", what)

    async def box_sends(self, app, pilot, what, name, folder, pid, tty):
        """The open send box names `name` on `tty` in `folder`, and the text typed in it lands on `tty`."""
        self.assertEqual(self.screen_name(app), "SendScreen", "%s: %s" % (what, app.status_text))
        self.assertEqual(self.box(app, "to-name"), "Tell " + name, what)
        self.assertTrue(self.box(app, "to-where").startswith("to %s · " % tty[len("/dev/"):]), self.box(app, "to-where"))
        self.assertTrue(self.box(app, "to-folder").endswith(os.sep + folder), "%s: the folder line says %s"
                        % (what, self.box(app, "to-folder")))
        self.aim_rig_at(pid, tty)
        before = len(self.rig.calls())
        app.status_text = ""
        await self.send_text(app, pilot, "for " + what)
        await settle(pilot, lambda: "sent to " + name in (app.status_text or ""), "the footer for " + what)
        typed, submitted = self.rig.calls()[before:]
        self.assertEqual(typed["argv"], ["-", tty, "for " + what])
        self.assertEqual(submitted["argv"], ["-", tty])

    async def tells(self, app, pilot, pick, what, name, folder, pid, tty):
        """t on the row pick() takes opens the box for `name` in `folder`, and the text lands on `tty`."""
        await self.walk_to(app, pilot, pick, what)
        app.status_text = ""
        await pilot.press("t")
        await settle(pilot, lambda: self.screen_name(app) == "SendScreen" or app.status_text, "the send box for " + what)
        await self.box_sends(app, pilot, what, name, folder, pid, tty)

    def add_second(self, name, cwd_name, what="send the form", **more):
        """A second live session on the test runner's parent process, in its own iTerm2 tab."""
        other = sid()
        folder = self.mkdir(cwd_name)
        self.reg(name, other, pid=os.getppid(), cwd=folder)
        self.status_file("second.json", name, other, what, **more)
        self.extra_ttys[os.getppid()] = self.TTY2
        return other, folder

    def aim_rig_at(self, pid, tty):
        """Make the fake terminal read show `pid`'s Claude Code alone on `tty`, and nothing on any other."""
        self.rig.pid, self.rig.tty_path = pid, tty
        self.rig.foreground(claude_rows(pid), tty=tty)

    def two_named_alike(self):
        """Two running sessions named Live One, in different folders and tabs. Each has its own status
        line, question and item, which is how a test tells their rows apart."""
        self.status_file("live.json", "Live One", self.s, "first item", questions=["first question?"],
                         working_on="first work")
        other, _ = self.add_second("Live One", "elsewhere", "second item", questions=["second question?"],
                                   working_on="second work")
        return other

    FIRST = (standin.PARENT_PID, TTY)

    @property
    def second(self):
        return os.getppid(), self.TTY2

    # ---- the box

    def test_t_types_a_message_and_enter_sends_it(self):
        async def body(app, pilot):
            await self.open_box(app, pilot)
            self.assertEqual(self.box(app, "to-name"), "Tell Live One")
            self.assertEqual(self.box(app, "to-where"), "to %s · %s" % (TTY[len("/dev/"):], self.s[:8]))
            self.assertTrue(self.box(app, "to-folder").endswith(os.sep + "work"))
            await self.send_text(app, pilot, "hello there")
            await settle(pilot, lambda: "sent to Live One" in (app.status_text or ""), "the footer")
            self.assertNotEqual(self.screen_name(app), "SendScreen")
        self.drive_needs(body)
        typed, submitted = self.rig.calls()
        self.assertEqual(typed["argv"], ["-", TTY, "hello there"])
        self.assertEqual(submitted["argv"], ["-", TTY])

    def test_esc_cancels_and_sends_nothing(self):
        async def body(app, pilot):
            await self.open_box(app, pilot)
            await pilot.press(*"never sent")
            await pilot.press("escape")
            await settle(pilot, lambda: self.screen_name(app) != "SendScreen")
            self.assertNotIn("sent to", app.status_text or "")
        self.drive_needs(body)
        self.assertEqual(self.rig.calls(), [])

    def test_an_empty_message_is_refused_in_the_box(self):
        async def body(app, pilot):
            await self.open_box(app, pilot)
            await pilot.press("enter")
            await settle(pilot, lambda: "type a message first" in self.problem(app))
            self.assertEqual(self.screen_name(app), "SendScreen")
        self.drive_needs(body)
        self.assertEqual(self.rig.calls(), [])

    def test_a_refusal_shows_in_the_box_and_keeps_the_text(self):
        self.rig.foreground(row(standin.PARENT_PID, standin.PARENT_PID, standin.PARENT_PID, "S+", "/bin/zsh"))

        async def body(app, pilot):
            await self.open_box(app, pilot)
            await self.send_text(app, pilot, "rm everything")
            await settle(pilot, lambda: "running zsh, not Claude Code" in self.problem(app))
            self.assertEqual(self.screen_name(app), "SendScreen")
            self.assertEqual(app.screen.query_one("#message", Input).value, "rm everything")
            self.assertNotIn("sent to", app.status_text or "")
        self.drive_needs(body)
        self.assertEqual(self.rig.calls(), [])

    def test_a_session_that_went_to_a_prompt_after_the_last_refresh_is_refused(self):
        async def body(app, pilot):
            await self.open_box(app, pilot)
            self.reg_status("blocked")     # the board's snapshot still says idle
            await self.send_text(app, pilot, "yes")
            await settle(pilot, lambda: "is at a prompt; answer it in its tab" in self.problem(app))
        self.drive_needs(body)
        self.assertEqual(self.rig.calls(), [])

    def test_typed_but_not_submitted_clears_the_box_and_says_so(self):
        path = os.path.join(self.paths["sessions"], "%s.json" % self.s)
        with open(path) as fh:
            registered = json.load(fh)
        self.rig.after_first_call({path: json.dumps(dict(registered, status="waiting"))})

        async def body(app, pilot):
            await self.open_box(app, pilot)
            await self.send_text(app, pilot, "yes")
            await settle(pilot, lambda: "typed but not submitted" in self.problem(app))
            self.assertIn("check its tab", self.problem(app))
            self.assertEqual(app.screen.query_one("#message", Input).value, "")
            self.assertFalse(app.screen.sending)
        self.drive_needs(body)
        self.assertEqual(len(self.rig.calls()), 1)

    def test_a_pasted_line_break_is_refused_not_trimmed(self):
        async def body(app, pilot):
            await self.open_box(app, pilot)
            box = app.screen.query_one("#message", Input)
            await pilot.press(*"typed")
            box.post_message(events.Paste("  \n"))
            await settle(pilot, lambda: "one line only" in self.problem(app))
            self.assertEqual(box.value, "typed")
            box.post_message(events.Paste(" one clean line"))
            await settle(pilot, lambda: box.value == "typed one clean line", "the clean paste")
        self.drive_needs(body)

    def test_esc_and_a_second_enter_wait_while_a_send_is_in_flight(self):
        release, calls = threading.Event(), []

        def slow(name, pid, sid_, tty, text, paths):
            calls.append(text)
            release.wait(10)
            return True, ""

        async def body(app, pilot):
            await self.open_box(app, pilot)
            await self.send_text(app, pilot, "once")
            await settle(pilot, lambda: calls and "sending" in self.problem(app), "the send to start")
            await pilot.press("escape")
            await pilot.press("enter")
            await pilot.pause(0.2)   # asserts a non-event: nothing signals that the box ignored the keys
            self.assertEqual(self.screen_name(app), "SendScreen")
            self.assertEqual(calls, ["once"])
            release.set()
            await settle(pilot, lambda: "sent to Live One" in (app.status_text or ""), "the footer")
        with mock.patch.object(send, "deliver", slow):
            self.drive_needs(body)

    def test_an_error_while_sending_unlocks_the_box_without_quoting_the_text(self):
        def broken(*args):
            raise RuntimeError("osascript - /dev/ttys099 the secret plan")

        async def body(app, pilot):
            await self.open_box(app, pilot)
            await self.send_text(app, pilot, "the secret plan")
            await settle(pilot, lambda: "could not send" in self.problem(app))
            self.assertNotIn("secret", self.problem(app))
            self.assertFalse(app.screen.sending)
            await pilot.press("escape")
            await settle(pilot, lambda: self.screen_name(app) != "SendScreen", "Esc to close the box")
        with mock.patch.object(send, "deliver", broken):
            self.drive_needs(body)

    def test_the_demo_only_says_what_t_would_do(self):
        async def body(app, pilot):
            with mock.patch.dict(os.environ, {"FLEETWATCH_DEMO": "1"}):
                await pilot.press("t")
                await settle(pilot, lambda: "demo: t would send to Live One" in (app.status_text or ""))
            self.assertNotEqual(self.screen_name(app), "SendScreen")
        self.drive_needs(body)
        self.assertEqual(self.rig.calls(), [])

    def test_t_on_a_session_outside_iterm_says_so(self):
        async def body(app, pilot):
            app.snapshot.jump["iterm"] = set()
            await pilot.press("t")
            await settle(pilot, lambda: "not in an iTerm2 tab" in (app.status_text or ""))
            self.assertNotEqual(self.screen_name(app), "SendScreen")
        self.drive_needs(body)
        self.assertEqual(self.rig.calls(), [])

    def test_t_on_a_row_about_no_session_says_what_it_works_on(self):
        async def body(app, pilot):
            await self.refused(app, pilot, lambda n: n.section, "a section header",
                               "t works on a session, question or to-do row")
        self.drive_tab("3", body)
        self.assertEqual(self.rig.calls(), [])

    def test_help_and_binding_list_the_key(self):
        self.assertTrue(any(keys == "t" for keys, _ in fapp.HELP_KEYS))
        self.assertTrue(any(b.key == "t" and b.action == "tell" for b in fapp.FleetwatchApp.BINDINGS))

    # ---- which session a row is

    def test_two_sessions_of_one_name_each_tell_their_own_on_the_sessions_tab(self):
        self.two_named_alike()

        def session(work):
            return lambda n: n.session == "Live One" and not n.helper and any(work in t.plain for _l, t in n.body)

        async def body(app, pilot):
            await self.tells(app, pilot, session("second work"), "the second row", "Live One", "elsewhere", *self.second)
            await self.tells(app, pilot, session("first work"), "the first row", "Live One", "work", *self.FIRST)
        self.drive_tab("3", body)
        self.assertEqual(len(self.rig.calls()), 4)

    def test_two_sessions_of_one_name_each_tell_their_own_on_the_needs_tab(self):
        other = self.two_named_alike()

        def head(question):
            return lambda n: n.children and any(question in c.head.plain for c in n.children)

        def line(text):
            return lambda n: not n.children and text in n.head.plain

        async def body(app, pilot):
            await self.tells(app, pilot, head("second question"), "the second row", "Live One", "elsewhere", *self.second)
            await self.tells(app, pilot, head("first question"), "the first row", "Live One", "work", *self.FIRST)
            await self.tells(app, pilot, line("second question"), "the second question", "Live One", "elsewhere",
                             *self.second)
            await self.tells(app, pilot, line("first question"), "the first question", "Live One", "work", *self.FIRST)
            # Each session's item sits under that session's own row, and goes to it.
            held = {n.sid: [c.head.plain for c in n.children if c.todo] for n in app.current.nodes}
            self.assertEqual({k: len(v) for k, v in held.items()}, {self.s: 1, other: 1}, held)
            await self.tells(app, pilot, line("second item"), "the second item", "Live One", "elsewhere", *self.second)
            await self.tells(app, pilot, line("first item"), "the first item", "Live One", "work", *self.FIRST)
        self.drive_needs(body)
        self.assertEqual(len(self.rig.calls()), 12)

    def test_a_row_with_no_session_id_is_refused(self):
        os.remove(os.path.join(self.paths["sessions"], "%s.json" % self.s))
        with open(os.path.join(self.paths["sessions"], "bare.json"), "w") as fh:
            json.dump({"name": "Live One", "sessionId": None, "pid": standin.PARENT_PID, "kind": "interactive",
                       "cwd": self.folder, "status": "idle", "statusUpdatedAt": standin.ms(-60),
                       "updatedAt": standin.ms(-60)}, fh)
        self.status_file("live.json", "Live One", None, questions=["which one?"])
        unknown = "cannot tell which session this row is"

        async def body(app, pilot):
            self.assertIsNotNone(app.snapshot.target("Live One")[0], "Enter still finds it by name")
            await self.refused(app, pilot, lambda n: n.session == "Live One" and n.children, "the row", unknown)
            await self.refused(app, pilot, lambda n: "which one?" in n.head.plain, "its question", unknown)
            await self.refused(app, pilot, lambda n: n.todo and "send the form" in n.head.plain, "its item", unknown)
            await pilot.press("3")
            await settle(pilot, lambda: app.active == 2, "the Sessions tab")
            await self.refused(app, pilot, lambda n: n.session == "Live One", "its Sessions row", unknown)
        self.drive_needs(body)
        self.assertEqual(self.rig.calls(), [])

    def test_the_target_is_found_by_id_and_a_name_never_finds_one(self):
        # The only session named Live One is running: an ID nobody has must still not find it by its name.
        snap = self.snapshot()
        self.assertEqual(snap.records["Live One"]["sessionId"], self.s)
        for sid_ in (sid(), "Live One"):           # one the board never saw, and a name
            self.assertEqual(snap.send_target(sid_, "Live One"), (None, "Live One is not running", None))
        old = sid()
        self.reg("Live One", old, pid=standin.DEAD_PID)
        snap = self.snapshot()
        tty, reason, rec = snap.send_target(self.s, "x")
        self.assertEqual((tty, reason, rec["sessionId"], rec["pid"]), (TTY, None, self.s, standin.PARENT_PID))
        for sid_ in (None, "", 7, ("s", self.s)):
            self.assertEqual(snap.send_target(sid_, "Live One"), (None, "cannot tell which session this row is", None))
        self.assertEqual(snap.send_target(old, "Live One"), (None, "Live One is not running", None))    # it exited
        # A row drawn as not running refuses even when its ID is a running session's.
        self.assertEqual(snap.send_target(self.s, "Live One", False), (None, "Live One is not running", None))
        # Two records under one ID: nothing says which one the row meant.
        snap.send_records[self.s].append(dict(snap.send_records[self.s][0]))
        self.assertEqual(snap.send_target(self.s, "x"), (None, "cannot tell which session this row is", None))

    def test_a_task_of_an_exited_session_is_refused_beside_a_live_namesake(self):
        old = sid()
        self.reg("Live One", old, pid=standin.DEAD_PID, cwd=self.mkdir("old"))
        self.status_file("old.json", "Live One", old, "the old reminder")

        async def body(app, pilot):
            await self.refused(app, pilot, lambda n: n.todo and "the old reminder" in n.head.plain, "the old item",
                               "Live One is not running")
            await self.tells(app, pilot, lambda n: n.todo and "send the form" in n.head.plain, "the live item",
                             "Live One", "work", *self.FIRST)
            await pilot.press("2")
            await settle(pilot, lambda: app.active == 1, "the to-dos tab")
            await self.refused(app, pilot, lambda n: n.todo and "the old reminder" in n.head.plain,
                               "the old item on the to-dos tab", "Live One is not running")
            await pilot.press("3")
            await settle(pilot, lambda: app.active == 2, "the Sessions tab")
            await self.refused(app, pilot, lambda n: n.sid == old, "the exited row", "Live One is not running")
        self.drive_needs(body)
        self.assertEqual(len(self.rig.calls()), 2)

    def test_a_task_of_a_session_that_left_only_its_status_file_is_refused_beside_a_live_namesake(self):
        self.status_file("old.json", "Live One", sid(), "the old reminder", updated=standin.iso(-9 * 86400))

        async def body(app, pilot):
            rows = [n for n in app.current.nodes if n.session == "Live One"]
            self.assertEqual(len(rows), 1, "the item sits under the live session's row")
            await self.refused(app, pilot, lambda n: n.todo and "the old reminder" in n.head.plain, "the old item",
                               "Live One is not running")
            await self.tells(app, pilot, lambda n: n.todo and "send the form" in n.head.plain, "the live item",
                             "Live One", "work", *self.FIRST)
        self.drive_needs(body)
        self.assertEqual(len(self.rig.calls()), 2)

    def test_t_on_a_session_that_ended_says_so_and_opens_nothing(self):
        os.remove(os.path.join(self.paths["sessions"], "%s.json" % self.s))
        s, _ = self.transcript("Live One")
        self.status_file("live.json", "Live One", s)

        async def body(app, pilot):
            await self.refused(app, pilot, lambda n: n.session == "Live One" and n.children, "the row",
                               "Live One is not running")
            await self.refused(app, pilot, lambda n: n.todo is not None, "its item", "Live One is not running")
            await pilot.press("enter")
            await settle(pilot, lambda: self.screen_name(app) == "ReopenScreen", "Enter's reopen offer")
        self.drive_needs(body)
        self.assertEqual(self.rig.calls(), [])

    def test_a_session_that_ended_and_left_no_session_id_is_refused_as_not_running(self):
        os.remove(os.path.join(self.paths["sessions"], "%s.json" % self.s))
        self.status_file("live.json", "Live One", None)

        async def body(app, pilot):
            await self.refused(app, pilot, lambda n: n.session == "Live One" and n.children, "the row",
                               "Live One is not running")
            await self.refused(app, pilot, lambda n: n.todo is not None, "its item", "Live One is not running")
        self.drive_needs(body)
        self.assertEqual(self.rig.calls(), [])

    def test_a_needs_task_two_sessions_share_tells_the_session_whose_row_it_is_under(self):
        self.add_second("Other One", "elsewhere")

        def under(name):
            return lambda n: n.todo is not None and n.session == name

        async def body(app, pilot):
            await self.tells(app, pilot, under("Other One"), "Other One's copy", "Other One", "elsewhere", *self.second)
            await self.tells(app, pilot, under("Live One"), "Live One's copy", "Live One", "work", *self.FIRST)
        self.drive_needs(body)

    def test_an_item_two_sessions_share_asks_which_one(self):
        other, _ = self.add_second("Other One", "elsewhere")

        async def body(app, pilot):
            await self.walk_to(app, pilot, lambda n: n.todo and len(n.tell) == 2, "the shared item")
            await pilot.press("t")
            await settle(pilot, lambda: self.screen_name(app) == "SessionPicker", "the picker")
            labels = app.screen.names
            self.assertEqual(sorted(labels), sorted([
                "%s · %s  Live One  %s" % (TTY[5:], self.s[:8], resume.short_folder(self.folder, 40)),
                "%s · %s  Other One  %s" % (self.TTY2[5:], other[:8], resume.short_folder(self.mkdir("elsewhere"), 40))]))
            await pilot.press(*(["down"] if "Other One" in labels[1] else []), "enter")
            await settle(pilot, lambda: self.screen_name(app) == "SendScreen", "the send box")
            await self.box_sends(app, pilot, "picked", "Other One", "elsewhere", *self.second)
        self.drive_tab("2", body)

    def test_ctrl_t_on_a_shared_item_never_jumps_to_a_session_that_was_not_picked(self):
        other, _ = self.add_second("Other One", "elsewhere")
        pids = {"Live One": standin.PARENT_PID, "Other One": os.getppid()}
        sids = {"Live One": self.s, "Other One": other}

        async def body(app, pilot):
            node = await self.walk_to(app, pilot, lambda n: n.todo and len(n.tell) == 2, "the shared item")
            # The item's row names its first session, which is where Enter goes; the one picked is the other,
            # and its tab is gone.
            picked = next(n for n in pids if n != node.session)
            app.snapshot.jump["ttys"].pop(pids[picked])
            app.status_text = ""
            await pilot.press("ctrl+t")
            await settle(pilot, lambda: self.screen_name(app) == "SessionPicker", "the picker")
            await pilot.press(*(["down"] if node.tell[1][0] == sids[picked] else []), "enter")
            await settle(pilot, lambda: bool(app.status_text), "the footer")
            self.assertEqual(app.status_text, "%s is not in an iTerm2 tab" % picked)
            await pilot.pause(0.3)                                # asserts a non-event: nothing runs after the refusal
            self.assertFalse(app.review_busy)
            self.assertEqual(app.jump_calls, [])
        self.drive_tab("2", body)
        self.assertEqual(self.rig.calls(), [], "nothing was typed and no tab was raised")

    def test_ctrl_t_refuses_when_the_picked_sessions_terminal_or_state_changes(self):
        other, _ = self.add_second("Other One", "elsewhere")
        pid, tty = self.second
        actual_ttys = {standin.PARENT_PID: TTY, pid: tty}

        async def body(app, pilot):
            await self.walk_to(app, pilot, lambda n: n.todo and len(n.tell) == 2, "the shared item")
            for change in ("terminal", "state"):
                with self.subTest(change=change):
                    await pilot.press("ctrl+t")
                    await settle(pilot, lambda: self.screen_name(app) == "SessionPicker", "the picker")
                    keys = ["down"] if "Other One" in app.screen.names[1] else []
                    worker = app._do_review
                    entered, proceed = threading.Event(), threading.Event()

                    def delayed(*args, **kwargs):
                        entered.set()
                        if proceed.wait(10):
                            worker(*args, **kwargs)

                    app.status_text = ""
                    self.aim_rig_at(pid, tty)
                    with mock.patch.object(app, "_do_review", delayed):
                        try:
                            await pilot.press(*keys, "enter")
                            await settle(pilot, entered.is_set, "the review worker")
                            if change == "terminal":
                                self.extra_ttys[pid] = actual_ttys[pid] = self.TTY3
                                self.aim_rig_at(pid, self.TTY3)
                                await refresh(app, pilot)
                            else:
                                self.reg_status("busy", other)  # The registry changes between board refreshes.
                        finally:
                            proceed.set()
                        await settle(pilot, lambda: not app.review_busy, "the worker to finish")
                    self.assertIn("pick again", app.status_text)
                    self.assertEqual(self.rig.calls(), [])
                    self.assertEqual(app.jump_calls, [])
                    self.extra_ttys[pid] = actual_ttys[pid] = tty
                    self.reg_status("idle", other)
                    await refresh(app, pilot)

            await pilot.press("ctrl+t")
            await settle(pilot, lambda: self.screen_name(app) == "SessionPicker", "the picker after a refresh")
            await pilot.press(*(["down"] if "Other One" in app.screen.names[1] else []), "enter")
            await settle(pilot, lambda: "jumped to Other One" in (app.status_text or ""), "the successful review")
            self.assertEqual([c["argv"][1] for c in self.rig.calls()], [tty, tty, tty])
            self.assertEqual(app.jump_calls, [tty])

        with mock.patch.object(iterm, "read_ttys", side_effect=lambda: dict(actual_ttys)):
            self.drive_tab("2", body)

    def test_ctrl_t_checks_the_picked_state_after_checking_the_terminal(self):
        other, _ = self.add_second("Other One", "elsewhere")
        pid, tty = self.second
        self.aim_rig_at(pid, tty)
        terminal_problem = send.terminal_problem

        def state_changes(name, pid, tty):
            problem = terminal_problem(name, pid, tty)
            self.reg_status("busy", other)
            return problem

        async def body(app, pilot):
            await self.walk_to(app, pilot, lambda n: n.todo and len(n.tell) == 2, "the shared item")
            await pilot.press("ctrl+t")
            await settle(pilot, lambda: self.screen_name(app) == "SessionPicker", "the picker")
            await pilot.press(*(["down"] if "Other One" in app.screen.names[1] else []), "enter")
            await settle(pilot, lambda: not app.review_busy, "the review to finish")
            self.assertIn("pick again", app.status_text)
            self.assertEqual(app.jump_calls, [])

        with mock.patch.object(iterm, "read_ttys", return_value={pid: tty}), \
                mock.patch.object(send, "terminal_problem", side_effect=state_changes):
            self.drive_tab("2", body)
        self.assertEqual(self.rig.calls(), [])

    def test_a_picker_selection_without_a_session_id_reports_why_for_tell_and_review(self):
        self.reg("Other One", sid(), pid=os.getppid(), cwd=self.mkdir("elsewhere"))
        self.status_file("report.json", "Other One", None)

        async def body(app, pilot):
            await self.walk_to(app, pilot, lambda n: n.todo and len(n.tell) == 2, "the shared item")
            for key in ("t", "ctrl+t"):
                with self.subTest(key=key):
                    app.status_text = ""
                    await pilot.press(key)
                    await settle(pilot, lambda: self.screen_name(app) == "SessionPicker", "the picker")
                    await pilot.press("escape")
                    self.assertEqual(app.status_text, "")
                    await pilot.press(key)
                    await settle(pilot, lambda: self.screen_name(app) == "SessionPicker", "the picker")
                    keys = ["down"] if "cannot tell which session" in app.screen.names[1] else []
                    await pilot.press(*keys, "enter")
                    await settle(pilot, lambda: self.screen_name(app) == "Screen", "the picker to close")
                    self.assertEqual(app.status_text, "cannot tell which session this row is")
        self.drive_tab("2", body)
        self.assertEqual(self.rig.calls(), [])

    def test_an_item_one_of_two_same_name_sessions_holds_tells_its_owner(self):
        self.status_file("live.json", "Live One", self.s, "only the first has this")
        self.add_second("Live One", "elsewhere", "only the second has this")

        async def body(app, pilot):
            await self.tells(app, pilot, lambda n: n.todo and "only the second" in n.head.plain, "the second's item",
                             "Live One", "elsewhere", *self.second)
            await self.tells(app, pilot, lambda n: n.todo and "only the first" in n.head.plain, "the first's item",
                             "Live One", "work", *self.FIRST)
        self.drive_tab("2", body)

    # ---- helpers

    def add_helper(self, own_tab, name="wt-send-helper", pid=standin.CHILD_PID, tty=None):
        h = sid()
        self.reg(name, h, pid=pid, cwd=self.folder)
        if own_tab:
            self.extra_ttys[pid] = tty or self.TTY3
        return h

    def helper_file(self, h, name="wt-send-helper", fname="helper.json", **body):
        with open(os.path.join(self.paths["status"], fname), "w") as fh:
            json.dump(dict({"session": name, "sessionId": h, "updated": standin.iso(-60)}, **body), fh)

    HELPER = (standin.CHILD_PID, "/dev/ttys097")

    def test_ctrl_t_on_a_single_helpers_todo_without_a_tab_jumps_to_its_parent(self):
        helper = self.add_helper(own_tab=False)
        self.helper_file(helper, remind=["Check the draft"])

        async def body(app, pilot):
            await self.walk_to(app, pilot, lambda n: n.todo and n.todo[1] == "Check the draft", "the helper's to-do")
            await pilot.press("enter")
            await settle(pilot, lambda: app.jump_calls == [TTY], "the Enter jump")
            await settle(pilot, lambda: app.status_text == "jumped to Live One", "the Enter result")
            app.status_text = ""
            await pilot.press("ctrl+t")
            await settle(pilot, lambda: bool(app.status_text), "the review result")
            self.assertEqual(app.status_text, "jumped to Live One; review request not sent: wt-send-helper is not in an iTerm2 tab")
            self.assertEqual(app.jump_calls, [TTY, TTY])
        for tab in ("1", "2"):
            with self.subTest(tab=tab):
                self.drive_tab(tab, body)
        self.assertEqual([c["argv"] for c in self.rig.calls()], [["-", TTY]] * 4)

    def test_a_helper_row_tells_the_helper_in_its_own_tab(self):
        h = self.add_helper(own_tab=True)
        self.helper_file(h, questions=["the helper asks?"])
        self.reg_status("waiting", h)

        async def body(app, pilot):
            self.reg_status("idle", h)     # the board has drawn it stuck; the send checks read the registry fresh
            await self.tells(app, pilot, lambda n: n.helper == "wt-send-helper", "the helper's row",
                             "wt-send-helper", "work", *self.HELPER)
            await pilot.press("1")
            await settle(pilot, lambda: app.active == 0, "the needs tab")
            await self.tells(app, pilot, lambda n: "the helper asks?" in n.head.plain, "the helper's question",
                             "wt-send-helper", "work", *self.HELPER)
            await self.tells(app, pilot, lambda n: "helper wt-send-helper stuck" in n.head.plain, "the stuck line",
                             "wt-send-helper", "work", *self.HELPER)
        self.drive_tab("3", body)

    def test_a_helper_with_no_tab_is_refused_and_never_becomes_its_parent(self):
        h = self.add_helper(own_tab=False)
        self.helper_file(h, questions=["the helper asks?"], remind=["the helper's reminder"])
        self.reg_status("waiting", h)
        no_tab = "wt-send-helper is not in an iTerm2 tab"

        async def body(app, pilot):
            self.assertEqual(app.snapshot.target("Live One", "wt-send-helper")[:2], (TTY, None),
                             "Enter still goes to the parent's tab")
            await self.refused(app, pilot, lambda n: n.helper == "wt-send-helper", "the helper's row", no_tab)
            await pilot.press("1")
            await settle(pilot, lambda: app.active == 0, "the needs tab")
            await self.refused(app, pilot, lambda n: "the helper asks?" in n.head.plain, "the helper's question", no_tab)
            await self.refused(app, pilot, lambda n: "helper wt-send-helper stuck" in n.head.plain, "the stuck line",
                               no_tab)
            await self.refused(app, pilot, lambda n: "the helper's reminder" in n.head.plain, "its reminder", no_tab)
            await pilot.press("2")
            await settle(pilot, lambda: app.active == 1, "the to-dos tab")
            await self.refused(app, pilot, lambda n: "the helper's reminder" in n.head.plain,
                               "its reminder on the to-dos tab", no_tab)
        self.drive_tab("3", body)
        self.assertEqual(self.rig.calls(), [])

    def test_a_helpers_reminder_tells_the_helper_and_never_its_parent(self):
        h = self.add_helper(own_tab=True)
        self.helper_file(h, remind=["the helper's reminder"])

        async def body(app, pilot):
            await self.tells(app, pilot, lambda n: "the helper's reminder" in n.head.plain, "the reminder on Needs you",
                             "wt-send-helper", "work", *self.HELPER)
            self.assertEqual(app.current.current().sid, self.s, "the row sits under the parent, and Enter goes there")
            await pilot.press("2")
            await settle(pilot, lambda: app.active == 1, "the to-dos tab")
            await self.tells(app, pilot, lambda n: "the helper's reminder" in n.head.plain, "the reminder on To-dos",
                             "wt-send-helper", "work", *self.HELPER)
        self.drive_needs(body)
        self.assertEqual([c["argv"][1] for c in self.rig.calls()], [self.TTY3] * 4)

    def test_a_helper_with_no_session_id_is_refused_and_never_becomes_its_parent(self):
        with open(os.path.join(self.paths["sessions"], "bare.json"), "w") as fh:
            json.dump({"name": "wt-send-helper", "sessionId": None, "pid": standin.CHILD_PID, "kind": "interactive",
                       "cwd": self.folder, "status": "idle", "statusUpdatedAt": standin.ms(-60),
                       "updatedAt": standin.ms(-60)}, fh)
        self.extra_ttys[standin.CHILD_PID] = self.TTY3

        async def body(app, pilot):
            await self.refused(app, pilot, lambda n: n.helper == "wt-send-helper", "the helper's row",
                               "cannot tell which session this row is")
        self.drive_tab("3", body)
        self.assertEqual(self.rig.calls(), [])

    def test_a_helper_whose_name_is_only_a_control_character_is_never_its_parent(self):
        # Its cleaned name is the empty string. A test of truth on that name reads it as "no helper" and
        # takes the row for the parent's.
        h = self.add_helper(own_tab=True, name="\x1b")
        self.helper_file(h, name="\x1b", questions=["the nameless helper asks?"], remind=["its reminder"])

        def helper_line(n):
            return n.key == rowkeys.ses(self.s, h)

        async def body(app, pilot):
            await self.tells(app, pilot, helper_line, "the helper's row", "an unnamed session", "work", *self.HELPER)
            await pilot.press("1")
            await settle(pilot, lambda: app.active == 0, "the needs tab")
            await self.tells(app, pilot, lambda n: "the nameless helper asks?" in n.head.plain, "its question",
                             "an unnamed session", "work", *self.HELPER)
            await self.tells(app, pilot, lambda n: "its reminder" in n.head.plain, "its reminder",
                             "an unnamed session", "work", *self.HELPER)
            # Without a tab of its own it refuses; the parent's tab is right there and is not used.
            del self.extra_ttys[standin.CHILD_PID]
            await refresh(app, pilot)
            no_tab = "an unnamed session is not in an iTerm2 tab"
            await self.refused(app, pilot, lambda n: "the nameless helper asks?" in n.head.plain, "its question", no_tab)
            await self.refused(app, pilot, lambda n: "its reminder" in n.head.plain, "its reminder", no_tab)
            await pilot.press("3")
            await settle(pilot, lambda: app.active == 2, "the Sessions tab")
            await self.refused(app, pilot, helper_line, "the helper's row", no_tab)
        self.drive_tab("3", body)
        self.assertEqual({c["argv"][1] for c in self.rig.calls()}, {self.TTY3}, "nothing went to the parent's terminal")

    def test_two_helpers_of_one_name_each_tell_their_own(self):
        self.add_helper(own_tab=True)
        self.reg("wt-send-helper", sid(), pid=os.getppid(), cwd=self.mkdir("elsewhere"))   # an unattached one
        self.extra_ttys[os.getppid()] = self.TTY2

        async def body(app, pilot):
            await self.tells(app, pilot, lambda n: n.helper == "wt-send-helper" and n.session is None,
                             "the unattached helper", "wt-send-helper", "elsewhere", *self.second)
            await self.tells(app, pilot, lambda n: n.helper == "wt-send-helper" and n.session == "Live One",
                             "Live One's helper", "wt-send-helper", "work", *self.HELPER)
        self.drive_tab("3", body)

    def test_a_stale_row_is_refused_as_not_running_even_when_a_live_helper_has_its_name(self):
        self.add_helper(own_tab=True)
        self.aim_rig_at(*self.HELPER)
        with open(os.path.join(self.paths["status"], "stale.json"), "w") as fh:
            json.dump({"session": "wt-send-helper", "sessionId": sid(), "updated": standin.iso(-90 * 86400)}, fh)

        async def body(app, pilot):
            await self.refused(app, pilot, lambda n: n.key.startswith("stale:") and n.helper == "wt-send-helper",
                               "the stale row", "wt-send-helper is not running")
        self.drive_tab("3", body)
        self.assertEqual(self.rig.calls(), [])

    # ---- a question that goes away

    def twin_helpers(self):
        """Two helpers of Live One with one name, each in its own tab, each asking the same words."""
        pids = [self.proc(parent=standin.PARENT_PID), self.proc(parent=standin.PARENT_PID)]
        ids = []
        for i, (pid, tty) in enumerate(zip(pids, (self.TTY3, self.TTY4))):
            ids.append(self.add_helper(own_tab=True, name="wt-twin", pid=pid, tty=tty))
            self.helper_file(ids[-1], name="wt-twin", fname="twin%d.json" % i, questions=[{"q": "approve?", "id": "q-1"}])
        return list(zip(ids, pids, (self.TTY3, self.TTY4)))

    def test_a_selected_question_that_clears_does_not_hand_the_cursor_to_a_same_name_helpers_question(self):
        twins = self.twin_helpers()

        async def body(app, pilot):
            # The question listed first is the one that clears: the other then moves up into its place
            # and reads exactly as it did, number and all.
            first = await self.walk_to(app, pilot, lambda n: n.question and "approve?" in n.head.plain, "the first question")
            (h1, pid1, tty1), (h2, pid2, tty2) = sorted(twins, key=lambda t: first.key != rowkeys.question(self.s, t[0], "q-1"))
            self.assertEqual(first.key, rowkeys.question(self.s, h1, "q-1"))
            shown = self.cursor_text(app)
            self.helper_file(h1, name="wt-twin", fname="twin%d.json" % twins.index((h1, pid1, tty1)))   # answered
            await refresh(app, pilot)
            # The other helper's question reads the same, and it has not taken over the key.
            now = app.current.current()
            self.assertNotEqual(now.key, first.key)
            self.assertNotIn(first.key, app.current._by_key)
            self.assertTrue(app.current.displaced)
            app.status_text = ""
            await pilot.press("t")
            await settle(pilot, lambda: bool(app.status_text), "the footer")
            self.assertEqual(app.status_text, "the highlighted row changed; check it, then press t again")
            self.assertEqual(self.screen_name(app), "Screen")
            # Picked again, the other helper's question goes to the other helper.
            second = await self.walk_to(app, pilot, lambda n: n.key == rowkeys.question(self.s, h2, "q-1"), "the second helper's question")
            self.assertEqual(self.cursor_text(app), shown, "the two questions read alike")
            self.assertEqual(second.tell, ((h2, "wt-twin", True),))
            await pilot.press("t")
            await settle(pilot, lambda: self.screen_name(app) == "SendScreen" or app.status_text, "the send box")
            await self.box_sends(app, pilot, "the second helper", "wt-twin", "work", pid2, tty2)
            self.assertEqual({c["argv"][1] for c in self.rig.calls()}, {tty2})
        self.drive_needs(body)
        self.assertEqual(len(self.rig.calls()), 2)

    def test_a_question_that_clears_while_the_box_is_open_refuses_the_send(self):
        (h1, pid1, tty1), (h2, pid2, tty2) = self.twin_helpers()

        async def body(app, pilot):
            await self.walk_to(app, pilot, lambda n: n.key == rowkeys.question(self.s, h1, "q-1"), "the first helper's question")
            await self.open_box(app, pilot)
            self.assertIn("approve?", self.box(app, "to-about"))
            self.assertTrue(self.box(app, "to-where").startswith("to %s · " % tty1[5:]))
            await pilot.press(*"yes")
            self.helper_file(h1, name="wt-twin", fname="twin0.json")          # answered while the box is open
            self.aim_rig_at(pid1, tty1)
            before = app.refreshes
            app.refresh_now()
            await settle(pilot, lambda: app.refreshes > before, "the refresh behind the box")
            await pilot.press("enter")
            await settle(pilot, lambda: "that question is no longer asked" in self.problem(app), "the refusal")
            self.assertEqual(self.screen_name(app), "SendScreen")
            self.assertEqual(app.screen.query_one("#message", Input).value, "yes")
        self.drive_needs(body)
        self.assertEqual(self.rig.calls(), [])

    def test_a_question_reworded_while_the_box_is_open_refuses_the_send(self):
        self.status_file("live.json", "Live One", self.s, None, questions=[{"q": "Deploy to staging?", "id": "q-1"}])
        delivered = []

        async def body(app, pilot):
            await self.walk_to(app, pilot, lambda n: n.key == rowkeys.question(self.s, self.s, "q-1"), "the question")
            await self.open_box(app, pilot)
            self.assertIn("Deploy to staging?", self.box(app, "to-about"))
            await pilot.press(*"yes")
            self.status_file("live.json", "Live One", self.s, None,
                             questions=[{"q": "Deploy to production?", "id": "q-1"}])    # `question edit` keeps the ID
            before = app.refreshes
            app.refresh_now()
            await settle(pilot, lambda: app.refreshes > before, "the refresh behind the box")
            await pilot.press("enter")
            await settle(pilot, lambda: "that question was reworded since this box opened" in self.problem(app),
                         "the refusal")
            self.assertEqual(self.screen_name(app), "SendScreen")
            self.assertEqual(app.screen.query_one("#message", Input).value, "yes")
        with mock.patch.object(send, "deliver", lambda *a: delivered.append(a) or (True, "")):
            self.drive_needs(body)
        self.assertEqual(delivered, [])

    def test_a_row_the_refresh_put_under_the_cursor_is_not_sent_to_until_it_is_picked(self):
        other, _ = self.add_second("Other One", "elsewhere")

        async def body(app, pilot):
            await self.walk_to(app, pilot, lambda n: n.key == rowkeys.ses(self.s), "Live One")
            os.remove(os.path.join(self.paths["sessions"], "%s.json" % self.s))
            os.remove(os.path.join(self.paths["status"], "live.json"))
            await refresh(app, pilot)
            self.assertEqual(app.current.current().sid, other, "the cursor fell to the next session")
            app.status_text = ""
            await pilot.press("t")
            await settle(pilot, lambda: bool(app.status_text), "the footer")
            self.assertIn("the highlighted row changed", app.status_text)
            self.assertEqual(self.screen_name(app), "Screen")
            await pilot.press("t")      # the user has been told, and the same row is still highlighted
            await settle(pilot, lambda: self.screen_name(app) == "SendScreen", "the send box")
            await self.box_sends(app, pilot, "the row now picked", "Other One", "elsewhere", *self.second)
        self.drive_tab("3", body)

    def test_a_row_that_folding_put_under_the_cursor_is_not_sent_to_until_it_is_picked(self):
        self.add_second("Other One", "elsewhere", questions=["a question to stand on?"])

        async def body(app, pilot):
            await self.walk_to(app, pilot, lambda n: "a question to stand on?" in n.head.plain and n.question, "the question")
            await pilot.press("c")          # close every row: the question is folded away under the cursor
            await settle(pilot, lambda: app.current.current() is not None and not app.current.current().question,
                         "the cursor to leave the hidden row")
            landed = app.current.current()
            app.status_text = ""
            await pilot.press("t")
            await settle(pilot, lambda: bool(app.status_text), "the footer")
            self.assertEqual(app.status_text, "the highlighted row changed; check it, then press t again")
            self.assertEqual(self.screen_name(app), "Screen")
            # Folded away again, and this time the user moves the cursor before pressing t: the row it
            # rests on is one they picked, and t opens the box with no warning.
            await self.walk_to(app, pilot, lambda n: "a question to stand on?" in n.head.plain and n.question, "the question")
            await pilot.press("c")
            await settle(pilot, lambda: app.current.displaced, "the cursor to leave the hidden row")
            await pilot.press("down", "up")
            self.assertIs(app.current.current(), landed)
            app.status_text = ""
            await pilot.press("t")
            await settle(pilot, lambda: self.screen_name(app) == "SendScreen" or app.status_text, "the send box")
            self.assertEqual(self.screen_name(app), "SendScreen", app.status_text)
        self.drive_needs(body)
        self.assertEqual(self.rig.calls(), [])

    # ---- a report that does not say who wrote it

    def test_a_status_file_with_no_session_id_beside_two_namesakes_sends_to_neither(self):
        other = sid()
        self.reg("Live One", other, pid=os.getppid(), cwd=self.mkdir("elsewhere"))
        self.extra_ttys[os.getppid()] = self.TTY2
        self.status_file("live.json", "Live One", None, "whose is this", questions=["who asked?"])
        unknown = "cannot tell which session this row is"

        async def body(app, pilot):
            heads = [n for n in app.current.nodes if n.session == "Live One"]
            self.assertEqual(sorted(n.sid for n in heads), sorted([self.s, other]), "both namesakes show the file")
            for n in heads:
                for child in n.children:
                    await self.refused(app, pilot, lambda x: x.key == child.key, child.head.plain, unknown)
            await pilot.press("2")
            await settle(pilot, lambda: app.active == 1, "the to-dos tab")
            await self.refused(app, pilot, lambda n: n.todo and "whose is this" in n.head.plain, "the to-do", unknown)
            # A session's own row is the session, whatever its status file says.
            await pilot.press("3")
            await settle(pilot, lambda: app.active == 2, "the Sessions tab")
            await self.tells(app, pilot, lambda n: n.key == rowkeys.ses(other), "the second's own row", "Live One",
                             "elsewhere", *self.second)
        self.drive_needs(body)
        self.assertEqual(len(self.rig.calls()), 2)

    # ---- two sessions nothing but the destination tells apart

    def test_two_sessions_with_one_name_and_folder_read_differently_in_both_dialogs(self):
        # The IDs share their first eight characters too, as far as a short ID usually shows.
        os.remove(os.path.join(self.paths["sessions"], "%s.json" % self.s))
        a, b = "0f0f0f0f-aaaa-4000-8000-000000000001", "0f0f0f0f-bbbb-4000-8000-000000000002"
        self.reg("Live One", a, pid=standin.PARENT_PID, cwd=self.folder)
        self.reg("Live One", b, pid=os.getppid(), cwd=self.folder)
        self.extra_ttys[os.getppid()] = self.TTY2
        self.status_file("live.json", "Live One", a)
        self.status_file("second.json", "Live One", b)
        where = {a: self.FIRST, b: self.second}

        async def body(app, pilot):
            seen = []
            for pick in (a, b):
                node = await self.walk_to(app, pilot, lambda n: n.todo and len(n.tell) == 2, "the shared item")
                await pilot.press("t")
                await settle(pilot, lambda: self.screen_name(app) == "SessionPicker", "the picker")
                labels, values = app.screen.names, [entry[0] for entry in node.tell]
                self.assertEqual(len(set(labels)), 2, labels)
                # The destination leads each line, so the two still differ when the line is cut short.
                cut = len("ttys099 · 0f0f0f0f-a")
                self.assertEqual(len({x[:cut] for x in labels}), 2, labels)
                self.assertEqual({x[cut:] for x in labels}, {"  Live One  " + resume.short_folder(self.folder, 40)},
                                 "everything after the destination is the same for both")
                for label, value in zip(labels, values):
                    self.assertTrue(label.startswith("%s · %s  " % (where[value][1][5:], value[:10])), label)
                await pilot.press(*(["down"] if values[1] == pick else []), "enter")
                await settle(pilot, lambda: self.screen_name(app) == "SendScreen", "the send box")
                seen.append((self.box(app, "to-name"), self.box(app, "to-where"), self.box(app, "to-folder")))
                await self.box_sends(app, pilot, "the one picked", "Live One", "work", *where[pick])
            self.assertEqual(seen[0][0], seen[1][0])
            self.assertEqual(seen[0][2], seen[1][2])
            self.assertNotEqual(seen[0][1], seen[1][1], "the destination line is what tells them apart")
            self.assertEqual([x[1] for x in seen], ["to %s · %s" % (where[s][1][5:], s[:10]) for s in (a, b)])
        self.drive_tab("2", body)
        self.assertEqual([c["argv"][1] for c in self.rig.calls()], [TTY, TTY, self.TTY2, self.TTY2])

    def test_the_destination_stays_in_view_when_the_box_is_narrow(self):
        async def go():
            app = self.app()
            async with app.run_test(size=(40, 24)) as pilot:
                await boot(app, pilot)
                await self.open_box(app, pilot)
                where = app.screen.query_one("#to-where", Static)
                want = "to %s · %s" % (TTY[5:], self.s[:8])
                self.assertEqual(str(where.render()), want)
                self.assertGreaterEqual(where.size.width, len(want), "the line is not cut at 40 columns")
        asyncio.run(go())

    # ---- the Resume tab

    def parked_and_running(self):
        os.remove(os.path.join(self.paths["status"], "live.json"))
        os.remove(os.path.join(self.paths["sessions"], "%s.json" % self.s))
        s, _ = self.transcript("Live Parked")
        self.reg("Live Parked", s, pid=standin.PARENT_PID, cwd=self.folder)
        park.park(s, "Live Parked", "note")
        return s

    async def tell_from_resume(self, app, pilot, s):
        await settle(pilot, lambda: app.current.current() is not None and app.current.current().resume == s,
                     "the parked row")
        await self.open_box(app, pilot)
        await self.box_sends(app, pilot, "from resume", "Live Parked", "work", *self.FIRST)

    def test_a_running_row_on_the_resume_tab_tells_that_session_by_its_id(self):
        s = self.parked_and_running()
        self.drive_tab("4", lambda app, pilot: self.tell_from_resume(app, pilot, s))

    def test_a_resume_row_tells_its_own_session_when_another_running_one_has_its_name(self):
        s = self.parked_and_running()
        self.add_second("Live Parked", "elsewhere")
        self.drive_tab("4", lambda app, pilot: self.tell_from_resume(app, pilot, s))

    def test_a_resume_row_that_is_not_running_says_so(self):
        s, _ = self.transcript("Stopped One")

        async def body(app, pilot):
            await settle(pilot, lambda: any(n.resume == s for n in all_nodes(app.current.nodes)), "the stopped row")
            await self.refused(app, pilot, lambda n: n.resume == s, "the stopped row",
                               "Stopped One is not running; Enter resumes it")
        self.drive_tab("4", body)
        self.assertEqual(self.rig.calls(), [])


if __name__ == "__main__":
    unittest.main()
