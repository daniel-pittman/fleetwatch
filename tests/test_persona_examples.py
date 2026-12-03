"""The example persona modules, run as subprocesses against a fake `gh` that serves canned REST pages."""
import datetime
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXAMPLES = os.path.join(ROOT, "examples", "persona-modules")
FAKE = os.path.join(ROOT, "tests", "fake_gh_rest.py")
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.:_/#@+=-]{0,119}$")
REPO = "example-org/widget"
FMT = "%Y-%m-%dT%H:%M:%SZ"


def have_engine():
    try:
        import importlib
        importlib.import_module("fleetwatch.persona")
        return True
    except ImportError:
        return False


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bin = os.path.join(self.tmp, "bin")
        os.mkdir(self.bin)
        gh = os.path.join(self.bin, "gh")
        with open(gh, "w") as fh:
            fh.write("#!/bin/sh\nexec %s %s \"$@\"\n" % (sys.executable, FAKE))
        os.chmod(gh, 0o755)
        self.log = os.path.join(self.tmp, "calls.log")
        self.fixture = os.path.join(self.tmp, "routes.json")

    def calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as fh:
            return fh.read().splitlines()

    def run_module(self, name, args, routes, since=None):
        with open(self.fixture, "w") as fh:
            json.dump(routes, fh)
        env = {"PATH": self.bin + os.pathsep + os.path.dirname(sys.executable) + os.pathsep + "/usr/bin:/bin",
               "FAKE_GH_FIXTURE": self.fixture, "FAKE_GH_LOG": self.log, "HOME": self.tmp}
        if since is not None:
            env["FLEETWATCH_SINCE"] = since
        p = subprocess.run([sys.executable, os.path.join(EXAMPLES, name)] + args, env=env,
                           capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        return p

    def items(self, p):
        self.assertEqual(p.returncode, 0, p.stderr)
        out = [json.loads(line) for line in p.stdout.splitlines() if line.strip()]
        for it in out:
            self.assertEqual(set(it) - {"id", "key", "summary"}, set(), it)
            self.assertRegex(it["id"], ID_RE)
            self.assertLessEqual(len(it["key"]), 200)
        return {it["id"]: it for it in out}

    def assertFailed(self, p):
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertEqual(p.stdout, "")
        self.assertEqual(len([ln for ln in p.stderr.splitlines() if ln.strip()]), 1, p.stderr)


def pr(n, sha="9f2c1ab4aaaa", user="alex", title="Fix the widget cache"):
    return {"number": n, "title": title, "user": {"login": user}, "head": {"sha": sha}}


def review(user, state):
    return {"user": None if user is None else {"login": user}, "state": state}


class GhPrs(Base):
    def routes(self, reviews=None, comments=3):
        return {
            "repos/%s/pulls" % REPO: [pr(17)],
            "repos/%s/pulls/17" % REPO: dict(pr(17), comments=comments),
            "repos/%s/pulls/17/reviews" % REPO: reviews or [],
        }

    def one(self, reviews=None, comments=3):
        return self.items(self.run_module("gh_prs.py", [REPO], self.routes(reviews, comments)))["pr-17"]

    def test_summary_layout_and_decisions(self):
        it = self.one([review("sam", "APPROVED")])
        self.assertEqual(it["summary"], "PR #17 by alex: head 9f2c1ab4, APPROVED (sam:APPROVED), "
                                        "3 comments: Fix the widget cache")
        self.assertIn("REVIEW_REQUIRED", self.one([review("sam", "COMMENTED")])["summary"])
        mixed = self.one([review("sam", "APPROVED"), review("kim", "CHANGES_REQUESTED")])
        self.assertIn("CHANGES_REQUESTED (kim:CHANGES_REQUESTED, sam:APPROVED)", mixed["summary"])

    def test_latest_review_per_reviewer_decides(self):
        it = self.one([review("kim", "CHANGES_REQUESTED"), review("kim", "APPROVED")])
        self.assertIn("APPROVED (kim:APPROVED)", it["summary"])
        it = self.one([review("kim", "APPROVED"), review("kim", "DISMISSED")])
        self.assertIn("REVIEW_REQUIRED", it["summary"])

    def test_bot_suffix_stripped_and_null_user_is_ghost(self):
        it = self.one([review("ci-helper[bot]", "APPROVED"), review(None, "CHANGES_REQUESTED")])
        self.assertIn("ci-helper:APPROVED", it["summary"])
        self.assertNotIn("[bot]", it["summary"])
        self.assertIn("ghost:CHANGES_REQUESTED", it["summary"])

    def test_comment_only_change_changes_key(self):
        self.assertNotEqual(self.one(comments=3)["key"], self.one(comments=4)["key"])

    def test_two_pages_of_pull_requests(self):
        routes = self.routes()
        routes["repos/%s/pulls" % REPO] = [pr(n) for n in range(1, 101)]
        routes["repos/%s/pulls page=2" % REPO] = [pr(n) for n in range(101, 106)]
        for n in range(1, 106):
            routes["repos/%s/pulls/%d" % (REPO, n)] = dict(pr(n), comments=0)
            routes["repos/%s/pulls/%d/reviews" % (REPO, n)] = []
        got = self.items(self.run_module("gh_prs.py", [REPO], routes))
        self.assertEqual(len(got), 105)

    def test_failed_reviews_call_is_a_failed_read(self):
        routes = self.routes()
        routes["repos/%s/pulls/17/reviews" % REPO] = {"__fail__": 1}
        self.assertFailed(self.run_module("gh_prs.py", [REPO], routes))

    def test_comment_count_comes_from_the_pull_request_not_the_issue_listing(self):
        routes = self.routes(comments=7)
        routes["repos/%s/issues" % REPO] = [{"number": i, "comments": 1} for i in range(1, 101)]
        for page in range(2, 12):
            routes["repos/%s/issues page=%d" % (REPO, page)] = [
                {"number": i, "comments": 1} for i in range((page - 1) * 100 + 1, page * 100 + 1)]
        it = self.items(self.run_module("gh_prs.py", [REPO], routes))["pr-17"]
        self.assertIn(", 7 comments: ", it["summary"])
        self.assertFalse([c for c in self.calls() if "/issues" in c], self.calls())

    def test_missing_or_non_integer_comment_count_is_a_failed_read(self):
        for bad in (None, "3", 2.5, True, [3]):
            routes = self.routes()
            body = dict(pr(17))
            if bad is not None:
                body["comments"] = bad
            routes["repos/%s/pulls/17" % REPO] = body
            self.assertFailed(self.run_module("gh_prs.py", [REPO], routes))

    def test_failed_pull_request_call_is_a_failed_read(self):
        routes = self.routes()
        routes["repos/%s/pulls/17" % REPO] = {"__fail__": 1}
        self.assertFailed(self.run_module("gh_prs.py", [REPO], routes))

    def test_unknown_review_state_is_no_decision(self):
        it = self.one([review("sam", "APPROVED"), review("sam", "SOMETHING_NEW"), review("kim", "PENDING")])
        self.assertIn("APPROVED (sam:APPROVED), ", it["summary"])
        self.assertIn("REVIEW_REQUIRED, ", self.one([review("kim", "SOMETHING_NEW")])["summary"])

    def test_301_pull_requests_is_a_failed_read(self):
        routes = self.routes()
        for page in range(1, 5):
            routes["repos/%s/pulls" % REPO + ("" if page == 1 else " page=%d" % page)] = \
                [pr(n) for n in range((page - 1) * 100 + 1, min(page * 100, 301) + 1)]
        self.assertFailed(self.run_module("gh_prs.py", [REPO], routes))


def run_entry(i, status="completed", conclusion="success", created=None):
    entry = {"id": i, "name": "CI", "head_branch": "main", "event": "push", "status": status,
             "conclusion": conclusion, "display_title": "Update docs"}
    if created is not None:
        entry["created_at"] = created
    return entry


class GhCiRuns(Base):
    path = "repos/%s/actions/runs" % REPO

    def read(self, routes, args=(), since=None):
        return self.run_module("gh_ci_runs.py", [REPO] + list(args), routes, since)

    def queried_start(self):
        endpoint = self.calls()[-1].split()[-1]
        created = urllib.parse.parse_qs(urllib.parse.urlsplit(endpoint).query)["created"][0]
        self.assertTrue(created.endswith("..*"), created)
        return datetime.datetime.strptime(created.removesuffix("..*"), FMT).replace(tzinfo=datetime.timezone.utc)

    def test_fake_rejects_unsupported_created_queries(self):
        with open(self.fixture, "w") as fh:
            json.dump({self.path: {"total_count": 0, "workflow_runs": []}}, fh)
        env = {"FAKE_GH_FIXTURE": self.fixture, "FAKE_GH_LOG": self.log}
        for created in ("", ">=2026-12-01T00:00:00Z", "2026-12-01..*", "2026-12-01T00:00:00Z.."):
            with self.subTest(created=created):
                query = urllib.parse.urlencode({"created": created})
                p = subprocess.run([sys.executable, FAKE, "api", "--method", "GET", self.path + "?" + query],
                                   env=env, capture_output=True, text=True, timeout=5)
                self.assertEqual(p.returncode, 64, p.stdout + p.stderr)
                self.assertIn("expected created", p.stderr)

    def test_since_three_days_ago_includes_failed_run_created_two_and_a_half_days_ago(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        since = (now - datetime.timedelta(days=3)).strftime(FMT)
        created = (now - datetime.timedelta(days=2, hours=12)).strftime(FMT)
        routes = {self.path: {"total_count": 1, "workflow_runs": [run_entry(7, conclusion="failure", created=created)]}}
        items = self.items(self.read(routes, since=since))
        self.assertEqual(items["run-7"]["key"], "completed:failure")
        self.assertNotIn("window", items)
        self.assertLessEqual(self.queried_start(), now - datetime.timedelta(days=3, hours=3))

    def test_recent_since_keeps_full_hours_window(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        since = (now - datetime.timedelta(hours=1)).strftime(FMT)
        routes = {self.path: {"total_count": 0, "workflow_runs": []}}
        self.items(self.read(routes, ["--hours", "48"], since=since))
        self.assertAlmostEqual((now - self.queried_start()).total_seconds(), 48 * 3600, delta=3)

    def test_empty_since_uses_hours_window(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        routes = {self.path: {"total_count": 0, "workflow_runs": []}}
        self.items(self.read(routes, ["--hours", "12"], since=""))
        self.assertAlmostEqual((now - self.queried_start()).total_seconds(), 12 * 3600, delta=3)

    def test_since_that_underflows_uses_hours_window(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        routes = {self.path: {"total_count": 0, "workflow_runs": []}}
        self.assertEqual(self.items(self.read(routes, ["--hours", "12"], since="0001-01-01T02:59:59Z")), {})
        self.assertAlmostEqual((now - self.queried_start()).total_seconds(), 12 * 3600, delta=3)

    def test_sixty_day_gap_reports_unread_window(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        since = (now - datetime.timedelta(days=60)).strftime(FMT)
        routes = {self.path: {"total_count": 0, "workflow_runs": []}}
        items = self.items(self.read(routes, since=since))
        self.assertIn("window", items)
        self.assertIn((now - datetime.timedelta(days=60, hours=3)).strftime(FMT), items["window"]["summary"])
        self.assertAlmostEqual((now - self.queried_start()).total_seconds(), 30 * 86400, delta=3)

    def test_paging_reads_every_page(self):
        routes = {self.path: {"total_count": 103, "workflow_runs": [run_entry(i) for i in range(100)]},
                  self.path + " page=2": {"total_count": 103, "workflow_runs": [run_entry(i) for i in range(100, 103)]}}
        self.assertEqual(len(self.items(self.read(routes))), 103)

    def test_total_count_larger_than_read_is_a_failed_read(self):
        routes = {self.path: {"total_count": 150, "workflow_runs": [run_entry(i) for i in range(100)]},
                  self.path + " page=2": {"total_count": 150, "workflow_runs": []}}
        self.assertFailed(self.read(routes))

    def test_over_500_is_a_failed_read(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        created = (now - datetime.timedelta(hours=12)).strftime(FMT)
        routes = {self.path: {"total_count": 501, "workflow_runs": [run_entry(i, created=created) for i in range(501)]}}
        p = self.read(routes, since=(now - datetime.timedelta(days=10)).strftime(FMT))
        self.assertFailed(p)
        self.assertIn("more than 500 runs", p.stderr)

    def test_capped_window_reserves_item_for_unread_span(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        routes = {
            self.path + ("" if page == 1 else " page=%d" % page): {
                "total_count": 500, "workflow_runs": [run_entry(i) for i in range((page - 1) * 100, page * 100)]
            } for page in range(1, 6)
        }
        p = self.read(routes, since=(now - datetime.timedelta(days=60)).strftime(FMT))
        items = self.items(p)
        self.assertIn("window", items)
        self.assertEqual(len(p.stdout.splitlines()), 500)

    def test_malformed_entry_is_a_failed_read(self):
        self.assertFailed(self.read({self.path: {"total_count": 1, "workflow_runs": [{"id": "x"}]}}))

    def test_status_change_changes_key(self):
        a = self.items(self.read({self.path: {"total_count": 1, "workflow_runs": [
            run_entry(7, "in_progress", None)]}}))["run-7"]
        b = self.items(self.read({self.path: {"total_count": 1, "workflow_runs": [run_entry(7)]}}))["run-7"]
        self.assertEqual((a["key"], b["key"]), ("in_progress:", "completed:success"))

    def test_skip_skipped(self):
        routes = {self.path: {"total_count": 2, "workflow_runs": [run_entry(1), run_entry(2, conclusion="skipped")]}}
        self.assertEqual(set(self.items(self.read(routes))), {"run-1", "run-2"})
        self.assertEqual(set(self.items(self.read(routes, ["--skip-skipped"]))), {"run-1"})

    def test_window_item_for_capped_since_even_without_runs(self):
        routes = {self.path: {"total_count": 0, "workflow_runs": []}}
        now = datetime.datetime.now(datetime.timezone.utc)
        old = (now - datetime.timedelta(days=60)).strftime(FMT)
        recent = (now - datetime.timedelta(hours=2)).strftime(FMT)
        self.assertEqual(set(self.items(self.read(routes, since=old))), {"window"})
        self.assertEqual(self.items(self.read(routes, since=recent)), {})
        self.assertEqual(self.items(self.read(routes, since="")), {})
        self.assertEqual(set(self.items(self.read(routes, ["--hours", "200"], since=old))), {"window"})

    def test_failed_call_is_a_failed_read(self):
        self.assertFailed(self.read({self.path: {"__fail__": 1}}))


def issue(n, assoc, comments=0, user="pat", **extra):
    d = {"number": n, "title": "Widget breaks", "user": {"login": user}, "author_association": assoc,
         "comments": comments}
    d.update(extra)
    return d


class GhOutsideIssues(Base):
    path = "repos/%s/issues" % REPO

    def test_filters_by_author_association_and_skips_pull_requests(self):
        routes = {self.path: [issue(1, "OWNER"), issue(2, "MEMBER"), issue(3, "COLLABORATOR"),
                              issue(4, "NONE", 2), issue(5, "CONTRIBUTOR"),
                              issue(6, "NONE", pull_request={})]}
        got = self.items(self.run_module("gh_outside_issues.py", [REPO], routes))
        self.assertEqual(set(got), {"issue-4", "issue-5"})
        self.assertEqual(got["issue-4"]["key"], "2")
        self.assertEqual(got["issue-4"]["summary"], "issue #4 by pat (none): 2 comments: Widget breaks")

    def test_failing_call_exits_nonzero(self):
        self.assertFailed(self.run_module("gh_outside_issues.py", [REPO], {self.path: {"__fail__": 1}}))

    def test_over_500_entries_is_a_failed_read(self):
        routes = {self.path: [issue(i, "NONE") for i in range(1, 101)]}
        for page in range(2, 7):
            routes["%s page=%d" % (self.path, page)] = [issue(i, "NONE") for i in range((page - 1) * 100 + 1, page * 100 + 1)]
        self.assertFailed(self.run_module("gh_outside_issues.py", [REPO], routes))


class BadRepoRefused(Base):
    def test_refused_before_any_gh_call(self):
        for name in ("gh_prs.py", "gh_ci_runs.py", "gh_outside_issues.py"):
            for bad in ("../../etc/passwd", "--hostname=evil", "a b/c", "owner/repo/extra", "owner/..", "owner",
                        "owner/repo?x=1"):
                p = self.run_module(name, [bad], {})
                self.assertEqual(p.returncode, 2, (name, bad, p.stderr))
                self.assertEqual(p.stdout, "")
        self.assertEqual(self.calls(), [])


class ModeAndSize(unittest.TestCase):
    def test_modules_are_executable_stdlib_and_short(self):
        for name in ("gh_prs.py", "gh_ci_runs.py", "gh_outside_issues.py"):
            path = os.path.join(EXAMPLES, name)
            self.assertTrue(os.stat(path).st_mode & stat.S_IXUSR, name)
            with open(path) as fh:
                lines = fh.read().splitlines()
            self.assertEqual(lines[0], "#!/usr/bin/env python3")
            self.assertLessEqual(len(lines), 120, name)


class ReadmeSetup(unittest.TestCase):
    """The README's setup steps must leave a config the engine accepts and state what the checks cannot see."""

    def setUp(self):
        with open(os.path.join(EXAMPLES, "README.md"), encoding="utf-8") as fh:
            self.text = fh.read()

    def test_setup_block_locks_down_the_config_folder_and_toml(self):
        block = "\n".join(ln for ln in self.text.splitlines() if ln.startswith("    "))
        self.assertRegex(block, r"chmod 700 [^\n]*~/\.config/fleetwatch(\s|$)")
        self.assertRegex(block, r"chmod 600 [^\n]*persona/NAME\.toml")

    def test_states_what_the_trust_checks_refuse_and_cannot_detect(self):
        flat = " ".join(self.text.split())
        self.assertNotIn("refuse a module that sits in a repository", flat)
        self.assertIn("cannot tell whether a file is inside a repository", flat)
        self.assertIn("outside every repository and worktree", flat)
        for refused in ("symbolic link", "group or world writable", "owner"):
            self.assertIn(refused, flat)
        self.assertIn("`~/`", flat)
        self.assertNotIn("with no `~`", flat)


@unittest.skipUnless(have_engine(), "needs fleetwatch.persona")
class EngineWithExample(Base):
    def test_check_commit_quiet_check(self):
        self.check_commit_quiet_check()

    def test_check_commit_quiet_check_under_umask_0002(self):
        self.addCleanup(os.umask, os.umask(0o002))
        self.check_commit_quiet_check()

    def check_commit_quiet_check(self):
        fw = self.configure_engine("gh_outside_issues.py", "issues",
                                   {"repos/%s/issues" % REPO: [issue(4, "NONE", 2)]})
        first = fw("check", "demo")
        self.assertEqual(first.returncode, 10, first.stdout + first.stderr)
        self.assertIn("NEW issues issue-4 ", first.stdout)
        self.assertEqual(fw("commit", "demo").returncode, 0)
        quiet = fw("check", "demo")
        self.assertEqual(quiet.returncode, 0, quiet.stdout + quiet.stderr)
        self.assertTrue(quiet.stdout.startswith("QUIET demo"), quiet.stdout)

    def test_busy_ci_repo_recovers_after_long_gap(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        since = now - datetime.timedelta(days=10)
        runs = [run_entry(day * 60 + n, created=(now - datetime.timedelta(days=day, hours=12)).strftime(FMT))
                for day in range(10) for n in range(60)]
        fw = self.configure_engine("gh_ci_runs.py", "ci", {
            GhCiRuns.path: {"total_count": len(runs), "workflow_runs": runs}
        }, report_gone=False)
        folder = os.path.join(self.tmp, "state", "fleetwatch", "persona", "demo")
        os.makedirs(folder, mode=0o700)
        with open(os.path.join(folder, "ci.baseline.json"), "w") as fh:
            json.dump({"v": 1, "checked_at": since.strftime(FMT), "items": {}}, fh)

        first = fw("check", "demo")
        self.assertEqual(first.returncode, 10, first.stdout + first.stderr)
        lines = first.stdout.splitlines()
        self.assertEqual({line.split()[2] for line in lines}, {f"run-{n}" for n in range(60)} | {"window"})
        window = next(line for line in lines if line.startswith("NEW ci window "))
        skipped_start = (since - datetime.timedelta(hours=3)).strftime(FMT)
        skipped_end = window.split()[8]
        self.assertIn(f"between {skipped_start} and {skipped_end} were not read", window)
        end = datetime.datetime.strptime(skipped_end, FMT).replace(tzinfo=datetime.timezone.utc)
        self.assertAlmostEqual((now - end).total_seconds(), 86400, delta=5)
        self.assertEqual(fw("commit", "demo").returncode, 0)
        quiet = fw("check", "demo")
        self.assertEqual(quiet.returncode, 0, quiet.stdout + quiet.stderr)
        self.assertTrue(quiet.stdout.startswith("QUIET demo"), quiet.stdout)
        shown = fw("show", "demo")
        self.assertEqual(shown.returncode, 0, shown.stdout + shown.stderr)
        self.assertIn("trust ok", shown.stdout)

    def configure_engine(self, name, ident, routes, report_gone=True):
        # The engine refuses group- or world-writable configs, modules and folders, so every mode is set
        # explicitly rather than left to the umask.
        mods = os.path.join(self.tmp, "modules")
        cfg = os.path.join(self.tmp, "config")
        for folder in (mods, cfg, os.path.join(cfg, "persona")):
            os.mkdir(folder)
            os.chmod(folder, 0o700)
        module = os.path.join(mods, name)
        shutil.copy(os.path.join(EXAMPLES, name), module)
        os.chmod(module, 0o700)
        toml = os.path.join(cfg, "persona", "demo.toml")
        with open(os.open(toml, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as fh:
            os.fchmod(fh.fileno(), 0o600)
            fh.write('path = ["%s", "%s", "/usr/bin", "/bin"]\n[[module]]\nid = "%s"\n'
                     'path = "%s"\nargs = ["%s"]\nreport_gone = %s\nenv_pass = ["FAKE_GH_FIXTURE", "FAKE_GH_LOG"]\n' % (
                         self.bin, os.path.dirname(sys.executable), ident, module, REPO, str(report_gone).lower()))
        with open(self.fixture, "w") as fh:
            json.dump(routes, fh)
        env = {"PATH": "/usr/bin:/bin", "HOME": self.tmp, "PYTHONPATH": ROOT, "FLEETWATCH_NO_MIGRATE": "1",
               "FLEETWATCH_CONFIG_DIR": cfg, "XDG_STATE_HOME": os.path.join(self.tmp, "state"),
               "XDG_DATA_HOME": os.path.join(self.tmp, "data"), "FAKE_GH_FIXTURE": self.fixture,
               "FAKE_GH_LOG": self.log}

        def fw(*args):
            return subprocess.run([sys.executable, "-P", "-m", "fleetwatch", "persona"] + list(args), env=env,
                                  capture_output=True, text=True, timeout=60)

        return fw


if __name__ == "__main__":
    unittest.main()
