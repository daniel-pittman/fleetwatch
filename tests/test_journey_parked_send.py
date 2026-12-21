"""Journey J6: `t` on an item from a parked pair.

A parked interactive session and its background job share one board row; each has written a
status file with a question of its own, and their session IDs share a long prefix. On the board
(Textual's pilot): `t` on each question, type a line, Enter. The line must go to the session that
wrote the question and to no other, and the send box must show an ID that tells the two apart.
Plan rows L2-06 and L2-09 (the send box half) and the "t (send) on a parked pair's item" path.
"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
import test_app  # noqa: E402,F401  (isolates configuration before fleetwatch loads)
import standin  # noqa: E402
from waiting import settle  # noqa: E402

from fleetwatch import app as fapp, data, procbind, resume, send  # noqa: E402

NAME = "Widget Archive"
INTERACTIVE = "11111111-1111-4111-8111-aaaaaaaaaaaa"
BACKGROUND = "11111111-1111-4111-8111-bbbbbbbbbbbb"
JOB = "a1b2c3d4"
TTY, BG_TTY = "/dev/ttys088", "/dev/ttys077"
ASKED = {INTERACTIVE: "Rename the widget archive folder?", BACKGROUND: "Keep the old widget index?"}


class ParkedPair:
    def __init__(self, test):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.paths = standin.build(tmp.name)
        for folder in ("sessions", "status"):
            for name in os.listdir(self.paths[folder]):
                os.remove(os.path.join(self.paths[folder], name))
        self.interactive_pid, self.background_pid = standin.PARENT_PID, os.getpid()
        patch = mock.patch.object(procbind, "start_time",
                                  side_effect=lambda pid: 1_700_000_000 if pid == self.interactive_pid else None)
        patch.start()
        test.addCleanup(patch.stop)
        self.reg(INTERACTIVE, self.interactive_pid, "interactive", "idle", parkedJobId=JOB,
                 procStart="Tue Nov 14 22:13:20 2023")
        self.reg(BACKGROUND, self.background_pid, "bg", "busy", jobId=JOB)
        for fname, sid in (("widget-archive.json", INTERACTIVE), ("bg.json", BACKGROUND)):
            with open(os.path.join(self.paths["status"], fname), "w") as fh:
                json.dump({"session": NAME, "sessionId": sid, "updated": standin.iso(-60),
                           "working_on": "sorting the widget archive", "questions": [ASKED[sid]]}, fh)
        with open(os.path.join(tmp.name, "agents.json"), "w") as fh:
            json.dump([{"name": NAME, "sessionId": BACKGROUND, "kind": "background", "id": JOB,
                        "state": "busy"}], fh)

    def reg(self, sid, pid, kind, status, **extra):
        row = {"name": NAME, "sessionId": sid, "pid": pid, "kind": kind, "cwd": "/Users/alex/widget",
               "status": status, "statusUpdatedAt": standin.ms(-60), "updatedAt": standin.ms(-60), **extra}
        with open(os.path.join(self.paths["sessions"], sid + ".json"), "w") as fh:
            json.dump(row, fh)

    def snapshot(self):
        records = data.build_records(self.paths, standin.NOW, [], ppids={})
        sections, stale = data.classify(records, standin.NOW, 86400, False)
        return fapp.Snapshot(sections, stale, standin.NOW, [], 21,
                             {"ttys": {self.interactive_pid: TTY, self.background_pid: BG_TTY},
                              "iterm": {TTY, BG_TTY}, "err": None}, held=resume.held_map(records))


def walk(nodes):
    for node in nodes:
        yield node
        yield from walk(node.children)


class ParkedSend(unittest.TestCase):
    def tell(self, writer):
        pair = ParkedPair(self)
        sent = []

        def deliver(name, pid, sid, tty, text, paths, **kw):
            sent.append({"sid": sid, "tty": tty, "text": text})
            return True, ""

        async def go():
            board = fapp.FleetwatchApp(pair.snapshot, interval=3600, paths=pair.paths)
            async with board.run_test(size=(160, 40)) as pilot:
                await settle(pilot, lambda: board.refreshes, "board load")
                rows = [n for n in walk(board.lists[0].nodes) if ASKED[writer] in n.head.plain]
                self.assertTrue(rows, "the question is not on Needs you")
                board.lists[0].move_to(rows[-1].key)
                await pilot.pause()
                await pilot.press("t")
                if "highlighted row changed" in (board.status_text or ""):
                    await pilot.press("t")                 # as the message asks
                for _ in range(60):
                    if isinstance(board.screen, (fapp.SendScreen, fapp.SessionPicker)):
                        break
                    await pilot.pause(0.05)
                if isinstance(board.screen, fapp.SessionPicker):
                    return None, board.status_text, "a picker offered several sessions for one question"
                if not isinstance(board.screen, fapp.SendScreen):
                    return None, board.status_text, None
                where = str(board.screen.query_one("#to-where").render())
                for key in "on it":
                    await pilot.press(key if key != " " else "space")
                await pilot.press("enter")
                await settle(pilot, lambda: sent, "the send")
                return where, board.status_text, None
        with mock.patch.object(send, "deliver", side_effect=deliver):
            where, said, problem = asyncio.run(go())
        self.assertIsNone(problem, problem)
        self.assertIsNotNone(where, "t refused on %s's question: %s" % (writer, said))
        self.assertEqual([(s["sid"], s["text"]) for s in sent], [(writer, "on it")],
                         "the line must reach only the session that wrote the question")
        other = BACKGROUND if writer == INTERACTIVE else INTERACTIVE
        shown = where.rsplit(" ", 1)[-1]
        self.assertTrue(writer.startswith(shown) and not other.startswith(shown),
                        "the send box shows %r, which does not tell the pair apart" % where)

    def test_t_on_the_terminal_sessions_question(self):
        self.tell(INTERACTIVE)

    def test_t_on_the_background_jobs_question(self):
        self.tell(BACKGROUND)


if __name__ == "__main__":
    unittest.main()
