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
from tests import no_system_policy  # noqa: F401  (never this machine's real lock)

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
        # A follow child whose own target no include selects is rejected at declaration too.
        parent_ok = dict(self.w, dest=str(self.root / "reference" / "page.html"),
                         text=str(self.root / "reference" / "page.md"), index=True)
        child_txt = dict(parent_ok, follow={"link": r"\.pdf$",
                                            "dest": str(self.root / "reference" / "guide.pdf"),
                                            "text": str(self.root / "reference" / "guide.txt")})
        with self.assertRaisesRegex(write_status.StatusError, "no index includes .*guide.txt; set index: false or add an include"):
            write_status.validate({"watches": [child_txt]}, SID, "Example Session")
        with self.assertRaisesRegex(ValueError, "no index includes .*guide.txt; set index: false or add an include"):
            sources.validate(child_txt, SID, "Example Session")
        child_pdf = dict(parent_ok, follow={"link": r"\.pdf$",
                                            "dest": str(self.root / "reference" / "guide.pdf")})
        with self.assertRaisesRegex(write_status.StatusError, "no index includes .*guide.pdf; set index: false or add an include"):
            write_status.validate({"watches": [child_pdf]}, SID, "Example Session")
        child_md = dict(parent_ok, follow={"link": r"\.pdf$",
                                           "dest": str(self.root / "reference" / "guide.pdf"),
                                           "text": str(self.root / "reference" / "guide.md")})
        sources.validate(child_md, SID, "Example Session")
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

    def test_symlink_check_prunes_skip_dirs_dotfiles_and_unmatched_globs(self):
        root = self.root / "reference"
        target = root / "archive" / "2026"
        target.mkdir(parents=True)
        (root / "node_modules" / "pkg" / "deep").mkdir(parents=True)
        (root / ".git" / "objects" / "aa").mkdir(parents=True)
        (root / "unrelated" / "sub").mkdir(parents=True)
        # Symlinks inside skipped or dot folders never make a file indexed.
        (root / "node_modules" / "alias").symlink_to(target, target_is_directory=True)
        (root / ".git" / "alias").symlink_to(target, target_is_directory=True)
        reg = {"indexes": {"reference": {"group": "general", "owner_session_id": SID,
               "docs": [{"path": str(root), "include": ["**/*.md"], "exclude": ["archive"]}]}}, "groups": {}}
        real_walk = os.walk
        entered = []

        def tracked_walk(top, *args, **kwargs):
            for folder, dirs, files in real_walk(top, *args, **kwargs):
                entered.append(Path(folder))
                yield folder, dirs, files

        with mock.patch.object(indexes, "load_registry", return_value=reg), \
             mock.patch.object(sources.os, "walk", side_effect=tracked_walk):
            # Non-matching extension skips os.walk completely.
            sources.validate(dict(self.w, dest=str(root / "page.html"), index=False), SID)
            self.assertEqual(entered, [])
            # Excluded .md walks only non-skipped, non-excluded folders and ignores skipped symlinks.
            sources.validate(dict(self.w, dest=str(target / "page.md"), index=False), SID)
            self.assertFalse(any("node_modules" in p.parts or ".git" in p.parts or "archive" in p.parts
                                 for p in entered))
            # A real symlink outside skipped folders still catches an index: false violation.
            (root / "current").symlink_to(target, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "indexed by reference"):
                sources.validate(dict(self.w, dest=str(target / "page.md"), index=False), SID)

        # Depth-limited includes do not descend into unrelated trees.
        entered.clear()
        reg_shallow = {"indexes": {"reference": {"group": "general", "owner_session_id": SID,
                       "docs": [{"path": str(root), "include": ["latest/*.md"]}]}}, "groups": {}}
        with mock.patch.object(indexes, "load_registry", return_value=reg_shallow), \
             mock.patch.object(sources.os, "walk", side_effect=tracked_walk):
            sources.validate(dict(self.w, dest=str(target / "page.md"), index=False), SID)
            self.assertEqual(entered, [root.resolve()])
            (root / "latest").symlink_to(target, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "indexed by reference"):
                sources.validate(dict(self.w, dest=str(target / "page.md"), index=False), SID)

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

    def test_deleted_output_restored_as_unchanged_and_existing_mode_kept(self):
        w = dict(self.w, text=str(self.root / "reference" / "page.txt"))
        ws = watches.new_watch_state(w)
        self.assertEqual(sources.process(w, ws, SID, 1000, raw=b"<main>Same</main>"), "new")
        ws["flag"] = None
        changed_at = ws["changed_at"]
        self.dest.chmod(0o640)
        Path(w["text"]).unlink()
        self.assertEqual(sources.process(w, ws, SID, 2000, raw=b"<main>Same</main>"), "unchanged")
        self.assertEqual(self.dest.read_bytes(), b"<main>Same</main>")
        self.assertEqual(Path(w["text"]).read_text(), "Same")
        self.assertEqual(stat.S_IMODE(self.dest.stat().st_mode), 0o640)
        self.assertIsNone(ws["flag"])
        self.assertEqual(ws["changed_at"], changed_at)
        self.assertEqual(len(ws["events"]), 1)
        history = Path(sources.settings.state_dir()) / "sources" / SID / "rules"
        self.assertEqual(list(history.glob("*.diff")), [])
        # Restoring a deleted dest also reports unchanged and triggers re-indexing when indexed.
        self.dest.unlink()
        indexed = mock.Mock()
        self.assertEqual(sources.process(dict(w, index=True), ws, SID, 3000, raw=b"<main>Same</main>",
                                         indexer=indexed), "unchanged")
        self.assertEqual(self.dest.read_bytes(), b"<main>Same</main>")
        indexed.assert_called_once_with(w["text"])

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
        for status, body, expected in [(200, b"no marker", "invalid"),
                                       (404, b"", "gone"), (403, b"", "blocked"),
                                       (200, b"no marker", "invalid"),
                                       (200, b"<body>captcha</body>", "blocked"),
                                       (200, b"no marker", "invalid"),
                                       (500, b"", "failed")]:
            self.routes["/rules"] = (status, body)
            self.assertEqual(sources.process(self.w, self.ws, SID, 2000, fetcher=self.fetcher), expected)
            self.assertEqual(self.dest.read_bytes(), b"<body>Good</body>")
            if expected == "invalid":
                self.assertIn("region", self.ws.get("reason", ""))
            else:
                self.assertNotIn("reason", self.ws)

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
        self.routes["/policy-v2.pdf"] = (200, b"%PDF-1.4\nv2\n")
        with mock.patch("fleetwatch.memory.doc_corpus.to_markdown", return_value="PDF v2"):
            sources.process(w, self.ws, SID, 1000, fetcher=self.fetcher)
            self.assertEqual(sources.follow(w, self.ws, SID, 1000, fetcher=self.fetcher), "new")
        policy_dest = self.root / "reference" / "policy.pdf"
        self.assertEqual(policy_dest.read_bytes(), b"%PDF-1.4\nv2\n")
        self.assertEqual(self.ws["child"]["target_url"], "http://example.com/policy-v2.pdf")
        self.routes["/rules"] = (200, b'<body><a href="/policy-v3.pdf">Current</a></body>')
        self.routes["/policy-v3.pdf"] = (200, b"%PDF-1.4\nv3\n")
        captured = []
        self.assertEqual(sources.process(w, self.ws, SID, 2000, fetcher=self.fetcher, capture=captured), "unchanged")
        with mock.patch("fleetwatch.memory.doc_corpus.to_markdown", return_value="PDF v3"):
            self.assertEqual(sources.follow(w, self.ws, SID, 2000, fetcher=self.fetcher, page=captured[0]),
                             "retargeted")
        self.assertEqual(self.ws["child"]["flag"], "retargeted")
        self.assertIn("now links policy-v3.pdf, was policy-v2.pdf: run fleetwatch watch ack rules to accept the new target",
                      self.ws["child"]["reason"])
        self.assertEqual(policy_dest.read_bytes(), b"%PDF-1.4\nv2\n")

    def test_follow_retargeted_holds_until_ack_and_stores_after(self):
        paths = {k: str(self.root / k) for k in ("sessions", "status", "jobs", "projects")}
        for folder in paths.values():
            Path(folder).mkdir(exist_ok=True)
        child_dest = self.root / "reference" / "handbook.pdf"
        w = dict(self.w, label="handbook", url=self.base + "/handbook",
                 dest=str(self.root / "reference" / "handbook.html"),
                 follow={"link": r"\.pdf$", "dest": str(child_dest)})
        (Path(paths["status"]) / "example-session.json").write_text(json.dumps({
            "session": "Example Session", "sessionId": SID, "updated": "1970-01-01T00:00:00Z", "watches": [w]}))
        self.routes["/handbook"] = (200, b'<main><a href="/a.pdf">Handbook</a></main>')
        self.routes["/a.pdf"] = (200, b"%PDF-1.4\nA\n")
        self.routes["/b.pdf"] = (200, b"%PDF-1.4\nB\n")
        self.routes["/c.pdf"] = (200, b"%PDF-1.4\nC\n")
        fetched = []

        def tracked_fetch(url):
            fetched.append(url)
            return self.fetcher(url)

        def convert(path):
            return Path(path).read_bytes().decode("latin-1")

        with mock.patch("fleetwatch.memory.doc_corpus.to_markdown", side_effect=convert):
            # First-ever resolution stores normally and is not a retarget.
            watches.run(paths, now=100000, out=io.StringIO(), parked_path=str(self.root / "parked.json"),
                        fetcher=tracked_fetch)
            self.assertEqual(child_dest.read_bytes(), b"%PDF-1.4\nA\n")
            child_ws = watches.load_state(SID)["watches"]["source:handbook"]["child"]
            self.assertEqual(child_ws["flag"], "new")
            self.assertEqual(child_ws["target_url"], self.base + "/a.pdf")

            # Target changes from a.pdf to b.pdf: no write, old copy intact, b.pdf not fetched.
            fetched.clear()
            self.routes["/handbook"] = (200, b'<main><a href="/b.pdf">Handbook</a></main>')
            watches.run(paths, now=100000 + 86400, out=io.StringIO(), parked_path=str(self.root / "parked.json"),
                        fetcher=tracked_fetch)
            self.assertNotIn(self.base + "/b.pdf", fetched)
            self.assertEqual(child_dest.read_bytes(), b"%PDF-1.4\nA\n")
            child_ws = watches.load_state(SID)["watches"]["source:handbook"]["child"]
            self.assertEqual(child_ws["flag"], "retargeted")
            report = io.StringIO()
            watches.print_report(SID, report, paths=paths)
            self.assertIn("now links b.pdf, was a.pdf: run fleetwatch watch ack handbook to accept the new target",
                          report.getvalue())

            # A second run without ack still holds b.pdf.
            watches.run(paths, now=100000 + 2 * 86400, out=io.StringIO(), parked_path=str(self.root / "parked.json"),
                        fetcher=tracked_fetch)
            self.assertEqual(child_dest.read_bytes(), b"%PDF-1.4\nA\n")
            self.assertEqual(watches.load_state(SID)["watches"]["source:handbook"]["child"]["flag"], "retargeted")

            # Ack accepts b.pdf; the next run fetches and stores b.pdf even before the next interval.
            self.assertGreaterEqual(watches.ack(SID, "handbook"), 1)
            watches.run(paths, now=100000 + 2 * 86400 + 10, out=io.StringIO(),
                        parked_path=str(self.root / "parked.json"), fetcher=tracked_fetch)
            self.assertEqual(child_dest.read_bytes(), b"%PDF-1.4\nB\n")
            child_ws = watches.load_state(SID)["watches"]["source:handbook"]["child"]
            self.assertEqual(child_ws["flag"], "changed")
            self.assertEqual(child_ws["target_url"], self.base + "/b.pdf")

            # Changing again to c.pdf triggers retargeted with b.pdf as old name; child-label ack also works.
            self.routes["/handbook"] = (200, b'<main><a href="/c.pdf">Handbook</a></main>')
            watches.run(paths, now=100000 + 3 * 86400 + 20, out=io.StringIO(), parked_path=str(self.root / "parked.json"),
                        fetcher=tracked_fetch)
            self.assertEqual(child_dest.read_bytes(), b"%PDF-1.4\nB\n")
            report = io.StringIO()
            watches.print_report(SID, report, paths=paths)
            self.assertIn("now links c.pdf, was b.pdf: run fleetwatch watch ack handbook to accept the new target",
                          report.getvalue())
            self.assertGreaterEqual(watches.ack(SID, "handbook-follow"), 1)
            watches.run(paths, now=100000 + 3 * 86400 + 30, out=io.StringIO(),
                        parked_path=str(self.root / "parked.json"), fetcher=tracked_fetch)
            self.assertEqual(child_dest.read_bytes(), b"%PDF-1.4\nC\n")

    def test_follow_collision_writes_none_and_clears_after_exclude(self):
        paths = {k: str(self.root / k) for k in ("sessions", "status", "jobs", "projects")}
        for folder in paths.values():
            Path(folder).mkdir(exist_ok=True)
        names = ("alpha", "beta", "gamma")
        specs = [
            dict(self.w, label=name, url=self.base + "/" + name,
                 dest=str(self.root / "reference" / (name + ".html")),
                 follow={"link": r"\.pdf$", "dest": str(self.root / "reference" / (name + ".pdf"))})
            for name in names
        ]
        status_file = Path(paths["status"]) / "example-session.json"
        status_file.write_text(json.dumps({
            "session": "Example Session", "sessionId": SID, "updated": "1970-01-01T00:00:00Z", "watches": specs}))
        self.routes["/shared.pdf"] = (200, b"%PDF-1.4\nSHARED\n")
        for name in names:
            self.routes["/" + name] = (
                200, ('<main><a href="/shared.pdf">Banner</a><a href="/%s.pdf">Own</a></main>' % name).encode())
            self.routes["/%s.pdf" % name] = (200, ("%PDF-1.4\n" + name + "\n").encode())
        fetched = []

        def tracked_fetch(url):
            fetched.append(url)
            return self.fetcher(url)

        def convert(path):
            return Path(path).read_bytes().decode("latin-1")

        with mock.patch("fleetwatch.memory.doc_corpus.to_markdown", side_effect=convert):
            watches.run(paths, now=100000, out=io.StringIO(), parked_path=str(self.root / "parked.json"),
                        fetcher=tracked_fetch)
            self.assertNotIn(self.base + "/shared.pdf", fetched)
            state = watches.load_state(SID)["watches"]
            for name in names:
                self.assertFalse((self.root / "reference" / (name + ".pdf")).exists())
                self.assertEqual(state["source:" + name]["child"]["flag"], "collision")
            report = io.StringIO()
            watches.print_report(SID, report, paths=paths)
            expected_msg = ("3 follow targets resolve to %s/shared.pdf: narrow follow.link or add follow.exclude"
                            % self.base)
            self.assertEqual(report.getvalue().count(expected_msg), 3)

            # Ack does not clear collision; only fixing the pattern does.
            self.assertEqual(watches.ack(SID), 3)  # parent "new" events only
            state = watches.load_state(SID)["watches"]
            for name in names:
                self.assertEqual(state["source:" + name]["child"]["flag"], "collision")

            # Adding follow.exclude makes the collided sources due immediately and stores each child's own PDF.
            for spec in specs:
                spec["follow"]["exclude"] = r"shared\.pdf"
            status_file.write_text(json.dumps({
                "session": "Example Session", "sessionId": SID, "updated": "1970-01-01T00:00:00Z", "watches": specs}))
            watches.run(paths, now=100010, out=io.StringIO(), parked_path=str(self.root / "parked.json"),
                        fetcher=tracked_fetch)
            state = watches.load_state(SID)["watches"]
            for name in names:
                self.assertEqual((self.root / "reference" / (name + ".pdf")).read_bytes(),
                                 ("%PDF-1.4\n" + name + "\n").encode())
                self.assertEqual(state["source:" + name]["child"]["flag"], "new")
                self.assertEqual(state["source:" + name]["child"]["target_url"], self.base + "/%s.pdf" % name)

    def test_follow_exclude_skips_matching_links_and_refuses_bad_regex(self):
        page = (b'<main><a href="/banner-guide.pdf">Banner</a>'
                b'<a href="/archive/old.pdf">Old</a>'
                b'<a href="/2026/handbook.pdf">Current</a></main>')
        single = dict(self.w, follow={"link": r"\.pdf$", "exclude": r"banner",
                                      "dest": str(self.root / "reference" / "doc.pdf")})
        watches.validate([single])
        self.assertEqual(sources.follow_candidate(single, page), "http://example.com/archive/old.pdf")
        multi = dict(self.w, follow={"link": r"\.pdf$", "exclude": [r"banner", r"/archive/"],
                                     "dest": str(self.root / "reference" / "doc.pdf")})
        watches.validate([multi])
        self.assertEqual(sources.follow_candidate(multi, page), "http://example.com/2026/handbook.pdf")
        # Exclude does not match host names for plain patterns.
        host_word = dict(self.w, follow={"link": r"\.pdf$", "exclude": r"example",
                                         "dest": str(self.root / "reference" / "doc.pdf")})
        self.assertEqual(sources.follow_candidate(host_word, page), "http://example.com/banner-guide.pdf")
        for bad_exclude in ("", [""], ["ok", ""], "[unclosed", ["ok", "(unclosed"], 42, True, ["ok", 42]):
            bad = dict(self.w, follow={"link": r"\.pdf$", "exclude": bad_exclude,
                                       "dest": str(self.root / "reference" / "doc.pdf")})
            with self.assertRaisesRegex(watches.WatchError, "follow\\.exclude"):
                watches.validate([bad])
        empty_list = dict(self.w, follow={"link": r"\.pdf$", "exclude": [],
                                          "dest": str(self.root / "reference" / "doc.pdf")})
        watches.validate([empty_list])
        self.assertEqual(sources.follow_candidate(empty_list, page), "http://example.com/banner-guide.pdf")
        bad_link = dict(self.w, follow={"link": "[unclosed", "dest": str(self.root / "reference" / "doc.pdf")})
        with self.assertRaisesRegex(watches.WatchError, "follow\\.link"):
            watches.validate([bad_link])

    def test_follow_guards_over_local_http_server(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        pages = {
            "/p1": b'<main><a href="/shared.pdf">Site</a><a href="/doc1.pdf">One</a></main>',
            "/p2": b'<main><a href="/shared.pdf">Site</a><a href="/doc2.pdf">Two</a></main>',
            "/shared.pdf": b"%PDF-1.4\nSHARED\n",
            "/doc1.pdf": b"%PDF-1.4\nDOC1\n",
            "/doc2.pdf": b"%PDF-1.4\nDOC2\n",
            "/doc1-v2.pdf": b"%PDF-1.4\nDOC1V2\n",
        }

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = pages.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % server.server_address[1]
        paths = {k: str(self.root / k) for k in ("sessions", "status", "jobs", "projects")}
        for folder in paths.values():
            Path(folder).mkdir(exist_ok=True)
        specs = [
            dict(self.w, label="p1", url=base + "/p1", dest=str(self.root / "reference" / "p1.html"),
                 follow={"link": r"\.pdf$", "dest": str(self.root / "reference" / "p1.pdf")}),
            dict(self.w, label="p2", url=base + "/p2", dest=str(self.root / "reference" / "p2.html"),
                 follow={"link": r"\.pdf$", "dest": str(self.root / "reference" / "p2.pdf")}),
        ]
        status_file = Path(paths["status"]) / "example-session.json"
        status_file.write_text(json.dumps({
            "session": "Example Session", "sessionId": SID, "updated": "1970-01-01T00:00:00Z", "watches": specs}))

        def convert(path):
            return Path(path).read_bytes().decode("latin-1")

        with mock.patch("fleetwatch.memory.doc_corpus.to_markdown", side_effect=convert):
            watches.run(paths, now=100000, out=io.StringIO(), parked_path=str(self.root / "parked.json"))
            self.assertFalse((self.root / "reference" / "p1.pdf").exists())
            self.assertFalse((self.root / "reference" / "p2.pdf").exists())
            self.assertEqual(watches.load_state(SID)["watches"]["source:p1"]["child"]["flag"], "collision")
            for spec in specs:
                spec["follow"]["exclude"] = r"shared\.pdf"
            status_file.write_text(json.dumps({
                "session": "Example Session", "sessionId": SID, "updated": "1970-01-01T00:00:00Z", "watches": specs}))
            watches.run(paths, now=100010, out=io.StringIO(), parked_path=str(self.root / "parked.json"))
            self.assertEqual((self.root / "reference" / "p1.pdf").read_bytes(), b"%PDF-1.4\nDOC1\n")
            self.assertEqual((self.root / "reference" / "p2.pdf").read_bytes(), b"%PDF-1.4\nDOC2\n")
            pages["/p1"] = b'<main><a href="/shared.pdf">Site</a><a href="/doc1-v2.pdf">One v2</a></main>'
            watches.run(paths, now=100010 + 86400, out=io.StringIO(), parked_path=str(self.root / "parked.json"))
            self.assertEqual((self.root / "reference" / "p1.pdf").read_bytes(), b"%PDF-1.4\nDOC1\n")
            self.assertEqual(watches.load_state(SID)["watches"]["source:p1"]["child"]["flag"], "retargeted")
            watches.ack(SID, "p1")
            watches.run(paths, now=100010 + 86400 + 10, out=io.StringIO(), parked_path=str(self.root / "parked.json"))
            self.assertEqual((self.root / "reference" / "p1.pdf").read_bytes(), b"%PDF-1.4\nDOC1V2\n")

    def _start_http_server(self, handler_fn):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                status, body = handler_fn(self.path)
                self.send_response(status)
                if status == 200:
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if status == 200 and body:
                    self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return "http://127.0.0.1:%d" % server.server_address[1]

    def test_follow_cache_buster_query_is_not_a_new_target(self):
        state = {"ts": 1, "body": b"%PDF-1.4\nV1\n"}

        def serve(path):
            if path == "/guide":
                return 200, ('<main><a href="/guide.pdf?ts=%d&amp;_=%d">Guide</a></main>'
                             % (state["ts"], state["ts"])).encode()
            if path.startswith("/guide.pdf?"):
                return 200, state["body"]
            return 404, b""

        base = self._start_http_server(serve)
        paths = {k: str(self.root / k) for k in ("sessions", "status", "jobs", "projects")}
        for folder in paths.values():
            Path(folder).mkdir(exist_ok=True)
        child_dest = self.root / "reference" / "guide.pdf"
        w = dict(self.w, label="guide", url=base + "/guide", dest=str(self.root / "reference" / "guide.html"),
                 follow={"link": r"guide\.pdf", "dest": str(child_dest)})
        (Path(paths["status"]) / "example-session.json").write_text(json.dumps({
            "session": "Example Session", "sessionId": SID, "updated": "1970-01-01T00:00:00Z", "watches": [w]}))

        def convert(path):
            return Path(path).read_bytes().decode("latin-1")

        with mock.patch("fleetwatch.memory.doc_corpus.to_markdown", side_effect=convert):
            watches.run(paths, now=100000, out=io.StringIO(), parked_path=str(self.root / "parked.json"))
            self.assertEqual(child_dest.read_bytes(), b"%PDF-1.4\nV1\n")
            # A per-render cache-buster on the link is the same document, never a retarget.
            for day in (1, 2, 3):
                state["ts"] = 1 + day
                if day == 3:
                    state["body"] = b"%PDF-1.4\nV2\n"
                watches.run(paths, now=100000 + day * 86400, out=io.StringIO(),
                            parked_path=str(self.root / "parked.json"))
                child_ws = watches.load_state(SID)["watches"]["source:guide"]["child"]
                self.assertNotEqual(child_ws.get("flag"), "retargeted")
            self.assertEqual(child_dest.read_bytes(), b"%PDF-1.4\nV2\n")

    def test_follow_version_query_change_flags_retargeted(self):
        pages = {
            "/rules": (200, b'<main><a href="/rules.pdf?v=1">Rules</a></main>'),
            "/rules.pdf?v=1": (200, b"%PDF-1.4\nV1\n"),
            "/rules.pdf?v=2": (200, b"%PDF-1.4\nV2\n"),
        }
        base = self._start_http_server(lambda path: pages.get(path, (404, b"")))
        paths = {k: str(self.root / k) for k in ("sessions", "status", "jobs", "projects")}
        for folder in paths.values():
            Path(folder).mkdir(exist_ok=True)
        child_dest = self.root / "reference" / "rules.pdf"
        w = dict(self.w, label="rules", url=base + "/rules", dest=str(self.root / "reference" / "rules.html"),
                 follow={"link": r"rules\.pdf", "dest": str(child_dest)})
        (Path(paths["status"]) / "example-session.json").write_text(json.dumps({
            "session": "Example Session", "sessionId": SID, "updated": "1970-01-01T00:00:00Z", "watches": [w]}))

        def convert(path):
            return Path(path).read_bytes().decode("latin-1")

        with mock.patch("fleetwatch.memory.doc_corpus.to_markdown", side_effect=convert):
            watches.run(paths, now=100000, out=io.StringIO(), parked_path=str(self.root / "parked.json"))
            self.assertEqual(child_dest.read_bytes(), b"%PDF-1.4\nV1\n")
            self.assertEqual(watches.load_state(SID)["watches"]["source:rules"]["child"]["target_url"],
                             base + "/rules.pdf?v=1")

            # Fragment-only changes remain the same target.
            pages["/rules"] = (200, b'<main><a href="/rules.pdf?v=1#section-2">Rules</a></main>')
            watches.run(paths, now=100000 + 86400, out=io.StringIO(), parked_path=str(self.root / "parked.json"))
            self.assertEqual(watches.load_state(SID)["watches"]["source:rules"]["child"]["state"], "unchanged")

            # Changing only ?v=1 to ?v=2 flags retargeted and keeps V1 until ack.
            pages["/rules"] = (200, b'<main><a href="/rules.pdf?v=2">Rules</a></main>')
            watches.run(paths, now=100000 + 2 * 86400, out=io.StringIO(), parked_path=str(self.root / "parked.json"))
            self.assertEqual(child_dest.read_bytes(), b"%PDF-1.4\nV1\n")
            child_ws = watches.load_state(SID)["watches"]["source:rules"]["child"]
            self.assertEqual(child_ws["flag"], "retargeted")
            self.assertIn("/rules.pdf?v=2", child_ws["reason"])
            self.assertIn("/rules.pdf?v=1", child_ws["reason"])

            watches.ack(SID, "rules")
            watches.run(paths, now=100000 + 2 * 86400 + 10, out=io.StringIO(),
                        parked_path=str(self.root / "parked.json"))
            self.assertEqual(child_dest.read_bytes(), b"%PDF-1.4\nV2\n")
            self.assertEqual(watches.load_state(SID)["watches"]["source:rules"]["child"]["target_url"],
                             base + "/rules.pdf?v=2")

    def test_follow_upgrade_from_1120_holds_changed_copy_after_404(self):
        import hashlib
        pages = {
            "/rules": (200, b'<main><a href="/b.pdf">Rules</a></main>'),
            "/b.pdf": (200, b"%PDF-1.4\nB\n"),
        }
        base = self._start_http_server(lambda path: pages.get(path, (404, b"")))
        paths = {k: str(self.root / k) for k in ("sessions", "status", "jobs", "projects")}
        for folder in paths.values():
            Path(folder).mkdir(exist_ok=True)
        child_dest = self.root / "reference" / "rules.pdf"
        child_dest.parent.mkdir(parents=True, exist_ok=True)
        child_dest.write_bytes(b"%PDF-1.4\nA\n")
        parent_dest = self.root / "reference" / "rules.html"
        parent_dest.write_bytes(b'<main><a href="/b.pdf">Rules</a></main>')
        w = dict(self.w, label="rules", url=base + "/rules", dest=str(parent_dest),
                 follow={"link": r"\.pdf$", "dest": str(child_dest)})
        (Path(paths["status"]) / "example-session.json").write_text(json.dumps({
            "session": "Example Session", "sessionId": SID, "updated": "1970-01-01T00:00:00Z", "watches": [w]}))
        # Legacy 1.12.0 state after storing A then getting 404 on B: no target_url, hash is A, follow_link_hash is B.
        a_hash = hashlib.sha256(b"%PDF-1.4\nA").hexdigest()
        b_link_hash = hashlib.sha256((base + "/b.pdf").encode()).hexdigest()
        doc = watches.empty_state(SID)
        doc["watches"]["source:rules"] = {
            "kind": "source", "label": "rules", "state": "unchanged",
            "changed_at": watches.iso(100000), "fetched_at": watches.iso(100000 + 86400),
            "due": False, "flag": "changed", "flags": [],
            "hash": hashlib.sha256(b"Rules").hexdigest(), "events": [],
            "follow_link_hash": b_link_hash, "link_changed": True,
            "child": {
                "label": "rules-follow", "state": "gone",
                "changed_at": watches.iso(100000), "fetched_at": watches.iso(100000 + 86400),
                "due": False, "flag": "gone", "hash": a_hash,
                "size": len(b"%PDF-1.4\nA\n"), "events": [],
            },
        }
        watches.save_state(doc)

        def convert(path):
            return Path(path).read_bytes().decode("latin-1")

        with mock.patch("fleetwatch.memory.doc_corpus.to_markdown", side_effect=convert):
            # B recovers with different content: must flag retargeted and hold A until ack.
            watches.run(paths, now=100000 + 2 * 86400, out=io.StringIO(), parked_path=str(self.root / "parked.json"))
            self.assertEqual(child_dest.read_bytes(), b"%PDF-1.4\nA\n")
            child_ws = watches.load_state(SID)["watches"]["source:rules"]["child"]
            self.assertEqual(child_ws["flag"], "retargeted")
            self.assertEqual(child_ws["pending_target_url"], base + "/b.pdf")
            self.assertIsNone(child_ws.get("target_url"))

            # Ack accepts B and the next run replaces A with B.
            watches.ack(SID, "rules")
            watches.run(paths, now=100000 + 2 * 86400 + 10, out=io.StringIO(),
                        parked_path=str(self.root / "parked.json"))
            self.assertEqual(child_dest.read_bytes(), b"%PDF-1.4\nB\n")
            child_ws = watches.load_state(SID)["watches"]["source:rules"]["child"]
            self.assertEqual(child_ws["flag"], "changed")
            self.assertEqual(child_ws["target_url"], base + "/b.pdf")

    def test_follow_upgrade_from_1120_records_target_when_copy_matches(self):
        import hashlib
        pages = {
            "/rules": (200, b'<main><a href="/a.pdf?v=1">Rules</a></main>'),
            "/a.pdf?v=1": (200, b"%PDF-1.4\nA\n"),
        }
        base = self._start_http_server(lambda path: pages.get(path, (404, b"")))
        paths = {k: str(self.root / k) for k in ("sessions", "status", "jobs", "projects")}
        for folder in paths.values():
            Path(folder).mkdir(exist_ok=True)
        child_dest = self.root / "reference" / "rules.pdf"
        child_dest.parent.mkdir(parents=True, exist_ok=True)
        child_dest.write_bytes(b"%PDF-1.4\nA\n")
        parent_dest = self.root / "reference" / "rules.html"
        parent_dest.write_bytes(b'<main><a href="/a.pdf?v=1">Rules</a></main>')
        w = dict(self.w, label="rules", url=base + "/rules", dest=str(parent_dest),
                 follow={"link": r"a\.pdf", "dest": str(child_dest)})
        (Path(paths["status"]) / "example-session.json").write_text(json.dumps({
            "session": "Example Session", "sessionId": SID, "updated": "1970-01-01T00:00:00Z", "watches": [w]}))
        # Legacy 1.12.0 state stripped ?v=1 when computing follow_link_hash and stored no target_url.
        a_hash = hashlib.sha256(b"%PDF-1.4\nA").hexdigest()
        old_stripped_hash = hashlib.sha256((base + "/a.pdf").encode()).hexdigest()
        doc = watches.empty_state(SID)
        doc["watches"]["source:rules"] = {
            "kind": "source", "label": "rules", "state": "unchanged",
            "changed_at": watches.iso(100000), "fetched_at": watches.iso(100000),
            "due": False, "flag": None, "flags": [],
            "hash": hashlib.sha256(b"Rules").hexdigest(), "events": [],
            "follow_link_hash": old_stripped_hash,
            "child": {
                "label": "rules-follow", "state": "unchanged",
                "changed_at": watches.iso(100000), "fetched_at": watches.iso(100000),
                "due": False, "flag": None, "hash": a_hash,
                "size": len(b"%PDF-1.4\nA\n"), "events": [],
            },
        }
        watches.save_state(doc)

        def convert(path):
            return Path(path).read_bytes().decode("latin-1")

        with mock.patch("fleetwatch.memory.doc_corpus.to_markdown", side_effect=convert):
            watches.run(paths, now=100000 + 86400, out=io.StringIO(), parked_path=str(self.root / "parked.json"))
            child_ws = watches.load_state(SID)["watches"]["source:rules"]["child"]
            self.assertEqual(child_ws["state"], "unchanged")
            self.assertIsNone(child_ws["flag"])
            self.assertEqual(child_ws["target_url"], base + "/a.pdf?v=1")

    def test_follow_upgrade_from_1120_404_first_with_no_copy_stores_normally(self):
        import hashlib
        pages = {
            "/rules": (200, b'<main><a href="/b.pdf">Rules</a></main>'),
            "/b.pdf": (200, b"%PDF-1.4\nB\n"),
        }
        base = self._start_http_server(lambda path: pages.get(path, (404, b"")))
        paths = {k: str(self.root / k) for k in ("sessions", "status", "jobs", "projects")}
        for folder in paths.values():
            Path(folder).mkdir(exist_ok=True)
        child_dest = self.root / "reference" / "rules.pdf"
        parent_dest = self.root / "reference" / "rules.html"
        parent_dest.parent.mkdir(parents=True, exist_ok=True)
        parent_dest.write_bytes(b'<main><a href="/a.pdf">Rules</a></main>')
        w = dict(self.w, label="rules", url=base + "/rules", dest=str(parent_dest),
                 follow={"link": r"\.pdf$", "dest": str(child_dest)})
        (Path(paths["status"]) / "example-session.json").write_text(json.dumps({
            "session": "Example Session", "sessionId": SID, "updated": "1970-01-01T00:00:00Z", "watches": [w]}))
        # Legacy 1.12.0 state after a 404 on first fetch: fetched_at and follow_link_hash set, no saved copy.
        a_link_hash = hashlib.sha256((base + "/a.pdf").encode()).hexdigest()
        doc = watches.empty_state(SID)
        doc["watches"]["source:rules"] = {
            "kind": "source", "label": "rules", "state": "new",
            "changed_at": watches.iso(100000), "fetched_at": watches.iso(100000),
            "due": False, "flag": "new", "flags": [],
            "hash": hashlib.sha256(b"Rules").hexdigest(), "events": [],
            "follow_link_hash": a_link_hash,
            "child": {
                "label": "rules-follow", "state": "gone",
                "changed_at": None, "fetched_at": watches.iso(100000),
                "due": False, "flag": "gone", "hash": None,
            },
        }
        watches.save_state(doc)

        def convert(path):
            return Path(path).read_bytes().decode("latin-1")

        with mock.patch("fleetwatch.memory.doc_corpus.to_markdown", side_effect=convert):
            watches.run(paths, now=100000 + 86400, out=io.StringIO(), parked_path=str(self.root / "parked.json"))
            self.assertEqual(child_dest.read_bytes(), b"%PDF-1.4\nB\n")
            child_ws = watches.load_state(SID)["watches"]["source:rules"]["child"]
            self.assertEqual(child_ws["flag"], "new")
            self.assertEqual(child_ws["target_url"], base + "/b.pdf")

    def test_follow_ack_then_404_fetches_once_across_five_ticks(self):
        pages = {
            "/handbook": (200, b'<main><a href="/a.pdf">Handbook</a></main>'),
            "/a.pdf": (200, b"%PDF-1.4\nA\n"),
        }
        hits = []

        def serve(path):
            hits.append(path)
            return pages.get(path, (404, b""))

        base = self._start_http_server(serve)
        paths = {k: str(self.root / k) for k in ("sessions", "status", "jobs", "projects")}
        for folder in paths.values():
            Path(folder).mkdir(exist_ok=True)
        child_dest = self.root / "reference" / "handbook.pdf"
        w = dict(self.w, label="handbook", url=base + "/handbook",
                 dest=str(self.root / "reference" / "handbook.html"),
                 follow={"link": r"\.pdf$", "dest": str(child_dest)})
        (Path(paths["status"]) / "example-session.json").write_text(json.dumps({
            "session": "Example Session", "sessionId": SID, "updated": "1970-01-01T00:00:00Z", "watches": [w]}))

        def convert(path):
            return Path(path).read_bytes().decode("latin-1")

        with mock.patch("fleetwatch.memory.doc_corpus.to_markdown", side_effect=convert):
            watches.run(paths, now=100000, out=io.StringIO(), parked_path=str(self.root / "parked.json"))
            pages["/handbook"] = (200, b'<main><a href="/b.pdf">Handbook</a></main>')
            watches.run(paths, now=100000 + 86400, out=io.StringIO(), parked_path=str(self.root / "parked.json"))
            self.assertEqual(watches.load_state(SID)["watches"]["source:handbook"]["child"]["flag"], "retargeted")

            watches.ack(SID, "handbook")
            hits.clear()
            base_t = 100000 + 86400
            for i in range(1, 6):
                watches.run(paths, now=base_t + i * 900, out=io.StringIO(),
                            parked_path=str(self.root / "parked.json"))
            self.assertEqual(hits.count("/handbook"), 1)
            self.assertEqual(hits.count("/b.pdf"), 1)
            child_ws = watches.load_state(SID)["watches"]["source:handbook"]["child"]
            self.assertEqual(child_ws["flag"], "gone")
            self.assertFalse(child_ws.get("retarget_pending"))
            self.assertIsNotNone(child_ws.get("retry_at"))
            self.assertEqual(child_ws["accepted_target_url"], base + "/b.pdf")
            self.assertEqual(child_dest.read_bytes(), b"%PDF-1.4\nA\n")

            # Once the regular interval elapses and /b.pdf recovers, the accepted target stores without another ack.
            pages["/b.pdf"] = (200, b"%PDF-1.4\nB\n")
            watches.run(paths, now=base_t + 900 + 86400, out=io.StringIO(),
                        parked_path=str(self.root / "parked.json"))
            self.assertEqual(child_dest.read_bytes(), b"%PDF-1.4\nB\n")
            self.assertEqual(watches.load_state(SID)["watches"]["source:handbook"]["child"]["target_url"],
                             base + "/b.pdf")

    def test_follow_ack_clears_retarget_pending_on_blocked_failed_and_no_link(self):
        for case, parent_body, child_resp, expected_flag in (
            ("blocked", b'<main><a href="/b.pdf">H</a></main>', (403, b""), "blocked"),
            ("failed", b'<main><a href="/b.pdf">H</a></main>', (500, b""), "failed"),
            ("no_link", b'<main>No link here</main>', None, None),
            ("parent_404", None, None, "accepted"),
        ):
            with self.subTest(case=case):
                pages = {
                    "/handbook": (200, b'<main><a href="/a.pdf">H</a></main>'),
                    "/a.pdf": (200, b"%PDF-1.4\nA\n"),
                }
                hits = []

                def serve(path, _pages=pages, _hits=hits):
                    _hits.append(path)
                    return _pages.get(path, (404, b""))

                base = self._start_http_server(serve)
                sub = self.root / ("case-" + case)
                paths = {k: str(sub / k) for k in ("sessions", "status", "jobs", "projects")}
                for folder in paths.values():
                    Path(folder).mkdir(parents=True, exist_ok=True)
                child_dest = self.root / "reference" / ("handbook-%s.pdf" % case)
                w = dict(self.w, label="handbook-" + case, url=base + "/handbook",
                         dest=str(self.root / "reference" / ("handbook-%s.html" % case)),
                         follow={"link": r"\.pdf$", "dest": str(child_dest)})
                (Path(paths["status"]) / "example-session.json").write_text(json.dumps({
                    "session": "Example Session", "sessionId": SID, "updated": "1970-01-01T00:00:00Z",
                    "watches": [w]}))
                watches.save_state(watches.empty_state(SID))

                def convert(path):
                    return Path(path).read_bytes().decode("latin-1")

                with mock.patch("fleetwatch.memory.doc_corpus.to_markdown", side_effect=convert):
                    watches.run(paths, now=100000, out=io.StringIO(), parked_path=str(sub / "parked.json"))
                    pages["/handbook"] = (200, b'<main><a href="/b.pdf">H</a></main>')
                    watches.run(paths, now=100000 + 86400, out=io.StringIO(), parked_path=str(sub / "parked.json"))
                    watches.ack(SID, w["label"])

                    if parent_body is None:
                        pages["/handbook"] = (404, b"")
                    else:
                        pages["/handbook"] = (200, parent_body)
                    if child_resp is not None:
                        pages["/b.pdf"] = child_resp
                    hits.clear()
                    base_t = 100000 + 86400
                    for i in range(1, 6):
                        watches.run(paths, now=base_t + i * 900, out=io.StringIO(),
                                    parked_path=str(sub / "parked.json"))
                    self.assertEqual(hits.count("/handbook"), 1)
                    child_ws = watches.load_state(SID)["watches"]["source:" + w["label"]]["child"]
                    self.assertFalse(child_ws.get("retarget_pending"))
                    if expected_flag in ("blocked", "failed"):
                        self.assertEqual(child_ws["flag"], expected_flag)
                        self.assertIsNotNone(child_ws.get("retry_at"))

    def test_follow_collision_edited_to_no_match_fetches_once_across_five_ticks(self):
        pages = {
            "/alpha": (200, b'<main><a href="/shared.pdf">Shared</a></main>'),
            "/beta": (200, b'<main><a href="/shared.pdf">Shared</a></main>'),
            "/shared.pdf": (200, b"%PDF-1.4\nSHARED\n"),
        }
        hits = []

        def serve(path):
            hits.append(path)
            return pages.get(path, (404, b""))

        base = self._start_http_server(serve)
        paths = {k: str(self.root / k) for k in ("sessions", "status", "jobs", "projects")}
        for folder in paths.values():
            Path(folder).mkdir(exist_ok=True)
        specs = [
            dict(self.w, label=name, url=base + "/" + name,
                 dest=str(self.root / "reference" / (name + ".html")),
                 follow={"link": r"\.pdf$", "dest": str(self.root / "reference" / (name + ".pdf"))})
            for name in ("alpha", "beta")
        ]
        status_file = Path(paths["status"]) / "example-session.json"
        status_file.write_text(json.dumps({
            "session": "Example Session", "sessionId": SID, "updated": "1970-01-01T00:00:00Z", "watches": specs}))

        def convert(path):
            return Path(path).read_bytes().decode("latin-1")

        with mock.patch("fleetwatch.memory.doc_corpus.to_markdown", side_effect=convert):
            watches.run(paths, now=100000, out=io.StringIO(), parked_path=str(self.root / "parked.json"))
            state = watches.load_state(SID)["watches"]
            self.assertEqual(state["source:alpha"]["child"]["flag"], "collision")
            self.assertEqual(state["source:beta"]["child"]["flag"], "collision")

            # Exclude the shared PDF so neither page matches any link.
            for spec in specs:
                spec["follow"]["exclude"] = r"shared\.pdf"
            status_file.write_text(json.dumps({
                "session": "Example Session", "sessionId": SID, "updated": "1970-01-01T00:00:00Z", "watches": specs}))

            hits.clear()
            for i in range(1, 6):
                watches.run(paths, now=100000 + i * 900, out=io.StringIO(),
                            parked_path=str(self.root / "parked.json"))
            self.assertEqual(hits.count("/alpha"), 1)
            self.assertEqual(hits.count("/beta"), 1)
            state = watches.load_state(SID)["watches"]
            for spec in specs:
                ws = state["source:" + spec["label"]]
                self.assertEqual(ws["follow_spec_hash"], sources._follow_spec_hash(spec))
                self.assertIsNone(ws["child"]["flag"])

    def test_follow_collision_is_per_session_and_leaves_distinct_children_alone(self):
        paths = {k: str(self.root / k) for k in ("sessions", "status", "jobs", "projects")}
        for folder in paths.values():
            Path(folder).mkdir(exist_ok=True)
        other_sid = "cccc0002-0000-4000-8000-000000000002"
        other_root = self.root / "other-ref"
        reg = {"indexes": {
            "reference": {"group": "general", "owner_session_id": SID,
                          "docs": [{"path": str(self.root / "reference"), "include": ["**/*.md"]}]},
            "other": {"group": "general", "owner_session_id": other_sid,
                      "docs": [{"path": str(other_root), "include": ["**/*.md"]}]},
        }, "groups": {}}
        s1_specs = [
            dict(self.w, label="one", url=self.base + "/one", dest=str(self.root / "reference" / "one.html"),
                 follow={"link": r"\.pdf(?:[#?]|$)", "dest": str(self.root / "reference" / "one.pdf")}),
            dict(self.w, label="two", url=self.base + "/two", dest=str(self.root / "reference" / "two.html"),
                 follow={"link": r"\.pdf(?:[#?]|$)", "dest": str(self.root / "reference" / "two.pdf")}),
            dict(self.w, label="unique", url=self.base + "/unique", dest=str(self.root / "reference" / "unique.html"),
                 follow={"link": r"\.pdf(?:[#?]|$)", "dest": str(self.root / "reference" / "unique.pdf")}),
        ]
        s2_spec = dict(self.w, label="peer", url=self.base + "/peer", dest=str(other_root / "peer.html"),
                       follow={"link": r"\.pdf(?:[#?]|$)", "dest": str(other_root / "peer.pdf")})
        (Path(paths["status"]) / "example-session.json").write_text(json.dumps({
            "session": "Example Session", "sessionId": SID, "updated": "1970-01-01T00:00:00Z", "watches": s1_specs}))
        (Path(paths["status"]) / "peer-session.json").write_text(json.dumps({
            "session": "Peer Session", "sessionId": other_sid, "updated": "1970-01-01T00:00:00Z", "watches": [s2_spec]}))
        self.routes["/one"] = (200, b'<main><a href="/shared.pdf#a">S</a></main>')
        self.routes["/two"] = (200, b'<main><a href="/shared.pdf#b">S</a></main>')
        self.routes["/unique"] = (200, b'<main><a href="/only.pdf">U</a></main>')
        self.routes["/peer"] = (200, b'<main><a href="/only.pdf">P</a></main>')
        self.routes["/shared.pdf"] = (200, b"%PDF-1.4\nSHARED\n")
        self.routes["/only.pdf"] = (200, b"%PDF-1.4\nONLY\n")

        def convert(path):
            return Path(path).read_bytes().decode("latin-1")

        with mock.patch.object(indexes, "load_registry", return_value=reg), \
             mock.patch("fleetwatch.memory.doc_corpus.to_markdown", side_effect=convert):
            watches.run(paths, now=100000, out=io.StringIO(), parked_path=str(self.root / "parked.json"),
                        fetcher=self.fetcher)
        self.assertFalse((self.root / "reference" / "one.pdf").exists())
        self.assertFalse((self.root / "reference" / "two.pdf").exists())
        self.assertEqual((self.root / "reference" / "unique.pdf").read_bytes(), b"%PDF-1.4\nONLY\n")
        self.assertEqual((other_root / "peer.pdf").read_bytes(), b"%PDF-1.4\nONLY\n")
        s1_state = watches.load_state(SID)["watches"]
        self.assertEqual(s1_state["source:one"]["child"]["flag"], "collision")
        self.assertEqual(s1_state["source:two"]["child"]["flag"], "collision")
        self.assertIn("2 follow targets resolve to http://example.com/shared.pdf",
                      s1_state["source:one"]["child"]["reason"])
        self.assertEqual(s1_state["source:unique"]["child"]["flag"], "new")
        self.assertEqual(watches.load_state(other_sid)["watches"]["source:peer"]["child"]["flag"], "new")

    def test_follow_retarget_reverts_cleanly_or_reflags_if_target_shifts_again_after_ack(self):
        paths = {k: str(self.root / k) for k in ("sessions", "status", "jobs", "projects")}
        for folder in paths.values():
            Path(folder).mkdir(exist_ok=True)
        child_dest = self.root / "reference" / "guide.pdf"
        w = dict(self.w, label="guide", url=self.base + "/guide",
                 dest=str(self.root / "reference" / "guide.html"),
                 follow={"link": r"\.pdf$", "dest": str(child_dest)})
        (Path(paths["status"]) / "example-session.json").write_text(json.dumps({
            "session": "Example Session", "sessionId": SID, "updated": "1970-01-01T00:00:00Z", "watches": [w]}))
        self.routes["/guide"] = (200, b'<main><a href="/a.pdf">A</a></main>')
        self.routes["/a.pdf"] = (200, b"%PDF-1.4\nA\n")
        self.routes["/b.pdf"] = (200, b"%PDF-1.4\nB\n")
        self.routes["/c.pdf"] = (200, b"%PDF-1.4\nC\n")

        def convert(path):
            return Path(path).read_bytes().decode("latin-1")

        with mock.patch("fleetwatch.memory.doc_corpus.to_markdown", side_effect=convert):
            watches.run(paths, now=100000, out=io.StringIO(), parked_path=str(self.root / "parked.json"),
                        fetcher=self.fetcher)
            self.routes["/guide"] = (200, b'<main><a href="/b.pdf">B</a></main>')
            watches.run(paths, now=100000 + 86400, out=io.StringIO(), parked_path=str(self.root / "parked.json"),
                        fetcher=self.fetcher)
            self.assertEqual(watches.load_state(SID)["watches"]["source:guide"]["child"]["flag"], "retargeted")
            # Reverting back to a.pdf without ack clears retargeted.
            self.routes["/guide"] = (200, b'<main><a href="/a.pdf">A</a></main>')
            watches.run(paths, now=100000 + 2 * 86400, out=io.StringIO(), parked_path=str(self.root / "parked.json"),
                        fetcher=self.fetcher)
            self.assertIsNone(watches.load_state(SID)["watches"]["source:guide"]["child"]["flag"])
            # Retarget to b.pdf, ack it, then shift to c.pdf before next run: reflags retargeted vs stored a.pdf.
            self.routes["/guide"] = (200, b'<main><a href="/b.pdf">B</a></main>')
            watches.run(paths, now=100000 + 3 * 86400, out=io.StringIO(), parked_path=str(self.root / "parked.json"),
                        fetcher=self.fetcher)
            watches.ack(SID, "guide")
            self.routes["/guide"] = (200, b'<main><a href="/c.pdf">C</a></main>')
            watches.run(paths, now=100000 + 3 * 86400 + 10, out=io.StringIO(),
                        parked_path=str(self.root / "parked.json"), fetcher=self.fetcher)
            child_ws = watches.load_state(SID)["watches"]["source:guide"]["child"]
            self.assertEqual(child_ws["flag"], "retargeted")
            self.assertIn("now links c.pdf, was a.pdf", child_ws["reason"])
            self.assertEqual(child_dest.read_bytes(), b"%PDF-1.4\nA\n")

    def test_follow_unescapes_href_and_blocks_offhost_redirect(self):
        w = dict(self.w, follow={"link": r"current\.pdf", "dest": str(self.root / "reference" / "copy.pdf")})
        page = b'<main><a href="/current.pdf?x=1&amp;v=2">Current</a></main>'
        self.assertEqual(sources.follow_candidate(w, page), "http://example.com/current.pdf?x=1&v=2")
        child = sources.child_watch(w, "http://example.com/current.pdf?x=1&v=2")
        self.assertEqual(child["expect"], "pdf")
        self.assertNotEqual(sources._link_identity("http://example.com/current.pdf?v=2"),
                            sources._link_identity("http://example.com/current.pdf?v=3"))
        self.assertEqual(sources._link_identity("http://example.com/current.pdf?v=2#one"),
                         sources._link_identity("http://example.com/current.pdf?v=2#two"))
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

    def test_manual_child_store_enforces_retarget_hold_and_browser_ack_marks_due(self):
        from fleetwatch import write_status
        child_dest = self.root / "reference" / "current.pdf"
        w = dict(self.w, method="browser", follow={"link": r"current-v\d+\.pdf", "dest": str(child_dest)})
        paths = {k: str(self.root / k) for k in ("sessions", "status", "jobs", "projects")}
        for path in paths.values():
            Path(path).mkdir(exist_ok=True)
        (Path(paths["status"]) / "example-session.json").write_text(json.dumps({
            "session": "Example Session", "sessionId": SID, "updated": "2026-12-01T00:00:00Z", "watches": [w]}))
        config = self.root / "config"
        config.mkdir(exist_ok=True)
        (config / "settings.toml").write_text(
            '[watch.downloads]\n'
            'rules = "http://example.com/rules"\n'
            'rules-follow = "http://example.com/current-v1.pdf"\n'
        )
        page_v1 = self.root / "page-v1.html"
        page_v1.write_bytes(b'<main><a href="/current-v1.pdf">V1</a></main>')
        page_v2 = self.root / "page-v2.html"
        page_v2.write_bytes(b'<main><a href="/current-v2.pdf">V2</a></main>')
        pdf_v1 = self.root / "v1.pdf"
        pdf_v1.write_bytes(b"%PDF-1.4\nV1\n")
        pdf_v2 = self.root / "v2.pdf"
        pdf_v2.write_bytes(b"%PDF-1.4\nV2\n")

        def convert(path):
            return Path(path).read_bytes().decode("latin-1")

        with mock.patch.object(data, "default_paths", return_value=paths), \
             mock.patch.object(write_status, "find_session", return_value=("Example Session", SID)), \
             mock.patch("fleetwatch.memory.doc_corpus.to_markdown", side_effect=convert):
            self.assertEqual(watches.main(["store", "rules", str(page_v1)], out=io.StringIO()), 0)
            self.assertEqual(watches.main(["store", "rules-follow", str(pdf_v1)], out=io.StringIO()), 0)
            self.assertEqual(child_dest.read_bytes(), b"%PDF-1.4\nV1\n")

            # Parent now links v2.pdf; approve the new URL, then try manual store before ack.
            (config / "settings.toml").write_text(
                '[watch.downloads]\n'
                'rules = "http://example.com/rules"\n'
                'rules-follow = "http://example.com/current-v2.pdf"\n'
            )
            self.assertEqual(watches.main(["store", "rules", str(page_v2)], out=io.StringIO()), 0)
            child_ws = watches.load_state(SID)["watches"]["source:rules"]["child"]
            self.assertEqual(child_ws["flag"], "retargeted")
            err = io.StringIO()
            self.assertEqual(watches.main(["store", "rules-follow", str(pdf_v2)], out=io.StringIO(), err=err), 2)
            self.assertIn("now links current-v2.pdf, was current-v1.pdf", err.getvalue())
            self.assertIn("fleetwatch watch ack rules", err.getvalue())
            self.assertEqual(child_dest.read_bytes(), b"%PDF-1.4\nV1\n")

            # Acking the browser follow marks the child due right away (not retarget_pending).
            self.assertEqual(watches.main(["ack", "rules"], out=io.StringIO()), 0)
            child_ws = watches.load_state(SID)["watches"]["source:rules"]["child"]
            self.assertEqual(child_ws["state"], "due")
            self.assertEqual(child_ws["flag"], "due")
            self.assertTrue(child_ws["due"])
            self.assertFalse(child_ws.get("retarget_pending"))
            self.assertEqual(child_ws["accepted_target_url"], "http://example.com/current-v2.pdf")
            report = io.StringIO()
            watches.print_report(SID, report, paths=paths)
            self.assertIn("due to fetch: rules-follow", report.getvalue())

            # After ack, manual store succeeds and updates target_url.
            out = io.StringIO()
            self.assertEqual(watches.main(["store", "rules-follow", str(pdf_v2)], out=out), 0)
            self.assertIn("rules-follow: changed", out.getvalue())
            self.assertEqual(child_dest.read_bytes(), b"%PDF-1.4\nV2\n")
            child_ws = watches.load_state(SID)["watches"]["source:rules"]["child"]
            self.assertEqual(child_ws["target_url"], "http://example.com/current-v2.pdf")
            self.assertFalse(child_ws["due"])

            # Child-only ack (`watch ack rules-follow`) also marks a browser follow due.
            page_v3 = self.root / "page-v3.html"
            page_v3.write_bytes(b'<main><a href="/current-v3.pdf">V3</a></main>')
            self.assertEqual(watches.main(["store", "rules", str(page_v3)], out=io.StringIO()), 0)
            self.assertEqual(watches.main(["ack", "rules-follow"], out=io.StringIO()), 0)
            child_ws = watches.load_state(SID)["watches"]["source:rules"]["child"]
            self.assertEqual(child_ws["flag"], "due")
            self.assertTrue(child_ws["due"])
            self.assertFalse(child_ws.get("retarget_pending"))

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
