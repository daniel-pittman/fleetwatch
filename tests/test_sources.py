"""Source watches use an in-process HTTP server and never launch a downloaded program."""
import argparse
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from fleetwatch import sources, watches, data, indexes

SID = "bbbb0001-0000-4000-8000-000000000001"


def document_fixture(kind):
    """Create small format fixtures in memory; conversions are stubbed to avoid executables."""
    if kind == "pdf":
        return (b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
                b"2 0 obj<</Type/Pages/Count 0/Kids[]>>endobj\n"
                b"trailer<</Root 1 0 R>>\n%%EOF\n")
    if kind == "xlsx":
        from openpyxl import Workbook
        book = Workbook()
        book.active.append(["id", "policy"])
        book.active.append([1, "Rule"])
        out = io.BytesIO()
        book.save(out)
        return out.getvalue()
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("[Content_Types].xml", '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        archive.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Rule</w:t></w:r></w:p></w:body></w:document>')
    return out.getvalue()


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"HOME": str(self.root), "XDG_STATE_HOME": str(self.root / "state"),
                                                "FLEETWATCH_CONFIG_DIR": str(self.root / "config")})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.base = "http://example.com"
        self.routes = {}
        self.dest = self.root / "reference" / "page.html"
        self.w = {"kind": "source", "label": "rules", "url": self.base + "/rules", "dest": str(self.dest),
                  "index": False}
        self.ws = watches.new_watch_state(self.w)
        reg = {"indexes": {"reference": {"group": "general", "owner_session_id": SID,
                                      "docs": [{"path": str(self.root / "reference"), "include": ["**/*.md"]}]}},
               "groups": {}}
        refresh = mock.Mock()
        refresh.SETTINGS.protected_groups = ("ferpa",)
        for patch in (mock.patch.object(indexes, "load_registry", return_value=reg),
                      mock.patch.object(indexes, "refresh", return_value=refresh)):
            patch.start()
            self.addCleanup(patch.stop)
        status = self.root / "status"
        status.mkdir()
        (status / "example-session.json").write_text(json.dumps({"session": "Example Session", "sessionId": SID,
            "updated": "2026-12-01T00:00:00Z", "watches": [self.w]}))
        patch = mock.patch.object(data, "default_paths", return_value={"status": str(status),
                                                                       "sessions": str(self.root / "sessions")})
        patch.start()
        self.addCleanup(patch.stop)

    def fetcher(self, url):
        return self.routes.get(url[len(self.base):], (404, b""))

    def test_declaration_and_script_settings(self):
        self.assertEqual(watches.validate([self.w]), [self.w])
        with self.assertRaisesRegex(watches.WatchError, "twice"):
            watches.validate([self.w, self.w])
        bad = dict(self.w, method="script:other")
        watches.validate([bad])
        with self.assertRaisesRegex(ValueError, "settings.toml"):
            sources.validate(bad, SID, "Example Session")
        folder = self.root / "config"
        folder.mkdir()
        (folder / "settings.toml").write_text('[watch.fetchers]\nother = "/opt/example/fetch"\n')
        watches.validate([bad])
        from fleetwatch import dependencies
        self.assertIn("/opt/example/fetch", {tool.name for tool in dependencies.inventory()})
        with self.assertRaisesRegex(watches.WatchError, "absolute"):
            watches.validate([dict(self.w, dest="relative.html")])
        with self.assertRaisesRegex(ValueError, "never-index"):
            sources.validate(dict(self.w, dest=str(self.root / "roster" / "page.html"), index=True), SID, "Example Session")
        with self.assertRaisesRegex(watches.WatchError, "unknown key 'repo'"):
            watches.validate([dict(self.w, repo="example-org/widget")])
        with self.assertRaisesRegex(watches.WatchError, "omit text"):
            watches.validate([dict(self.w, sensitive=True, text=str(self.root / "reference" / "copy.txt"))])

    def test_curl_and_wget_command_shapes(self):
        with mock.patch.object(sources.shutil, "which", return_value="/usr/bin/curl"), \
             mock.patch.object(sources.runner, "run", return_value=mock.Mock(returncode=0, stdout=b"ok\n200")) as run:
            self.assertEqual(sources.fetch(self.w), (200, b"ok"))
            self.assertIn(sources.USER_AGENT, run.call_args.args[0])
            self.assertEqual(run.call_args.kwargs["timeout"], 90)
        with mock.patch.object(sources.shutil, "which", side_effect=[None, "/usr/bin/wget"]), \
             mock.patch.object(sources.runner, "run", return_value=mock.Mock(
                 returncode=8, stdout=b"missing", stderr=b"HTTP/1.1 404 Not Found")):
            self.assertEqual(sources.fetch(self.w), (404, b""))

    def test_partial_http_200_never_replaces_good_copy(self):
        sources.process(self.w, self.ws, SID, 1000, raw=b"<main>Good</main>")
        with mock.patch.object(sources.shutil, "which", return_value="/usr/bin/curl"), \
             mock.patch.object(sources.runner, "run", return_value=mock.Mock(
                 returncode=18, stdout=b"<main>Partial</main>\n200", stderr=b"")):
            self.assertEqual(sources.process(self.w, self.ws, SID, 2000), "failed")
        self.assertEqual(self.dest.read_bytes(), b"<main>Good</main>")

    def test_content_length_mismatch_is_failed(self):
        sources.process(self.w, self.ws, SID, 1000, raw=b"<main>Good</main>")

        def shorter(cmd, **_kwargs):
            Path(cmd[cmd.index("-D") + 1]).write_bytes(b"HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\n")
            return mock.Mock(returncode=0, stdout=b"<main>Short</main>\n200 18 https://example.com/rules", stderr=b"")

        with mock.patch.object(sources.shutil, "which", return_value="/usr/bin/curl"), \
             mock.patch.object(sources.runner, "run", side_effect=shorter):
            self.assertEqual(sources.process(self.w, self.ws, SID, 2000), "failed")
        self.assertEqual(self.dest.read_bytes(), b"<main>Good</main>")

    def test_challenge_script_inside_main_is_content(self):
        page = b"<title>Policy</title><main>Real policy<script>grecaptcha.render()</script></main>"
        self.assertEqual(sources.process(self.w, self.ws, SID, 1000, raw=page), "new")

    def test_html_implied_end_tags_and_inline_text(self):
        page = b"<main><p>co<strong>oper</strong>ate<p>Next<li>One<li>Two</main>Outside<noscript>Hidden</noscript>"
        self.assertEqual(sources.extract(page, self.w), "cooperate\nNext\nOne\nTwo")
        stray = b"<main><div><p>Intro</p></div></span><p>Fee is 50 dollars</p></main>Outside"
        self.assertEqual(sources.extract(stray, self.w), "Intro\nFee is 50 dollars")
        hidden = b"<main><noscript><p>Enable JavaScript</noscript><p>Visible</p></main>"
        self.assertEqual(sources.extract(hidden, self.w), "Visible")

    def test_failed_browser_keeps_due_and_reports_reason(self):
        w = dict(self.w, method="browser")
        ws = watches.new_watch_state(w)
        ws.update(due=True, flag="due", due_since=watches.iso(1000))
        self.assertEqual(sources.process(w, ws, SID, 2000, status=200, raw=b"bad"), "invalid")
        self.assertTrue(ws["due"])
        self.assertEqual(ws["flag"], "invalid")

    def test_unchanged_store_clears_standing_flags(self):
        for flag in ("due", "stale", "gone", "blocked"):
            ws = watches.new_watch_state(self.w)
            sources.process(self.w, ws, SID, 1000, raw=b"<main>Same</main>")
            ws.update(state=flag, flag=flag, due=True, due_since=watches.iso(1500))
            self.assertEqual(sources.process(self.w, ws, SID, 2000, raw=b"<main>Same</main>"), "unchanged")
            self.assertIsNone(ws["flag"])
            self.assertFalse(ws["due"])
            self.assertNotIn("due_since", ws)

    def test_unchanged_recheck_keeps_an_unacked_change_flagged(self):
        ws = watches.new_watch_state(self.w)
        sources.process(self.w, ws, SID, 1000, raw=b"<main>Old</main>")
        self.assertEqual(sources.process(self.w, ws, SID, 2000, raw=b"<main>New</main>"), "changed")
        self.assertEqual(sources.process(self.w, ws, SID, 3000, raw=b"<main>New</main>"), "unchanged")
        self.assertEqual(ws["flag"], "changed")

    def test_ack_keeps_signin_and_can_target_child_events(self):
        ws = watches.new_watch_state(self.w)
        ws.update(state="needs-signin", flag="needs-signin", events=[{"state": "new"}],
                  child={"flag": "changed", "events": [{"state": "changed"}]})
        doc = watches.empty_state(SID)
        doc["watches"]["source:rules"] = ws
        watches.save_state(doc)
        self.assertEqual(watches.ack(SID, "rules-follow"), 1)
        current = watches.load_state(SID)["watches"]["source:rules"]
        self.assertEqual(current["flag"], "needs-signin")
        self.assertEqual(len(current["events"]), 1)
        self.assertIsNone(current["child"]["flag"])
        self.assertEqual(watches.ack(SID, "rules"), 1)
        self.assertEqual(watches.load_state(SID)["watches"]["source:rules"]["flag"], "needs-signin")

    def test_sensitive_cursor_is_not_plaintext(self):
        w = dict(self.w, expect="csv", rows_key="id", sensitive=True)
        self.assertEqual(sources.process(w, self.ws, SID, 1000, raw=b"id,value\nsecret-key,A\n"), "new")
        self.assertNotIn("secret-key", json.dumps(self.ws))
        self.assertEqual(stat.S_IMODE((Path(sources.settings.state_dir()) / "source-cursor.key").stat().st_mode),
                         0o600)

    def test_load_state_removes_legacy_plaintext_key_from_disk(self):
        ws = watches.new_watch_state(self.w)
        ws["last_key"] = "private-row-key"
        doc = watches.empty_state(SID)
        doc["watches"]["source:rules"] = ws
        watches.save_state(doc)
        self.assertNotIn("last_key", watches.load_state(SID)["watches"]["source:rules"])
        self.assertNotIn("private-row-key", Path(watches.state_path(SID)).read_text())

    def test_sensitive_events_keep_their_own_counts(self):
        w = dict(self.w, expect="csv", rows_key="id", sensitive=True)
        sources.process(w, self.ws, SID, 1000, raw=b"id,value\nprivate-a,One\nprivate-b,Two\n")
        sources.process(w, self.ws, SID, 2000, raw=b"id,value\nprivate-a,One\nprivate-b,Two\nprivate-c,Three\n")
        self.assertEqual([event["rows_new"] for event in self.ws["events"]], [2, 1])
        doc = watches.empty_state(SID)
        doc["watches"]["source:rules"] = self.ws
        watches.save_state(doc)
        status = self.root / "status" / "example-session.json"
        status.write_text(json.dumps({"session": "Example Session", "sessionId": SID,
                                      "updated": "2026-12-01T00:00:00Z", "watches": [w]}))
        report = io.StringIO()
        watches.print_report(SID, report)
        self.assertIn("2 new rows since the last fetch", report.getvalue())
        self.assertIn("1 new rows since the last fetch", report.getvalue())
        for private in ("private-a", "private-b", "private-c"):
            self.assertNotIn(private, report.getvalue() + json.dumps(self.ws))

    def test_owned_by_registry_forms_and_history_overlap(self):
        base = {"group": "general", "docs": [{"path": str(self.root / "reference")}],
                "transcripts": {"sessions": [SID]}}
        with mock.patch.object(indexes, "load_registry", return_value={"indexes": {"listed": base}, "groups": {}}):
            sources.validate(self.w, SID)
        legacy = {"group": "general", "docs": [{"path": str(self.root / "reference")}],
                  "owner_session": "Example Session"}
        with mock.patch.object(indexes, "load_registry", return_value={"indexes": {"legacy": legacy}, "groups": {}}):
            sources.validate(self.w, SID, "Example Session")
        protected = dict(base, group="ferpa")
        with mock.patch.object(indexes, "load_registry", return_value={"indexes": {"listed": protected}, "groups": {}}):
            with self.assertRaisesRegex(ValueError, "protected"):
                sources.validate(self.w, SID)
        overlapping = {"group": "general", "owner_session_id": SID,
                       "docs": [{"path": str(self.root / "reference")}, {"path": str(self.root)}]}
        with mock.patch.object(indexes, "load_registry", return_value={"indexes": {"overlap": overlapping}, "groups": {}}):
            with self.assertRaisesRegex(ValueError, "history state folder overlaps"):
                sources.validate(self.w, SID)

    def test_plain_index_selection_refuses_nonindexed_path(self):
        plain = {"kind": "plain", "group": "general", "owner_session_id": SID,
                 "sources": [str(self.root / "reference" / "*.txt")]}
        owned = {"group": "general", "owner_session_id": SID,
                 "docs": [{"path": str(self.root / "reference")}]}
        reg = {"indexes": {"owned": owned, "plain": plain}, "groups": {}}
        with mock.patch.object(indexes, "load_registry", return_value=reg):
            with self.assertRaisesRegex(ValueError, "indexed by plain"):
                sources.validate(dict(self.w, expect="text", dest=str(self.root / "reference" / "copy.txt")), SID)

    def test_case_insensitive_refusals_keep_own_folder_exact(self):
        root = self.root / "reference"
        (root / "reports").mkdir(parents=True)
        owned = {"group": "general", "owner_session_id": SID,
                 "docs": [{"path": str(root), "include": ["reports/*.csv"]}]}
        other = {"group": "general", "owner_session_id": "cccc0001-0000-4000-8000-000000000001",
                 "docs": [{"path": str(root / "shared"), "include": ["**/*.md"]}]}
        protected = {"group": "ferpa", "owner_session_id": other["owner_session_id"],
                     "docs": [{"path": str(root / "private"), "include": ["**/*.md"]}]}
        reg = {"indexes": {"owned": owned, "other": other, "protected": protected}, "groups": {}}
        with mock.patch.object(indexes, "load_registry", return_value=reg), mock.patch.object(sources.sys, "platform", "darwin"):
            with self.assertRaisesRegex(ValueError, "indexed by owned"):
                sources.validate(dict(self.w, dest=str(root / "Reports" / "feed.csv"), sensitive=True), SID)
            with self.assertRaisesRegex(ValueError, "own folders"):
                sources.validate(dict(self.w, dest=str(root / "Shared" / "page.md"), index=True), SID)
            with self.assertRaisesRegex(ValueError, "protected"):
                sources.validate(dict(self.w, dest=str(root / "PRIVATE" / "page.md")), SID)
            with self.assertRaisesRegex(ValueError, "own folders"):
                sources.validate(dict(self.w, dest=str(self.root / "REFERENCE" / "page.html")), SID)
            allowed = dict(self.w, dest=str(root / "reports" / "feed.html"))
            self.assertEqual(sources.process(allowed, watches.new_watch_state(allowed), SID, 1000,
                                             raw=b"<main>Allowed</main>", session_name="Example Session"), "new")
            self.assertTrue((root / "reports" / "feed.html").exists())
            history = str(Path(sources.settings.state_dir()) / "SOURCES")
            reg["indexes"]["history"] = {"group": "general", "owner_session_id": other["owner_session_id"],
                                         "docs": [{"path": history}]}
            with self.assertRaisesRegex(ValueError, "history state folder overlaps"):
                sources.validate(allowed, SID)

    def test_ocr_index_selects_sensitive_image(self):
        reg = {"indexes": {"reference": {"group": "general", "owner_session_id": SID,
               "doc_options": {"ocr": True}, "docs": [{"path": str(self.root / "reference"),
               "include": ["scans/*.png"]}]}}, "groups": {}}
        with mock.patch.object(indexes, "load_registry", return_value=reg):
            with self.assertRaisesRegex(ValueError, "indexed by reference"):
                sources.validate(dict(self.w, dest=str(self.root / "reference" / "scans" / "page.png"),
                                      sensitive=True), SID)

    def test_plain_folder_glob_selects_nested_file(self):
        reg = {"indexes": {"reference": {"group": "general", "owner_session_id": SID,
               "docs": [{"path": str(self.root / "reference"), "include": ["**/*.md"]}]},
               "feed": {"kind": "plain", "group": "general", "owner_session_id": SID,
               "sources": [str(self.root / "reference" / "feeds" / "*")]}}, "groups": {}}
        with mock.patch.object(indexes, "load_registry", return_value=reg):
            with self.assertRaisesRegex(ValueError, "indexed by feed"):
                sources.validate(dict(self.w, dest=str(self.root / "reference" / "feeds" / "sub" / "feed.csv"),
                                      sensitive=True), SID)

    def test_symlinked_folder_alias_selects_canonical_file(self):
        root = self.root / "reference"
        target = root / "archive" / "2026"
        target.mkdir(parents=True)
        (root / "latest").symlink_to(target, target_is_directory=True)
        reg = {"indexes": {"reference": {"group": "general", "owner_session_id": SID,
               "docs": [{"path": str(root), "include": ["latest/*.md"]}]}}, "groups": {}}
        with mock.patch.object(indexes, "load_registry", return_value=reg):
            with self.assertRaisesRegex(ValueError, "indexed by reference"):
                sources.validate(dict(self.w, dest=str(target / "page.md")), SID)

    def test_plain_protected_and_unowned_sources_refuse_indexed_write(self):
        root = self.root / "reference"
        owned = {"group": "general", "owner_session_id": SID,
                 "docs": [{"path": str(root), "include": ["**/*.html"]}]}
        other_id = "cccc0001-0000-4000-8000-000000000001"
        protected = {"kind": "plain", "group": "ferpa", "owner_session_id": other_id,
                     "sources": [str(root / "private")]}
        unowned = {"kind": "plain", "group": "general", "owner_session_id": other_id,
                   "sources": [str(root / "team" / "*")]}
        reg = {"indexes": {"owned": owned, "protected": protected, "unowned": unowned}, "groups": {}}
        with mock.patch.object(indexes, "load_registry", return_value=reg):
            with self.assertRaisesRegex(ValueError, "protected"):
                sources.validate(dict(self.w, dest=str(root / "private" / "page.html"), index=True), SID)
            with self.assertRaisesRegex(ValueError, "own folders"):
                sources.validate(dict(self.w, dest=str(root / "team" / "sub" / "page.html"), index=True), SID)

    def test_index_true_requires_a_selecting_include(self):
        w = dict(self.w, dest=str(self.root / "reference" / "page.html"), index=True)
        from fleetwatch import write_status
        with self.assertRaisesRegex(write_status.StatusError, "no index includes .*page.html; set index: false or add an include"):
            write_status.validate({"watches": [w]}, SID, "Example Session")
        with self.assertRaisesRegex(ValueError, "no index includes .*page.html; set index: false or add an include"):
            sources.validate(w, SID, "Example Session")
        paths = {k: str(self.root / k) for k in ("sessions", "status", "jobs", "projects")}
        for folder in paths.values():
            Path(folder).mkdir(exist_ok=True)
        (Path(paths["status"]) / "example-session.json").write_text(json.dumps({
            "session": "Example Session", "sessionId": SID, "updated": "1970-01-01T00:00:00Z",
            "watches": [w]}))
        out = io.StringIO()
        watches.run(paths, now=100000, out=out, parked_path=str(self.root / "parked.json"),
                    fetcher=lambda _url: (200, b"<main>Copy</main>"))
        self.assertEqual(watches.load_state(SID)["watches"]["source:rules"]["state"], "invalid")
        self.assertIn("no index includes", watches.load_state(SID)["watches"]["source:rules"]["reason"])
        self.assertFalse(Path(w["dest"]).exists())

    def test_index_discovery_excludes_source_history_tree(self):
        from fleetwatch.memory import doc_corpus, refresh
        sources.process(self.w, self.ws, SID, 1000, raw=b"<main>Old</main>")
        sources.process(self.w, self.ws, SID, 2000, raw=b"<main>New</main>")
        history_root = Path(sources.settings.state_dir()) / "sources"
        spec = {"path": str(self.root), "include": ["**/*.txt"]}
        found = list(doc_corpus.discover(spec))
        self.assertFalse(any(p.resolve().is_relative_to(history_root.resolve()) for p, _label, _rel in found))
        plain = {"sources": [str(self.root)], "skip_dirs": []}
        self.assertFalse(any(p.resolve().is_relative_to(history_root.resolve())
                             for p in refresh.plain_source_files(plain)))

    def test_watch_marks_refresh_for_schedule_without_running_indexer(self):
        from fleetwatch.memory import refresh
        target = self.root / "reference" / "indexed.md"
        w = dict(self.w, index=True, dest=str(target), expect="text")
        ws = watches.new_watch_state(w)
        fake = mock.Mock()
        fake.ROOT = self.root / "index"
        reg = {"indexes": {"example": {"group": "general", "owner_session_id": SID,
                                       "docs": [{"path": str(self.root / "reference"),
                                                 "include": ["**/*.md"]}]}}, "groups": {}}
        with mock.patch.object(indexes, "load_registry", return_value=reg), \
             mock.patch.object(indexes, "refresh", return_value=fake):
            fake.SETTINGS.protected_groups = ()
            self.assertEqual(sources.process(w, ws, SID, 1000, raw=b"New", session_name="Example Session"), "new")
            fake.main.assert_not_called()
            marker = fake.ROOT / "example" / "state" / "refresh_requested"
            self.assertTrue(marker.exists())
            self.assertTrue(ws["index_pending"])
            doc = watches.empty_state(SID)
            doc["watches"]["source:rules"] = ws
            watches.save_state(doc)
        old_root = refresh.ROOT
        self.addCleanup(setattr, refresh, "ROOT", old_root)
        refresh.ROOT = fake.ROOT
        plain = {"kind": "plain", "sources": [], "refresh": [], "index_file": str(self.root / "index" / "example" / "index.db")}
        with mock.patch.object(refresh, "run_plain", return_value=True) as run_plain:
            self.assertTrue(refresh.run_one({"indexes": {"example": plain}}, "example",
                                            argparse.Namespace(build=False, full=False)))
            self.assertTrue(run_plain.call_args.args[2].build)
        self.assertFalse(marker.exists())
        self.assertFalse(watches.load_state(SID)["watches"]["source:rules"]["index_pending"])

    def test_owner_root_selection_and_symlink_confinement(self):
        with mock.patch.object(indexes, "load_registry", return_value={"indexes": {}, "groups": {}}):
            with self.assertRaisesRegex(ValueError, "own folders"):
                sources.validate(self.w, SID)
        with self.assertRaisesRegex(ValueError, "fleetwatch or Claude"):
            sources.validate(dict(self.w, dest=str(self.root / "config" / "settings.toml")), SID)
        linked = self.root / "reference" / "linked"
        linked.parent.mkdir(exist_ok=True)
        linked.symlink_to(self.root / "elsewhere", target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "own folders"):
            sources.validate(dict(self.w, dest=str(linked / "page.html")), SID)
        with self.assertRaisesRegex(ValueError, "indexed by reference"):
            sources.validate(dict(self.w, dest=str(self.root / "reference" / "listed.md")), SID)

    def test_index_false_rejects_selected_path(self):
        with self.assertRaisesRegex(ValueError, "indexed by reference"):
            sources.validate(dict(self.w, dest=str(self.root / "reference" / "listed.md")), SID)

    def test_write_status_checks_source_owner_at_declaration(self):
        from fleetwatch import write_status
        payload = {"watches": [dict(self.w, dest=str(self.root / "elsewhere" / "page.html"))]}
        with self.assertRaisesRegex(write_status.StatusError, "own folders"):
            write_status.validate(payload, SID, "Example Session")

    def test_browser_store_requires_exact_owner_approval(self):
        from fleetwatch import write_status
        w = dict(self.w, method="browser")
        status = self.root / "status" / "example-session.json"
        status.write_text(json.dumps({"session": "Example Session", "sessionId": SID,
                                      "updated": "2026-12-01T00:00:00Z", "watches": [w]}))
        saved = self.root / "saved.html"
        saved.write_text("<main>Copy</main>")
        with mock.patch.object(write_status, "find_session", return_value=("Example Session", SID)):
            err = io.StringIO()
            self.assertEqual(watches.main(["--status-dir", str(status.parent), "store", "rules", str(saved)],
                                          out=io.StringIO(), err=err), 2)
            self.assertIn("settings.toml [watch.downloads]", err.getvalue())
            config = self.root / "config"
            config.mkdir(exist_ok=True)
            (config / "settings.toml").write_text('[watch.downloads]\nrules = "http://example.com/rules"\n')
            self.assertEqual(watches.main(["store", "rules", str(saved), "--status-dir", str(status.parent)],
                                          out=io.StringIO()), 0)

    def test_run_now_invalid_declaration_prints_error(self):
        from fleetwatch import write_status
        status = self.root / "status" / "example-session.json"
        status.write_text(json.dumps({"session": "Example Session", "sessionId": SID,
                                      "updated": "2026-12-01T00:00:00Z",
                                      "watches": [dict(self.w, downloads_approved="2026-12-01")]}))
        with mock.patch.object(write_status, "find_session", return_value=("Example Session", SID)):
            err = io.StringIO()
            self.assertEqual(watches.main(["run", "--now", "rules", "--status-dir", str(status.parent)],
                                          out=io.StringIO(), err=err), 2)
            self.assertIn("downloads_approved", err.getvalue())

    def test_now_preserves_scheduled_record_and_checked(self):
        paths = {k: str(self.root / k) for k in ("sessions", "status", "jobs", "projects")}
        for path in paths.values():
            Path(path).mkdir(exist_ok=True)
        (Path(paths["status"]) / "example-session.json").write_text(json.dumps({
            "session": "Example Session", "sessionId": SID, "updated": "1970-01-01T00:00:00Z",
            "watches": [self.w]}))
        watches.run(paths, now=100000, out=io.StringIO(), parked_path=str(self.root / "parked.json"),
                    fetcher=lambda _url: (200, b"<main>First</main>"))
        before = Path(watches.run_path()).read_bytes()
        checked = watches.load_state(SID)["checked"]
        watches.run(paths, now=100100, out=io.StringIO(), parked_path=str(self.root / "parked.json"),
                    now_labels={"rules"}, caller_sid=SID,
                    fetcher=lambda _url: (200, b"<main>Second</main>"))
        self.assertEqual(Path(watches.run_path()).read_bytes(), before)
        self.assertEqual(watches.load_state(SID)["checked"], checked)

    def test_github_runs_first_and_source_fetch_has_no_session_lock(self):
        paths = {k: str(self.root / k) for k in ("sessions", "status", "jobs", "projects")}
        for path in paths.values():
            Path(path).mkdir(exist_ok=True)
        gh_watch = {"kind": "external_activity", "repo": "example-org/widget"}
        (Path(paths["status"]) / "example-session.json").write_text(json.dumps({
            "session": "Example Session", "sessionId": SID, "updated": "1970-01-01T00:00:00Z",
            "watches": [self.w, gh_watch]}))
        order = []

        def fetch(_url):
            with watches.locked(SID, block=False) as free:
                self.assertTrue(free, "network fetch held the session lock")
            order.append("source")
            return 200, b"<main>Copy</main>"

        def evaluate(*_args):
            order.append("github")
            return {}, None

        with mock.patch.object(watches, "owner_state", return_value="quiet"), \
             mock.patch.object(watches, "evaluate", side_effect=evaluate), \
             mock.patch.object(watches, "merge", return_value=0):
            watches.run(paths, now=100000, out=io.StringIO(), parked_path=str(self.root / "parked.json"),
                        fetcher=fetch)
        self.assertEqual(order, ["github", "source"])

    def test_runtime_invalid_keeps_github_watch(self):
        paths = {k: str(self.root / k) for k in ("sessions", "status", "jobs", "projects")}
        for path in paths.values():
            Path(path).mkdir(exist_ok=True)
        gh_watch = {"kind": "external_activity", "repo": "example-org/widget"}
        (Path(paths["status"]) / "example-session.json").write_text(json.dumps({
            "session": "Example Session", "sessionId": SID, "updated": "1970-01-01T00:00:00Z",
            "watches": [self.w, gh_watch]}))
        real_validate = sources.validate

        def unavailable(w, sid=None, session_name=None):
            if sid:
                raise ValueError("fetcher unavailable")
            return real_validate(w)

        with mock.patch.object(watches, "owner_state", return_value="quiet"), \
             mock.patch.object(watches, "evaluate", return_value=({}, None)), \
             mock.patch.object(watches, "merge", return_value=0), \
             mock.patch.object(sources, "validate", side_effect=unavailable):
            watches.run(paths, now=100000, out=io.StringIO(), parked_path=str(self.root / "parked.json"))
        state = watches.load_state(SID)["watches"]
        self.assertIn("external_activity:example-org/widget", state)
        self.assertEqual(state["source:rules"]["state"], "invalid")
        self.assertIn("fetcher unavailable", state["source:rules"]["reason"])

    def test_bad_source_does_not_skip_other_watches(self):
        paths = {k: str(self.root / k) for k in ("sessions", "status", "jobs", "projects")}
        for path in paths.values():
            Path(path).mkdir(exist_ok=True)
        bad = dict(self.w, label="bad", dest=str(self.root / "reference" / ".hidden" / "copy.html"))
        good = dict(self.w, label="good", dest=str(self.root / "reference" / "good.html"))
        github = {"kind": "external_activity", "repo": "example-org/widget"}
        (Path(paths["status"]) / "example-session.json").write_text(json.dumps({
            "session": "Example Session", "sessionId": SID, "updated": "1970-01-01T00:00:00Z",
            "watches": [bad, good, github]}))
        with mock.patch.object(watches, "owner_state", return_value="quiet"), \
             mock.patch.object(watches, "evaluate", return_value=({}, None)) as evaluate, \
             mock.patch.object(watches, "merge", return_value=0):
            out = io.StringIO()
            watches.run(paths, now=100000, out=out, parked_path=str(self.root / "parked.json"),
                        fetcher=lambda _url: (200, b"<main>Copy</main>"))
        state = watches.load_state(SID)["watches"]
        self.assertEqual(state["source:bad"]["state"], "invalid")
        self.assertIn("dotfile", state["source:bad"]["reason"])
        self.assertEqual(state["source:good"]["state"], "new")
        self.assertTrue(evaluate.called)

    def test_pair_publish_failure_rolls_back_raw(self):
        w = dict(self.w, text=str(self.root / "reference" / "page.txt"))
        ws = watches.new_watch_state(w)
        self.assertEqual(sources.process(w, ws, SID, 1000, raw=b"<main>Old</main>"), "new")
        original = sources.os.replace
        calls = 0

        def fail_second(src, dst):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("text publish failed")
            return original(src, dst)

        with mock.patch.object(sources.os, "replace", side_effect=fail_second):
            self.assertEqual(sources.process(w, ws, SID, 2000, raw=b"<main>New</main>"), "failed")
        self.assertEqual(self.dest.read_bytes(), b"<main>Old</main>")
        self.assertEqual(Path(w["text"]).read_text(), "Old")

    def test_deleted_output_restored_and_existing_mode_kept(self):
        w = dict(self.w, text=str(self.root / "reference" / "page.txt"))
        ws = watches.new_watch_state(w)
        self.assertEqual(sources.process(w, ws, SID, 1000, raw=b"<main>Same</main>"), "new")
        self.dest.chmod(0o640)
        Path(w["text"]).unlink()
        self.assertEqual(sources.process(w, ws, SID, 2000, raw=b"<main>Same</main>"), "changed")
        self.assertEqual(self.dest.read_bytes(), b"<main>Same</main>")
        self.assertEqual(Path(w["text"]).read_text(), "Same")
        self.assertEqual(stat.S_IMODE(self.dest.stat().st_mode), 0o640)

    def test_xlsx_rows_scan_beyond_converter_cap(self):
        from openpyxl import Workbook
        book = Workbook()
        book.active.append(["id", "name"])
        for i in range(1, 503):
            book.active.append([i, "Example"])
        out = io.BytesIO()
        book.save(out)
        w = dict(self.w, expect="xlsx", rows_key="id")
        with mock.patch("fleetwatch.memory.doc_corpus.to_markdown", return_value="capped conversion"):
            self.assertEqual(sources.process(w, self.ws, SID, 1000, raw=out.getvalue()), "new")
        self.assertEqual(self.ws["rows_new"], 502)

    def test_missing_openpyxl_marks_source_invalid(self):
        w = dict(self.w, expect="xlsx", rows_key="id")
        self.ws.update(due=True, flag="due")
        raw = document_fixture("xlsx")
        with mock.patch("fleetwatch.memory.doc_corpus.to_markdown", return_value="Table text"), \
             mock.patch.dict(sys.modules, {"openpyxl": None}):
            self.assertEqual(sources.process(w, self.ws, SID, 1000, raw=raw), "invalid")
        self.assertIn("openpyxl", self.ws["reason"])
        self.assertTrue(self.ws["due"])

    def test_html_noise_change_history_and_mtime(self):
        self.routes["/rules"] = (200, b'<html><main data-cfemail="123">Policy A</main></html>')
        self.assertEqual(sources.process(self.w, self.ws, SID, 1000, fetcher=self.fetcher), "new")
        before = self.dest.stat().st_mtime_ns
        self.routes["/rules"] = (200, b'<html><main data-cfemail="456">Policy A</main></html>')
        self.assertEqual(sources.process(self.w, self.ws, SID, 2000, fetcher=self.fetcher), "unchanged")
        self.assertEqual(self.dest.stat().st_mtime_ns, before)
        self.routes["/rules"] = (200, b'<html><main>Policy B</main></html>')
        self.assertEqual(sources.process(self.w, self.ws, SID, 3000, fetcher=self.fetcher), "changed")
        out = io.StringIO()
        sources.history(SID, "rules", diff=[], out=out)
        self.assertIn("Policy B", out.getvalue())
        self.assertNotIn("Policy B", json.dumps(self.ws))
        versions = list((Path(sources.settings.state_dir()) / "sources" / SID / "rules").glob("*.txt"))
        self.assertEqual(len(versions), 1)
        out = io.StringIO()
        sources.history(SID, "rules", show=versions[0].stem, out=out)
        self.assertIn("Policy A", out.getvalue())
        self.routes["/rules"] = (200, b'<html><main>Policy C</main></html>')
        self.assertEqual(sources.process(self.w, self.ws, SID, 4000, fetcher=self.fetcher), "changed")
        out = io.StringIO()
        sources.history(SID, "rules", out=out)
        listed = out.getvalue().splitlines()
        self.assertEqual(len(listed), 3)
        out = io.StringIO()
        sources.history(SID, "rules", diff=listed[:2], out=out)
        self.assertIn("Policy B", out.getvalue())
        with self.assertRaisesRegex(ValueError, "source label"):
            sources.history(SID, "../outside", out=io.StringIO())

    def test_errors_keep_good_copy(self):
        self.routes["/rules"] = (200, b"<body>Good</body>")
        sources.process(self.w, self.ws, SID, 1000, fetcher=self.fetcher)
        for status, body, expected in [(404, b"", "gone"), (403, b"", "blocked"),
                                       (200, b"<body>captcha</body>", "blocked"),
                                       (200, b"no marker", "invalid")]:
            self.routes["/rules"] = (status, body)
            self.assertEqual(sources.process(self.w, self.ws, SID, 2000, fetcher=self.fetcher), expected)
            self.assertEqual(self.dest.read_bytes(), b"<body>Good</body>")

    def test_default_normalization_and_ignore(self):
        w = dict(self.w, expect="text", ignore=[r"Updated \d+"])
        first = b"Policy /page?ver=123&_wpnonce=abc Updated 12"
        second = b"Policy /page?ver=456&_wpnonce=xyz Updated 99"
        self.assertEqual(sources.process(w, self.ws, SID, 1000, raw=first), "new")
        self.assertEqual(sources.process(w, self.ws, SID, 2000, raw=second), "unchanged")

    def test_html_region_fallback_and_id(self):
        page = b'<html><body><script>noise</script><article id="content">Rule<br>Second</article></body></html>'
        self.assertEqual(sources.extract(page, self.w), "Rule\nSecond")
        self.assertEqual(sources.extract(page, dict(self.w, extract="#content")), "Rule\nSecond")

    def test_csv_rows_and_sensitive(self):
        w = dict(self.w, expect="csv", rows_key="id", sensitive=True)
        self.routes["/rules"] = (200, b"id,value\n1,A\n2,B\n")
        self.assertEqual(sources.process(w, self.ws, SID, 1000, fetcher=self.fetcher), "new")
        self.assertEqual(self.ws["rows_new"], 2)
        self.routes["/rules"] = (200, b"id,value\n1,C\n2,B\n")
        self.assertEqual(sources.process(w, self.ws, SID, 2000, fetcher=self.fetcher), "unchanged")
        self.routes["/rules"] = (200, b"id,value\n1,C\n2,B\n3,D\n")
        self.assertEqual(sources.process(w, self.ws, SID, 3000, fetcher=self.fetcher), "changed")
        self.assertEqual(self.ws["rows_new"], 1)
        self.assertFalse((Path(sources.settings.state_dir()) / "sources" / SID / "rules").exists())
        self.routes["/rules"] = (200, b"other,value\n4,E\n")
        self.assertEqual(sources.process(w, self.ws, SID, 4000, fetcher=self.fetcher), "invalid")
        self.assertIn(b"3,D", self.dest.read_bytes())

    def test_converters_are_reused_and_reindex_once(self):
        index = mock.Mock()
        for kind in ("pdf", "docx", "xlsx"):
            marker = document_fixture(kind)
            w = dict(self.w, expect=kind, index=True, dest=str(self.root / "reference" / ("copy." + kind)))
            ws = watches.new_watch_state(w)
            with mock.patch("fleetwatch.memory.doc_corpus.to_markdown", return_value="Reference text") as convert:
                sources.process(w, ws, SID, 1000, raw=marker, indexer=index)
                sources.process(w, ws, SID, 2000, raw=marker, indexer=index)
                self.assertEqual(convert.call_count, 2)
        self.assertEqual(index.call_count, 3)

    def test_xlsx_rows_by_key(self):
        w = dict(self.w, expect="xlsx", rows_key="id", sheet="Sheet", index=False)
        with mock.patch("fleetwatch.memory.doc_corpus.to_markdown", return_value="Table text"):
            self.assertEqual(sources.process(w, self.ws, SID, 1000, raw=document_fixture("xlsx")), "new")
        self.assertEqual(self.ws["rows_new"], 1)
        self.assertNotIn("last_key", self.ws)
        self.assertEqual(len(self.ws["last_cursor"]), 64)

    def test_follow_same_host(self):
        w = dict(self.w, follow={"link": r"policy-v\d+\.pdf", "dest": str(self.root / "reference" / "policy.pdf")})
        self.routes["/rules"] = (200, b'<body><a href="/policy-v2.pdf">Current</a></body>')
        self.routes["/policy-v2.pdf"] = (200, b"%PDF-1.4\n")
        with mock.patch("fleetwatch.memory.doc_corpus.to_markdown", return_value="PDF text"):
            sources.process(w, self.ws, SID, 1000, fetcher=self.fetcher)
            self.assertEqual(sources.follow(w, self.ws, SID, 1000, fetcher=self.fetcher), "new")
        self.assertTrue((self.root / "reference" / "policy.pdf").exists())
        self.routes["/rules"] = (200, b'<body><a href="/policy-v3.pdf">Current</a></body>')
        self.routes["/policy-v3.pdf"] = (200, b"%PDF-1.4\n")
        captured = []
        self.assertEqual(sources.process(w, self.ws, SID, 2000, fetcher=self.fetcher, capture=captured), "unchanged")
        with mock.patch("fleetwatch.memory.doc_corpus.to_markdown", return_value="PDF text"):
            sources.follow(w, self.ws, SID, 2000, fetcher=self.fetcher, page=captured[0])
        self.assertTrue(self.ws["link_changed"])

    def test_follow_unescapes_href_and_blocks_offhost_redirect(self):
        w = dict(self.w, follow={"link": r"current\.pdf", "dest": str(self.root / "reference" / "copy.pdf")})
        page = b'<main><a href="/current.pdf?x=1&amp;v=2">Current</a></main>'
        self.assertEqual(sources.follow_candidate(w, page), "http://example.com/current.pdf?x=1&v=2")
        child = sources.child_watch(w, "http://example.com/current.pdf?x=1&v=2")
        self.assertEqual(child["expect"], "pdf")
        self.assertEqual(sources._link_identity("http://example.com/current.pdf?v=2"),
                         sources._link_identity("http://example.com/current.pdf?v=3"))
        child["_follow_host"] = "example.com"

        def offhost(cmd, **_kwargs):
            return mock.Mock(returncode=0,
                             stdout=b"%PDF-1.4\n\n200 9 https://elsewhere.example/current.pdf", stderr=b"")

        with mock.patch.object(sources.shutil, "which", return_value="/usr/bin/curl"), \
             mock.patch.object(sources.runner, "run", side_effect=offhost):
            ws = watches.new_watch_state(child)
            self.assertEqual(sources.process(child, ws, SID, 1000), "blocked")
            self.assertEqual(ws["reason"], "redirected off host")

    def test_browser_follow_is_manual_and_child_can_be_stored(self):
        from fleetwatch import write_status
        w = dict(self.w, method="browser", follow={"link": r"current\.pdf",
                                                  "dest": str(self.root / "reference" / "current.pdf")})
        page = b'<body><a href="/current.pdf">Current</a></body>'
        sources.process(w, self.ws, SID, 1000, raw=page)
        forbidden = mock.Mock(side_effect=AssertionError("browser child must not fetch"))
        self.assertEqual(sources.follow(w, self.ws, SID, 1000, fetcher=forbidden, page=page), "due")
        forbidden.assert_not_called()
        paths = {k: str(self.root / k) for k in ("sessions", "status", "jobs", "projects")}
        for path in paths.values():
            Path(path).mkdir(exist_ok=True)
        (Path(paths["status"]) / "example-session.json").write_text(json.dumps({
            "session": "Example Session", "sessionId": SID, "updated": "2026-12-01T00:00:00Z", "watches": [w]}))
        doc = watches.empty_state(SID)
        doc["watches"]["source:rules"] = self.ws
        watches.save_state(doc)
        report = io.StringIO()
        watches.print_report(SID, report, paths=paths)
        self.assertIn("export needs the owner's approval in settings.toml [watch.downloads]: rules-follow", report.getvalue())
        config = self.root / "config"
        config.mkdir(exist_ok=True)
        (config / "settings.toml").write_text('[watch.downloads]\nrules-follow = "http://example.com/current.pdf"\n')
        saved = self.root / "saved.pdf"
        saved.write_bytes(document_fixture("pdf"))
        with mock.patch.object(data, "default_paths", return_value=paths), \
             mock.patch.object(write_status, "find_session", return_value=("Example Session", SID)), \
             mock.patch("fleetwatch.memory.doc_corpus.to_markdown", return_value="PDF text"):
            out = io.StringIO()
            self.assertEqual(watches.main(["store", "rules-follow", str(saved)], out=out), 0)
            self.assertIn("rules-follow: new", out.getvalue())
            self.dest.write_bytes(b'<body><a href="/current.pdf?edition=2">Current</a></body>')
            err = io.StringIO()
            self.assertEqual(watches.main(["store", "rules-follow", str(saved)], out=io.StringIO(), err=err), 2)
            self.assertIn("settings.toml [watch.downloads]", err.getvalue())
        self.assertEqual((self.root / "reference" / "current.pdf").read_bytes(), saved.read_bytes())

    def test_due_windows_and_signin(self):
        self.assertTrue(sources.due(self.w, self.ws, 100000))
        self.ws["state"] = "needs-signin"
        self.assertFalse(sources.due(self.w, self.ws, 100000, force=True))
        self.ws["state"] = "due"
        self.assertTrue(sources.due(self.w, self.ws, 100000, force=True))
        window = dict(self.w, **{"from": "2026-12-08", "until": "2026-12-09",
                                 "hours": "08:00-18:00", "days": "mon-fri"})
        self.assertTrue(sources.due(window, self.ws, datetime(2026, 12, 8, 9).timestamp()))
        self.assertFalse(sources.due(window, self.ws, datetime(2026, 12, 8, 19).timestamp()))
        self.assertFalse(sources.due(window, self.ws, datetime(2026, 12, 10, 9).timestamp()))

    def test_index_failure_retries_without_overwriting(self):
        w = dict(self.w, index=True)
        broken = mock.Mock(side_effect=ValueError("index busy"))
        self.assertEqual(sources.process(w, self.ws, SID, 1000, raw=b"<main>Rule</main>", indexer=broken), "new")
        self.assertTrue(self.ws["index_pending"])
        before = self.dest.stat().st_mtime_ns
        ready = mock.Mock()
        self.assertEqual(sources.process(w, self.ws, SID, 2000, raw=b"<main>Rule</main>", indexer=ready), "unchanged")
        self.assertEqual(self.dest.stat().st_mtime_ns, before)
        ready.assert_called_once_with(str(self.dest))
        self.assertFalse(self.ws["index_pending"])

    def test_registry_refuses_protected_and_sensitive_index_folder(self):
        from fleetwatch import indexes
        docs = self.root / "reference"
        reg = {"indexes": {"private": {"group": "ferpa", "owner_session_id": SID,
                                      "docs": [{"path": str(docs), "include": ["**/*.html"]}]}},
               "groups": {"ferpa": {"readers": []}}}
        refresh = mock.Mock()
        refresh.SETTINGS.protected_groups = ("ferpa",)
        with mock.patch.object(indexes, "load_registry", return_value=reg), mock.patch.object(indexes, "refresh", return_value=refresh):
            with self.assertRaisesRegex(ValueError, "protected"):
                sources.validate(self.w, SID, "Example Session")
        reg["indexes"]["private"]["group"] = "general"
        with mock.patch.object(indexes, "load_registry", return_value=reg), mock.patch.object(indexes, "refresh", return_value=refresh):
            with self.assertRaisesRegex(ValueError, "indexed by private"):
                sources.validate(dict(self.w, sensitive=True), SID, "Example Session")
        reg["indexes"]["private"]["owner_session_id"] = SID
        elsewhere = dict(self.w, dest=str(self.root.parent / "elsewhere-example" / "page.html"))
        with mock.patch.object(indexes, "load_registry", return_value=reg), mock.patch.object(indexes, "refresh", return_value=refresh):
            with self.assertRaisesRegex(ValueError, "own folders"):
                sources.validate(elsewhere, SID)

    def test_browser_download_needs_owner_approval(self):
        w = dict(self.w, expect="pdf", method="browser")
        status = {"version": 1, "sessionId": SID, "session": "Example Session", "owner_state": "stopped",
                  "checked": None, "watches": {"source:rules": dict(watches.new_watch_state(w), state="due", flag="due", due=True)}}
        watches.save_state(status)
        paths = {"status": str(self.root / "status")}
        Path(paths["status"]).mkdir(exist_ok=True)
        (Path(paths["status"]) / "example-session.json").write_text(json.dumps({
            "session": "Example Session", "sessionId": SID, "updated": "2026-12-01T00:00:00Z", "watches": [w]}))
        out = io.StringIO()
        watches.print_report(SID, out, paths=paths)
        self.assertIn("export needs the owner's approval in settings.toml [watch.downloads]", out.getvalue())

    def test_run_now_browser_report_and_store(self):
        from fleetwatch import write_status
        config = self.root / "config"
        config.mkdir(exist_ok=True)
        (config / "settings.toml").write_text('[watch.downloads]\nexport = "http://example.com/export"\n')
        paths = {k: str(self.root / k) for k in ("sessions", "status", "jobs", "projects")}
        for path in paths.values():
            Path(path).mkdir(exist_ok=True)
        browser = dict(self.w, label="export", method="browser", url=self.base + "/export",
                       dest=str(self.root / "reference" / "export.html"))
        sf = {"session": "Example Session", "sessionId": SID, "updated": "1970-01-01T00:00:00Z",
              "watches": [self.w, browser]}
        (Path(paths["status"]) / "example-session.json").write_text(json.dumps(sf))
        self.routes["/rules"] = (200, b"<main>First</main>")
        out = io.StringIO()
        watches.run(paths, now=100000, out=out, parked_path=str(self.root / "parked.json"),
                    fetcher=self.fetcher)
        self.assertIn("source:rules · new", out.getvalue())
        self.assertIn("source:export · due", out.getvalue())
        self.routes["/rules"] = (200, b"<main>Second</main>")
        out = io.StringIO()
        watches.run(paths, now=100100, out=out, parked_path=str(self.root / "parked.json"),
                    now_labels={"rules"}, caller_sid=SID, fetcher=self.fetcher)
        self.assertIn("source:rules · changed", out.getvalue())
        report = io.StringIO()
        watches.print_report(SID, report, paths=paths)
        self.assertIn("due to fetch: export", report.getvalue())
        self.assertIn("fleetwatch watch history rules --diff", report.getvalue())
        with mock.patch.object(watches, "owner_state", return_value="active"):
            active = io.StringIO()
            watches.run(paths, now=100100 + 86400, out=active,
                        parked_path=str(self.root / "parked.json"), fetcher=self.fetcher)
            self.assertIn("source:rules · unchanged", active.getvalue())
        watches.run(paths, now=100000 + 4 * 86400, out=io.StringIO(),
                    parked_path=str(self.root / "parked.json"), fetcher=self.fetcher)
        self.assertEqual(watches.load_state(SID)["watches"]["source:export"]["flag"], "stale")
        report = io.StringIO()
        watches.print_report(SID, report, paths=paths)
        self.assertIn("export: stale", report.getvalue())
        self.assertNotIn("due to fetch: export", report.getvalue())
        saved = self.root / "saved.html"
        saved.write_text("<main>Exported</main>")
        with mock.patch.object(data, "default_paths", return_value=paths), mock.patch.object(write_status, "find_session", return_value=("Example Session", SID)):
            output = io.StringIO()
            self.assertEqual(watches.main(["store", "export", str(saved)], out=output), 0)
            self.assertIn("export: new", output.getvalue())
            versions = io.StringIO()
            self.assertEqual(watches.main(["history", "export"], out=versions), 0)
            self.assertIn("current", versions.getvalue())
            self.assertEqual(watches.main(["store", "export", "--needs-signin"], out=io.StringIO()), 0)
            report = io.StringIO()
            watches.main(["report"], out=report)
            self.assertIn("blocked: needs sign-in", report.getvalue())
            self.assertNotIn("due to fetch: export", report.getvalue())
            self.assertEqual(watches.main(["store", "export", "--resume"], out=io.StringIO()), 0)
            with mock.patch.object(sources, "fetch", return_value=(200, b"<main>Third</main>")):
                output = io.StringIO()
                self.assertEqual(watches.main(["run", "--now", "rules"], out=output), 0)
                self.assertIn("source:rules · changed", output.getvalue())
        self.assertEqual(Path(browser["dest"]).read_text(), "<main>Exported</main>")
        self.assertGreater(watches.ack(SID, "rules"), 0)
        report = io.StringIO()
        watches.print_report(SID, report, paths=paths)
        self.assertNotIn("rules: changed at", report.getvalue())


if __name__ == "__main__":
    unittest.main()
