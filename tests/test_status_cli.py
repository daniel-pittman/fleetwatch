"""Status compatibility through the fleetwatch entry point."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime


class StatusCLI(unittest.TestCase):
    due_error = ("fleetwatch write-status: bad upcoming item %r: every to-do needs a due date "
                 "(YYYY-MM-DD or an ISO date-time, local if no offset)\n")
    due_warning = ("fleetwatch write-status: warning: upcoming item %r has no due date; add due in upcoming "
                   "or finish it with fleetwatch status todo done.")

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = dict(os.environ, FLEETWATCH_NO_MIGRATE="1", FLEETWATCH_AGENTS_CMD="printf '[]'",
                        PYTHONPATH=os.pathsep.join(filter(None, (os.environ.get("PYTHONPATH"),
                                                               str(Path(__file__).resolve().parents[1])))))
        for key, folder in (("HOME", "home"), ("FLEETWATCH_CONFIG_DIR", "config"),
                            ("XDG_STATE_HOME", "state"), ("XDG_DATA_HOME", "data"),
                            ("FLEETWATCH_JOBS_DIR", "jobs"), ("FLEETWATCH_PROJECTS_DIR", "projects"),
                            ("FLEETWATCH_ARCHIVE_DIR", "archive"),
                            ("FLEETWATCH_SESSIONS_DIR", "sessions"), ("FLEETWATCH_STATUS_DIR", "status")):
            path = root / folder
            path.mkdir()
            self.env[key] = str(path)
        self.env.pop("FLEETWATCH_PS_CMD", None)
        self.record = Path(self.env["FLEETWATCH_SESSIONS_DIR"]) / f"{os.getpid()}.json"
        self.record.write_text(json.dumps({"name": "Event Planning", "sessionId": "event-sid",
                                           "pid": os.getpid()}))
        self.target = Path(self.env["FLEETWATCH_STATUS_DIR"]) / "event-planning.json"
        self.cwd = root

    def cli(self, *args, payload=None):
        return subprocess.run([sys.executable, "-P", "-m", "fleetwatch", *args], cwd=self.cwd,
                              env=self.env, input="" if payload is None else json.dumps(payload),
                              capture_output=True, text=True, timeout=30)

    def store(self, *items, **fields):
        doc = {"session": "Event Planning", "sessionId": "event-sid",
               "updated": datetime.now().astimezone().isoformat(), "upcoming": list(items), **fields}
        self.target.write_text(json.dumps(doc))

    def test_write_refuses_every_yours_value(self):
        message = ("fleetwatch write-status: bad upcoming item 'Rotate the staging key': the yours key was "
                   "removed in 1.5; every upcoming item is shown to you. Keep a session's own task in its "
                   "notes, not in upcoming.\n")
        for value in (True, False, "yes", None):
            with self.subTest(yours=value):
                item = {"what": "Rotate the staging key", "due": "2026-12-10", "yours": value}
                result = self.cli("write-status", payload={"upcoming": [item]})
                self.assertEqual((result.returncode, result.stdout, result.stderr), (1, "", message))
        self.assertFalse(self.target.exists())

    def test_stored_yours_is_ignored_by_reader(self):
        self.store(*({"what": f"Review draft {n}", "yours": value}
                     for n, value in enumerate((True, False, "yes"))))
        result = self.cli("--once")
        self.assertEqual(result.returncode, 0, result.stderr)
        for n in range(3):
            self.assertIn(f"Needs a date: Review draft {n}", result.stdout)

    def test_json_keeps_stored_undated_items_without_yours(self):
        self.store({"what": "Pick a venue", "yours": False})
        result = self.cli("--json")
        self.assertEqual(result.returncode, 0, result.stderr)

        def check_keys(obj):
            self.assertNotIn("yours", obj)
            return obj

        rows = json.loads(result.stdout, object_hook=check_keys)["upcoming"]
        self.assertEqual([(row["what"], row["due"], row["bucket"]) for row in rows],
                         [("Pick a venue", None, "no_date")])

    def test_write_refuses_a_new_undated_item(self):
        for due, fields in (({}, {}), ({"due": None}, {}), ({}, {"cadence_min": 15})):
            with self.subTest(due=due, fields=fields):
                item = {"what": "Pick a venue", "kind": "todo", **due}
                result = self.cli("write-status", payload={"upcoming": [item], **fields})
                self.assertEqual((result.returncode, result.stdout, result.stderr),
                                 (1, "", self.due_error % item["what"]))
        self.assertFalse(self.target.exists())

    def test_write_finishes_stored_undated_items(self):
        for ident in ({"id": "abcd1234"}, {}):
            with self.subTest(ident=ident):
                item = {"what": "Pick a venue", "kind": "todo", **ident}
                self.store(item)
                result = self.cli("write-status", payload={"upcoming": [dict(item, done=True)]})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"removed {ident.get('id', '(no id)')}: Pick a venue", result.stderr)
                self.assertNotIn("warning:", result.stderr)
                self.assertEqual(json.loads(self.target.read_text())["upcoming"], [])

    def test_write_discards_new_undated_done_item(self):
        item = {"what": "Pick a venue", "kind": "todo", "done": True}
        result = self.cli("write-status", payload={"upcoming": [item]})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("warning:", result.stderr)
        self.assertEqual(json.loads(self.target.read_text())["upcoming"], [])

    def test_write_refuses_new_reminders(self):
        label = "Pick a venue"
        message = ("fleetwatch write-status: bad remind item 'Pick a venue': every to-do needs a due date "
                   "(YYYY-MM-DD or an ISO date-time, local if no offset); use upcoming with a due date\n")
        cases = (([], [label]), (["Send the form"], [label]), ([label], [label, label]))
        for prior, submitted in cases:
            with self.subTest(prior=prior, submitted=submitted):
                self.store(remind=prior)
                before = self.target.read_bytes()
                result = self.cli("write-status", payload={"remind": submitted})
                self.assertEqual((result.returncode, result.stdout, result.stderr), (1, "", message))
                self.assertEqual(self.target.read_bytes(), before)

    def test_a_dated_item_of_any_kind_replaces_a_reminder(self):
        for kind in ("checkin", "deadline", "deploy", "meeting", "milestone", "todo"):
            with self.subTest(kind=kind):
                self.store(remind=["Check the guest list"])
                item = {"what": "Check the guest list", "kind": kind, "due": "2026-12-10"}
                result = self.cli("write-status", payload={"upcoming": [item]})
                self.assertEqual(result.returncode, 0, result.stderr)
                doc = json.loads(self.target.read_text())
                self.assertEqual([(x["what"], x["kind"], x["due"]) for x in doc["upcoming"]],
                                 [("Check the guest list", kind, "2026-12-10")])
                self.assertNotIn("remind", doc)

    def test_a_dated_item_without_a_kind_replaces_a_reminder(self):
        self.store(remind=["Check the guest list"])
        item = {"what": "Check the guest list", "due": "2026-12-10"}
        result = self.cli("write-status", payload={"upcoming": [item]})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_blank_reminders_never_block_an_unrelated_write(self):
        for blank in (["  "], [""], ["\t", " ", ""]):
            with self.subTest(blank=blank):
                self.store(remind=blank)
                result = self.cli("write-status", payload={"working_on": "Planning"})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("protected item", result.stderr)
                self.assertEqual(json.loads(self.target.read_text())["working_on"], "Planning")

    def test_a_blank_reminder_does_not_hide_a_real_one(self):
        self.store(remind=["  ", "Check the guest list"])
        result = self.cli("write-status", payload={"working_on": "Planning"})
        self.assertEqual(result.returncode, 2)
        self.assertIn("refusing to drop protected item 'Check the guest list'", result.stderr)

    @staticmethod
    def suggested_drop(stderr):
        """The --drop argument a refusal tells the caller to use."""
        line = next(x for x in stderr.splitlines() if "use --drop" in x)
        return shlex.split(line.split("use --drop ", 1)[1].split(" or ")[0])[0]

    def test_drop_text_shared_by_an_upcoming_item_and_a_reminder_drops_what_the_write_removes(self):
        venue = {"what": "Pick venue", "due": "2026-12-10", "id": "abcd1234"}
        for payload, kept in (({"upcoming": []}, ([], None)),
                              ({"upcoming": [venue], "remind": []}, ([venue["id"]], [])),
                              ({"upcoming": [], "remind": ["Pick venue"]}, ([], ["Pick venue"]))):
            with self.subTest(payload=payload):
                self.store(venue, remind=["Pick venue"])
                result = self.cli("write-status", "--drop", "Pick venue", payload=payload)
                self.assertEqual(result.returncode, 0, result.stderr)
                doc = json.loads(self.target.read_text())
                self.assertEqual([x["id"] for x in doc["upcoming"]], kept[0])
                self.assertEqual(doc.get("remind"), kept[1])

    def test_every_suggested_drop_command_works_for_a_shared_text(self):
        venue = {"what": "Pick venue", "due": "2026-12-10", "id": "abcd1234"}
        self.store(venue, remind=["Pick venue"])
        drops, result = [], self.cli("write-status", payload={"upcoming": []})
        while result.returncode == 2 and len(drops) < 3:
            self.assertIn("refusing to drop protected item", result.stderr)
            drops += ["--drop", self.suggested_drop(result.stderr)]
            result = self.cli("write-status", *drops, payload={"upcoming": []})
        self.assertEqual(result.returncode, 0, "%s after %s" % (result.stderr, drops))
        doc = json.loads(self.target.read_text())
        self.assertEqual(doc["upcoming"], [])
        self.assertNotIn("remind", doc)

    def test_drop_text_matching_two_upcoming_items_still_lists_candidates(self):
        first = {"what": "Pick venue", "due": "2026-12-10", "id": "abcd1234"}
        second = {"what": "Pick venue", "due": "2026-12-11", "id": "ef567890"}
        self.store(first, second, remind=["Pick venue"])
        result = self.cli("write-status", "--drop", "Pick venue", payload={"upcoming": [], "remind": []})
        self.assertEqual(result.returncode, 2)
        self.assertIn("matches 3 items; candidates: abcd1234 Pick venue; ef567890 Pick venue", result.stderr)

    def test_suggested_drops_work_with_a_reminder_and_two_dated_items(self):
        first = {"what": "Pick venue", "kind": "todo", "due": "2026-12-10", "id": "abcd1234"}
        second = {"what": "Pick venue", "kind": "todo", "due": "2026-12-11", "id": "ef567890"}
        for kept, selectors in (([], ["abcd1234", "ef567890", "Pick venue"]),
                                ([first], ["ef567890", "Pick venue"]),
                                ([first, second], ["Pick venue"])):
            with self.subTest(kept=kept):
                self.store(first, second, remind=["Pick venue"])
                payload = {"upcoming": kept}
                drops = []
                for selector in selectors:
                    result = self.cli("write-status", *drops, payload=payload)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("refusing to drop protected item", result.stderr)
                    self.assertEqual(self.suggested_drop(result.stderr), selector)
                    drops += ["--drop", selector]
                result = self.cli("write-status", *drops, payload=payload)
                self.assertEqual(result.returncode, 0, result.stderr)
                doc = json.loads(self.target.read_text())
                self.assertEqual(doc["upcoming"], kept)
                self.assertNotIn("remind", doc)

    def test_write_warns_once_per_carried_reminder(self):
        reminders = ["Pick a venue", "Pick a venue"]
        self.store(remind=reminders)
        result = self.cli("write-status", payload={"remind": reminders})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([line for line in result.stderr.splitlines() if "warning:" in line],
                         ["fleetwatch write-status: warning: remind item 'Pick a venue' has no due date; "
                          "move it to upcoming with a due date."] * 2)
        self.assertEqual(json.loads(self.target.read_text())["remind"], reminders)

    def test_write_warns_once_per_unchanged_undated_item_then_dates_only_that_item(self):
        venue = {"what": "Pick a venue", "kind": "todo", "id": "abcd1234"}
        form = {"what": "Send the form", "kind": "deadline"}
        self.store(dict(venue, yours=False), form, form)
        result = self.cli("write-status", payload={"upcoming": [venue, form, form], "working_on": "Planning"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([line for line in result.stderr.splitlines() if "warning:" in line],
                         [self.due_warning % venue["what"]] +
                         [self.due_warning % form["what"]] * 2)
        before = json.loads(self.target.read_text())
        dated = dict(venue, due="2026-12-10T09:00:00-07:00")
        args = ("write-status", "--change", venue["id"])
        result = self.cli(*args, payload={"upcoming": [dated, form, form], "working_on": "Planning"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(venue["what"], result.stderr)
        after = json.loads(self.target.read_text())
        self.assertEqual(after, {**before, "upcoming": [dated, form, form], "updated": after["updated"]})

    def test_dating_the_only_undated_item_passes_without_warning(self):
        item = {"what": "Pick a venue", "id": "abcd1234", "kind": "todo"}
        self.store(item)
        result = self.cli("write-status", "--change", item["id"], "--dry-run",
                          payload={"upcoming": [dict(item, due="2026-12-10")]})
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(json.loads(result.stdout)["upcoming"], [dict(item, due="2026-12-10")])

    def test_warning_uses_stored_text_when_status_show_displays_an_unsaved_id(self):
        legacy = {"what": "Pick a venue", "kind": "todo"}
        self.store(legacy)
        result = self.cli("status", "show")
        self.assertEqual(result.returncode, 0, result.stderr)
        ident = next(line.split()[0] for line in result.stdout.splitlines() if "Pick a venue" in line)
        item = dict(legacy, id=ident)
        dated = dict(item, due="2026-12-10")
        preview = self.cli("write-status", "--dry-run", payload={"upcoming": [item]})
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn(self.due_warning % legacy["what"], preview.stderr)
        result = self.cli("write-status", "--change", legacy["what"], payload={"upcoming": [dated]})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(self.target.read_text())["upcoming"], [dated])

    def test_warning_does_not_suggest_ambiguous_text_for_change(self):
        legacy = {"what": "Pick a venue", "kind": "todo"}
        dated = dict(legacy, due="2026-12-10")
        for prior, submitted in (([dated, legacy], [dated, legacy]), ([legacy], [legacy, dated])):
            with self.subTest(prior=prior, submitted=submitted):
                self.store(*prior)
                result = self.cli("write-status", payload={"upcoming": submitted})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("--change", result.stderr)
                self.assertNotIn("(--change 'Pick a venue')", result.stderr)
                dated_items = [dict(item, due=item.get("due", "2026-12-11")) for item in submitted]
                result = self.cli("write-status", payload={"upcoming": dated_items})
                self.assertEqual((result.returncode, "warning:" in result.stderr), (0, False), result.stderr)

    def test_warning_quotes_text_that_starts_with_a_dash_and_contains_quotes(self):
        item = {"what": "-- Review Alex's \"draft\"", "kind": "todo"}
        self.store(item)
        result = self.cli("write-status", "--dry-run", payload={"upcoming": [item]})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("--change", result.stderr)
        result = self.cli("write-status", payload={"upcoming": [dict(item, due="2026-12-10")]})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_unchanged_undated_items_can_be_reordered_with_the_same_text(self):
        venue = {"what": "Pick a venue", "kind": "todo"}
        deadline = dict(venue, due="2026-12-10")
        checkin = dict(venue, kind="checkin")
        self.store(deadline, checkin, venue)
        result = self.cli("write-status", payload={"upcoming": [venue, deadline, checkin]})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([line for line in result.stderr.splitlines() if "warning:" in line],
                         [self.due_warning % venue["what"]] * 2)

    def test_explicit_id_stays_with_undated_carry_in_either_order(self):
        legacy = {"what": "Pick a venue", "kind": "todo", "id": "abcd1234"}
        dated = {"what": legacy["what"], "kind": "todo", "due": "2026-12-10"}
        for submitted in ([dated, legacy], [legacy, dated]):
            with self.subTest(submitted=submitted):
                self.store(legacy)
                result = self.cli("write-status", payload={"upcoming": submitted})
                self.assertEqual(result.returncode, 0, result.stderr)
                saved = json.loads(self.target.read_text())["upcoming"]
                self.assertEqual(saved[submitted.index(legacy)], legacy)
                self.assertRegex(saved[submitted.index(dated)]["id"], r"^[a-f0-9]{8}$")

    def test_explicit_id_on_dated_item_cannot_make_an_undated_copy_a_carry(self):
        legacy = {"what": "Pick a venue", "kind": "todo"}
        stored = dict(legacy, id="abcd1234")
        self.store(stored)
        before = self.target.read_bytes()
        result = self.cli("write-status", payload={"upcoming": [legacy, dict(stored, due="2026-12-10")]})
        self.assertEqual((result.returncode, result.stdout, result.stderr), (1, "", self.due_error % legacy["what"]))
        self.assertEqual(self.target.read_bytes(), before)

    def test_omitted_id_follows_exact_match_among_same_text_items(self):
        legacy = {"what": "Pick a venue", "kind": "todo"}
        dated = dict(legacy, due="2026-12-10")
        for identified, idless in ((legacy, dated), (dated, legacy)):
            for submitted in ([idless, identified], [identified, idless]):
                with self.subTest(identified=identified, submitted=submitted):
                    stored = dict(identified, id="abcd1234")
                    self.store(stored, idless)
                    result = self.cli("write-status", payload={"upcoming": submitted})
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(self.target.read_text())["upcoming"],
                                     [stored if item == identified else item for item in submitted])

    def test_status_edit_keeps_questions_and_tasks_from_the_newest_copy(self):
        for old_name, filename in (("Alpha", "alpha.json"), ("Event Planning", self.target.name)):
            with self.subTest(old_name=old_name):
                self.store({"what": "Book room", "due": "2031-01-02"}, questions=[{"q": "Which room?"}],
                           session="Zebra", updated="2026-01-01T10:00:00Z")
                self.target.rename(self.target.with_name("zebra.json"))
                self.store({"what": "Old task", "due": "2031-01-01"}, questions=[{"q": "Old question?"}],
                           session=old_name, updated="2026-01-01T09:00:00Z")
                self.target.rename(self.target.with_name(filename))
                result = self.cli("status", "working-on", "Planning")
                self.assertEqual(result.returncode, 0, result.stderr)
                saved = json.loads(self.target.read_text())
                self.assertEqual([item["q"] for item in saved["questions"]], ["Which room?"])
                self.assertEqual([item["what"] for item in saved["upcoming"]], ["Book room"])
                self.assertEqual(list(self.target.parent.glob("*.json")), [self.target])

    def test_rename_carry_reserves_stopped_items_id(self):
        legacy = {"what": "Pick a venue", "kind": "todo"}
        dated = dict(legacy, id="abcd1234", due="2026-12-10")
        self.store(legacy)
        stopped = self.target.with_name("new-name.json")
        stopped.write_text(json.dumps({"session": "New Name", "sessionId": "stopped", "upcoming": [dated]}))
        self.record.write_text(json.dumps({"name": "New Name", "sessionId": "event-sid", "pid": os.getpid()}))
        result = self.cli("write-status", payload={"upcoming": [legacy]})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(stopped.read_text())["upcoming"], [legacy, dated])

    def test_omitted_id_prefers_same_kind_then_first_same_text(self):
        dated = {"what": "Pick a venue", "kind": "todo", "due": "2026-12-10"}
        stored = dict(dated, id="abcd1234")
        checkin = dict(dated, kind="checkin")
        self.store(stored)
        result = self.cli("write-status", payload={"upcoming": [checkin, dated]})
        self.assertEqual(result.returncode, 0, result.stderr)
        saved = json.loads(self.target.read_text())["upcoming"]
        self.assertNotEqual(saved[0]["id"], stored["id"])
        self.assertEqual(saved, [dict(checkin, id=saved[0]["id"]), stored])

        self.store(stored)
        later = dict(dated, due="2026-12-11")
        latest = dict(dated, due="2026-12-12")
        result = self.cli("write-status", "--change", stored["id"], payload={"upcoming": [later, latest]})
        self.assertEqual(result.returncode, 0, result.stderr)
        saved = json.loads(self.target.read_text())["upcoming"]
        self.assertNotEqual(saved[1]["id"], stored["id"])
        self.assertEqual(saved, [dict(later, id=stored["id"]), dict(latest, id=saved[1]["id"])])

    def test_only_unchanged_existing_items_can_stay_undated(self):
        item = {"what": "Pick a venue", "kind": "todo", "id": "abcd1234"}
        cases = ((item, [dict(item, what="PICK A VENUE")]),
                 (item, [dict(item, kind="deadline")]),
                 (item, [dict(item, id="abcd5678")]),
                 (item, [item, item]),
                 (dict(item, due="2026-12-10"), [item]))
        for prior, submitted in cases:
            with self.subTest(prior=prior, submitted=submitted):
                self.store(prior)
                before = self.target.read_bytes()
                result = self.cli("write-status", "--change", item["id"], payload={"upcoming": submitted})
                self.assertEqual((result.returncode, result.stdout, result.stderr),
                                 (1, "", self.due_error % submitted[-1]["what"]))
                self.assertEqual(self.target.read_bytes(), before)

    def test_undated_legacy_items_can_be_carried_with_reader_normalization(self):
        what = "Pick a venue"
        cases = (({"what": what, "kind": None, "id": "abcd1234"}, {"what": what, "kind": None}),
                 ({"what": what, "kind": "legacy"}, {"what": what, "kind": "milestone"}),
                 ({"what": "  Pick a venue  ", "kind": "todo"}, {"what": "  Pick a venue  ", "kind": "todo"}),
                 ({"what": "  Pick a venue  ", "kind": "todo", "id": "abcd1234"},
                  {"what": what, "kind": "todo", "id": "abcd1234"}))
        for prior, submitted in cases:
            with self.subTest(prior=prior, submitted=submitted):
                self.store(prior)
                result = self.cli("write-status", payload={"upcoming": [submitted]})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(self.due_warning % what, result.stderr)
                expected = {**prior, "what": what, "kind": submitted.get("kind") or "milestone"}
                self.assertEqual(json.loads(self.target.read_text())["upcoming"], [expected])

    def test_status_intents_accept_stored_undated_items(self):
        venue = {"what": "Pick a venue", "id": "abcd1234", "yours": False}
        reminders = ["Check the guest list"]
        self.store(venue, {"what": "Book the band"}, {"what": "Find a florist"}, remind=reminders)
        for args in (("working-on", "Planning"), ("question", "add", "How many guests?"),
                     ("question", "answer", "How many guests?"), ("todo", "done", "Book the band"),
                     ("todo", "remove", "Find a florist"), ("todo", "add", "Send invitations", "--due", "2026-12-10"),
                     ("scope", "Events", "off"),
                     ("scope", "Events", "on"), ("clear", "--questions")):
            with self.subTest(args=args):
                result = self.cli("status", *args)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                doc = json.loads(self.target.read_text())
                self.assertEqual(doc["upcoming"][0], {"what": venue["what"], "id": venue["id"]})
                self.assertEqual(doc["remind"], reminders)
        result = self.cli("status", "clear", "--upcoming")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(json.loads(self.target.read_text())["upcoming"], [])
        self.assertEqual(json.loads(self.target.read_text())["remind"], reminders)

    def test_status_todo_add_requires_due(self):
        result = self.cli("status", "todo", "add", "Pick a venue")
        self.assertEqual(result.returncode, 2)
        self.assertIn("the following arguments are required: --due", result.stderr)
