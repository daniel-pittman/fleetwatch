"""Source watches use an in-process HTTP server and never launch a downloaded program."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from fleetwatch import sources, watches, data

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

    def fetcher(self, url):
        return self.routes.get(url[len(self.base):], (404, b""))

    def test_declaration_and_script_settings(self):
        self.assertEqual(watches.validate([self.w]), [self.w])
        with self.assertRaisesRegex(watches.WatchError, "twice"):
            watches.validate([self.w, self.w])
        bad = dict(self.w, method="script:other")
        with self.assertRaisesRegex(watches.WatchError, "settings.toml"):
            watches.validate([bad])
        folder = self.root / "config"
        folder.mkdir()
        (folder / "settings.toml").write_text('[watch.fetchers]\nother = "/opt/example/fetch"\n')
        watches.validate([bad])
        from fleetwatch import dependencies
        self.assertIn("/opt/example/fetch", {tool.name for tool in dependencies.inventory()})
        with self.assertRaisesRegex(watches.WatchError, "absolute"):
            watches.validate([dict(self.w, dest="relative.html")])
        with self.assertRaisesRegex(watches.WatchError, "never-index"):
            watches.validate([dict(self.w, dest=str(self.root / "roster" / "page.html"), index=True)])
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
            self.assertEqual(sources.fetch(self.w), (404, b"missing"))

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
        self.assertEqual(len(listed), 2)
        out = io.StringIO()
        sources.history(SID, "rules", diff=listed, out=out)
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
        self.assertEqual(sources.extract(page, self.w), "Rule Second")
        self.assertEqual(sources.extract(page, dict(self.w, extract="#content")), "Rule Second")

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
        self.assertEqual(self.ws["last_key"], "1")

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
        self.assertIn("export needs the owner's approval (downloads_approved): rules-follow", report.getvalue())
        saved = self.root / "saved.pdf"
        saved.write_bytes(document_fixture("pdf"))
        with mock.patch.object(data, "default_paths", return_value=paths), \
             mock.patch.object(write_status, "find_session", return_value=("Example Session", SID)), \
             mock.patch("fleetwatch.memory.doc_corpus.to_markdown", return_value="PDF text"):
            out = io.StringIO()
            self.assertEqual(watches.main(["store", "rules-follow", str(saved)], out=out), 0)
            self.assertIn("rules-follow: new", out.getvalue())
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
        reg = {"indexes": {"private": {"group": "ferpa", "docs": [{"path": str(docs)}]}},
               "groups": {"ferpa": {"readers": []}}}
        refresh = mock.Mock()
        refresh.SETTINGS.protected_groups = ("ferpa",)
        with mock.patch.object(indexes, "load_registry", return_value=reg), mock.patch.object(indexes, "refresh", return_value=refresh):
            with self.assertRaisesRegex(watches.WatchError, "protected"):
                watches.validate([self.w])
        reg["indexes"]["private"]["group"] = "general"
        with mock.patch.object(indexes, "load_registry", return_value=reg), mock.patch.object(indexes, "refresh", return_value=refresh):
            with self.assertRaisesRegex(watches.WatchError, "sensitive"):
                watches.validate([dict(self.w, sensitive=True)])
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
        Path(paths["status"]).mkdir()
        (Path(paths["status"]) / "example-session.json").write_text(json.dumps({
            "session": "Example Session", "sessionId": SID, "updated": "2026-12-01T00:00:00Z", "watches": [w]}))
        out = io.StringIO()
        watches.print_report(SID, out, paths=paths)
        self.assertIn("export needs the owner's approval (downloads_approved)", out.getvalue())

    def test_run_now_browser_report_and_store(self):
        from fleetwatch import write_status
        paths = {k: str(self.root / k) for k in ("sessions", "status", "jobs", "projects")}
        for path in paths.values():
            Path(path).mkdir()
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
