"""Journey J14: the example gh persona modules on a flaky network (issue #152, L5-06, L5-07).

A firing right after a laptop wakes: one `gh api` call drops or times out, the next succeeds. The
read must succeed inside the module's budget (below the module's `timeout_s`), while an HTTP 404
fails at once with no retry. Overlapping pages that repeat a run ID must not fail the read.

The modules are copied into the temp HOME, as the examples README tells a user to do, and run
with a stand-in `gh` (tests/fixtures/messy/gh/flaky_gh.py) first on PATH.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import unittest

from tests.fixtures.messy import harness

EXAMPLES = harness.REPO / "examples" / "persona-modules"
FLAKY = harness.MESSY / "gh" / "flaky_gh.py"
REPO = "example-org/widget"
ISSUES = "repos/%s/issues" % REPO
RUNS = "repos/%s/actions/runs" % REPO
ISSUE = {"number": 41, "title": "Widget crashes on start", "author_association": "NONE",
         "comments": 2, "user": {"login": "alex"}}
# The module's own budget must stay under the example config's timeout_s.
TIMEOUT_S = 60


def run(n):
    return {"id": n, "name": "ci", "status": "completed", "conclusion": "success",
            "head_branch": "main", "event": "push", "display_title": "Build %d" % n}


class FlakyGh(unittest.TestCase):
    def setUp(self):
        self.h = harness.Home(self)
        self.modules = self.h.config / "persona-modules"
        self.modules.mkdir()
        shutil.copy(EXAMPLES / "gh_retry.py", self.modules)
        for name in ("gh_prs.py", "gh_closed_prs.py", "gh_ci_runs.py", "gh_outside_issues.py"):
            target = self.modules / name
            shutil.copy(EXAMPLES / name, target)
            target.chmod(0o700)
        self.h.executable("gh", "#!%s\nexec %s %s \"$@\"\n" % ("/bin/sh", sys.executable, FLAKY))
        self.routes = self.h.root / "routes.json"
        self.log = self.h.root / "gh-calls.log"
        self.env = {"FLAKY_GH_ROUTES": str(self.routes), "FLAKY_GH_LOG": str(self.log),
                    "PATH": os.pathsep.join((str(self.h.bin), os.path.dirname(sys.executable),
                                             "/usr/bin", "/bin"))}

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def module(self, name, *args, routes, timeout=TIMEOUT_S + 30):
        self.routes.write_text(json.dumps(routes))
        start = time.monotonic()
        p = subprocess.run([sys.executable, str(self.modules / name), *args], cwd=self.h.root,
                           env=dict(self.h.env, **self.env), capture_output=True, text=True,
                           timeout=timeout, stdin=subprocess.DEVNULL)
        return p, time.monotonic() - start

    def items(self, p):
        self.assertEqual(p.returncode, 0, p.stderr)
        return [json.loads(line) for line in p.stdout.splitlines() if line.strip()]

    def test_a_firing_whose_first_call_times_out_then_succeeds(self):
        """The persona check of a just-woken machine: the read succeeds and lists the issue."""
        folder = self.h.config / "persona"
        folder.mkdir(mode=0o700)
        config = folder / "wake.toml"
        path = json.dumps(self.env["PATH"].split(os.pathsep))
        config.write_text('timeout_s = %d\npath = %s\n\n[[module]]\nid = "outside"\npath = "%s"\n'
                          'args = ["%s"]\nenv_pass = ["FLAKY_GH_ROUTES", "FLAKY_GH_LOG"]\n'
                          % (TIMEOUT_S, path, self.modules / "gh_outside_issues.py", REPO))
        config.chmod(0o600)
        self.routes.write_text(json.dumps({ISSUES: [{"neterr": "io-timeout"}, {"body": [ISSUE]}]}))
        env = {k: v for k, v in self.env.items() if k != "PATH"}
        start = time.monotonic()
        check = self.h.cli("persona", "check", "wake", env=env, timeout=TIMEOUT_S + 30)
        elapsed = time.monotonic() - start
        self.assertNotIn("FAIL", check.stdout, check.stdout + check.stderr)
        self.assertIn("issue-41", check.stdout, check.stdout + check.stderr)
        self.assertEqual(len(self.calls()), 2, self.calls())
        self.assertLess(elapsed, TIMEOUT_S)

    def test_two_dropped_connections_then_success(self):
        for kind in ("reset", "eof"):
            with self.subTest(kind=kind):
                self.log.unlink(missing_ok=True)
                for leftover in self.h.root.glob("gh-calls.log.n.*"):
                    leftover.unlink()
                routes = {ISSUES: [{"neterr": kind}, {"neterr": "tls"}, {"body": [ISSUE]}]}
                p, elapsed = self.module("gh_outside_issues.py", REPO, routes=routes)
                self.assertEqual([i["id"] for i in self.items(p)], ["issue-41"])
                self.assertEqual(len(self.calls()), 3, self.calls())
                self.assertLess(elapsed, TIMEOUT_S)

    def test_http_404_fails_at_once(self):
        p, elapsed = self.module("gh_outside_issues.py", REPO, routes={ISSUES: [{"status": 404}]})
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertEqual(p.stdout, "")
        self.assertEqual(len(self.calls()), 1, self.calls())
        self.assertLess(elapsed, 2, "a 404 must not wait for a retry")

    def test_failure_on_every_try_ends_as_one_line_inside_the_budget(self):
        p, elapsed = self.module("gh_outside_issues.py", REPO, routes={ISSUES: [{"neterr": "502"}]})
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertEqual(len([x for x in p.stderr.splitlines() if x.strip()]), 1, p.stderr)
        self.assertEqual(len(self.calls()), 4, self.calls())
        self.assertLess(elapsed, TIMEOUT_S)

    @unittest.skipUnless(os.environ.get("FLEETWATCH_JOURNEY_SLOW"),
                         "a stalled gh takes most of the module budget; set FLEETWATCH_JOURNEY_SLOW=1")
    def test_a_stalled_gh_ends_inside_the_budget(self):
        p, elapsed = self.module("gh_outside_issues.py", REPO, routes={ISSUES: [{"hang": 600}]},
                                 timeout=TIMEOUT_S * 3)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertEqual(len([x for x in p.stderr.splitlines() if x.strip()]), 1, p.stderr)
        self.assertLess(elapsed, 120, "the module must end on its own before the example's 120 s timeout_s")

    def test_overlapping_pages_list_each_run_once(self):
        """A run created between two page reads pushes the last run of page 1 onto page 2."""
        page1 = [run(n) for n in range(150, 50, -1)]
        page2 = [run(n) for n in range(51, 0, -1)]
        routes = {RUNS: [{"body": {"total_count": 150, "workflow_runs": page1}}],
                  RUNS + " page=2": [{"body": {"total_count": 150, "workflow_runs": page2}}]}
        p, _ = self.module("gh_ci_runs.py", REPO, "--hours", "24", routes=routes)
        ids = [i["id"] for i in self.items(p)]
        self.assertEqual(len(ids), len(set(ids)), "a run is listed twice")
        self.assertEqual(set(ids), {"run-%d" % n for n in range(1, 151)})


if __name__ == "__main__":
    unittest.main()
