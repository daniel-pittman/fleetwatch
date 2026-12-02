"""Send a message to a session from its board row: which session a row means, the checks that stand
between a typed message and a terminal, and the board's `t`."""
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from unittest import mock

os.environ.setdefault("FLEETWATCH_NO_MIGRATE", "1")
sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import standin  # noqa: E402
from test_resume import Tree, sid  # noqa: E402
import rowkeys  # noqa: E402
from fleetwatch import data, iterm, send, views  # noqa: E402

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


if __name__ == "__main__":
    unittest.main()
