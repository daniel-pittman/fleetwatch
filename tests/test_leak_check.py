"""The repository is public: no tracked file may carry personal or secret material.

Set FLEETWATCH_LEAK_TERMS to a text file of private terms (one per line) to add
your own names and paths to the check without the list entering the repository.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import leak_check  # noqa: E402


def _in_git_checkout():
    if not shutil.which("git"):
        return False
    probe = subprocess.run(["git", "-C", ROOT, "rev-parse", "--is-inside-work-tree"], capture_output=True)
    return probe.returncode == 0


# Coupling the coupling rules find in the tree whose fixes belong to other changes. Each entry
# is (path, excerpt); the tree test tolerates these and nothing else. Keep it empty: an entry
# hides that coupling in that file from every later change too.
PENDING_COUPLING = set()


class TreeIsClean(unittest.TestCase):
    @unittest.skipUnless(_in_git_checkout(), "needs a git checkout")
    def test_tracked_files_hold_no_personal_or_secret_material(self):
        found = leak_check.scan_tree(ROOT, leak_check.load_terms(repo=leak_check.origin_repo(ROOT)))
        lines = ["%s:%s %s" % (path, n, cat + (" (%s)" % e if cat == "coupling" else ""))
                 for path, hits in sorted(found.items()) for cat, n, e in hits
                 if not (cat == "coupling" and (path, e) in PENDING_COUPLING)]
        self.assertEqual(lines, [], "leak check hits:\n" + "\n".join(lines))

    @unittest.skipUnless(_in_git_checkout(), "needs a git checkout")
    def test_the_coupling_rules_find_only_the_pending_entries(self):
        found = leak_check.scan_tree(ROOT)
        coupling = {(path, e) for path, hits in found.items() for cat, _, e in hits if cat == "coupling"}
        self.assertLessEqual(coupling, PENDING_COUPLING)


class TermListDocumentation(unittest.TestCase):
    def test_both_guides_cover_all_term_list_formats(self):
        with open(os.path.join(ROOT, "CONTRIBUTING.md"), encoding="utf-8") as fh:
            contributing = fh.read()
        for title, guide in (("script docstring", leak_check.__doc__), ("CONTRIBUTING.md", contributing)):
            for rule in ("substring", "word:", "allow ", "FLEETWATCH_LEAK_EXTRA_TERMS"):
                with self.subTest(guide=title, rule=rule):
                    self.assertTrue(rule in guide, f"Missing term-list rule {rule!r}")


class NothingTolerated(unittest.TestCase):
    def test_a_methodology_path_planted_in_a_source_file_is_reported(self):
        planted = "~/" + ".claude/" + "methodology"
        for path in ("fleetwatch/bulletin.py", "README.md"):
            with self.subTest(path=path):
                hits = leak_check.scan_text("see %s/notes.md\n" % planted, path=path)
                self.assertIn(("coupling", 1, planted), hits)
                kept = [h for h in hits if not (h[0] == "coupling" and (path, h[2]) in PENDING_COUPLING)]
                self.assertEqual(kept, hits)


class DetectorCatchesEachCategory(unittest.TestCase):
    """The samples are assembled from parts so this file does not trip its own check."""

    def setUp(self):
        # A developer's own term lists never load here, so no assertion can print a real term.
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for variable in (leak_check.ENV_TERMS, leak_check.ENV_EXTRA_TERMS):
            os.environ.pop(variable, None)

    def cats(self, text, terms=()):
        return {c for c, _, _ in leak_check.scan_text(text, terms)}

    def test_home_paths(self):
        self.assertIn("home path", self.cats("/" + "Users/" + "realperson/notes"))
        self.assertIn("home path", self.cats("cd /" + "home/" + "realperson"))
        self.assertEqual(self.cats("/" + "Users/" + "alex/project and /" + "home/" + "user/x"), set())

    def test_project_slug_form_of_a_home_path(self):
        self.assertIn("home path", self.cats("projects/-" + "Users-" + "realperson-git-repo"))
        self.assertIn("home path", self.cats("-" + "home-" + "realperson-src"))
        self.assertEqual(self.cats("-" + "Users-" + "alex-git and -" + "home-" + "user-x and re-Users-x"), set())

    def test_email_addresses(self):
        self.assertIn("email", self.cats("write to " + "pat" + "@" + "university.edu"))
        self.assertEqual(self.cats("pat" + "@" + "example.com, noreply" + "@" + "anthropic.com"), set())
        self.assertEqual(self.cats("react" + "@" + "18.3.1"), set())
        # a company domain is not safe as a whole, only its noreply address
        self.assertIn("email", self.cats("pat" + "@" + "anthropic.com"))

    def test_cloud_drive_fragments(self):
        self.assertIn("cloud drive path", self.cats("~/Library/" + "Cloud" + "Storage/x"))
        self.assertIn("cloud drive path", self.cats("Google " + "Drive/notes"))

    def test_secret_shapes(self):
        self.assertIn("private key block", self.cats("-----BEGIN " + "RSA PRIVATE KEY-----"))
        self.assertIn("GitHub token", self.cats("ghp" + "_" + "a" * 36))
        self.assertIn("AWS access key id", self.cats("AKIA" + "A" * 16))
        self.assertIn("Slack token", self.cats("xox" + "b-" + "1234567890-abcdef"))

    def test_private_terms_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "terms.txt")
            with open(path, "w") as fh:
                fh.write("# comment\nSecretName\n\n")
            terms = leak_check.load_terms(path)
        self.assertEqual(terms, ["secretname"])
        self.assertIn("private term", self.cats("the secretNAME was here", terms))
        self.assertEqual(self.cats("nothing to see", terms), set())

    def test_a_private_claude_folder_is_coupling(self):
        # Fictional folder names; each is a way the code names a path under the home .claude folder.
        for text in ("~/" + ".claude/notebook/x.md", "$HOME/" + ".claude/notebook", "${HOME}/" + ".claude/notebook",
                     'os.path.join("~", ' + '".claude", "notebook", "x.md")',
                     'Path.home() / ' + '".claude" / "notebook"',
                     'os.path.join(HOME, ' + '".claude/notebook")',
                     "/" + "Users/" + "alex/" + ".claude/notebook"):
            with self.subTest(text=text):
                self.assertEqual(self.cats(text), {"coupling"})

    def test_claude_codes_own_folders_and_project_folders_are_not_coupling(self):
        for text in ("~/" + ".claude/projects/x", "~/" + ".claude/settings.json", "~/" + ".claude/CLAUDE.md",
                     'Path.home() / ' + '".claude" / "plugins" / "cache"',
                     'os.path.join(HOME, ' + '".claude/sessions")', "~/" + ".claude/history.jsonl",
                     "/repo/.claude/worktrees/lane", '(".git", ".claude/sub")', "deep/.claude/hooks/run.sh",
                     "~/" + ".claude/"):
            with self.subTest(text=text):
                self.assertEqual(self.cats(text), set())

    def test_allowlist_is_scoped_to_path_and_excerpt(self):
        self.assertTrue(leak_check.allowed("fleetwatch/resume.py", "cloud drive path", "One" + "Drive"))
        self.assertFalse(leak_check.allowed("fleetwatch/app.py", "cloud drive path", "One" + "Drive"))
        self.assertFalse(leak_check.allowed("fleetwatch/memory/privacy_scan.py", "email", "other" + "@" + "x.org"))



@unittest.skipUnless(shutil.which("git"), "needs git")
class CouplingInSourceFiles(unittest.TestCase):
    """Rule a and rule b, on a temp copy of real source files with one planted line each."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.repo = t.name
        os.makedirs(os.path.join(self.repo, "fleetwatch"))
        os.makedirs(os.path.join(self.repo, "tests"))
        for rel in ("fleetwatch/dependencies.py", "fleetwatch/archive.py", "fleetwatch/plugins.py"):
            shutil.copy(os.path.join(ROOT, rel), os.path.join(self.repo, rel))
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        subprocess.run(["git", "-C", self.repo, "init", "-q"], check=True, env=env)
        self.env = env

    def plant(self, rel, line):
        path = os.path.join(self.repo, rel)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        subprocess.run(["git", "-C", self.repo, "add", "-A"], check=True, env=self.env)
        with open(path, encoding="utf-8") as fh:
            return sum(1 for _ in fh)

    def coupling(self):
        return [(path, n, e) for path, hits in leak_check.scan_tree(self.repo).items()
                for c, n, e in hits if c == "coupling"]

    def test_the_copied_files_are_clean(self):
        self.plant("fleetwatch/archive.py", "")
        self.assertEqual(self.coupling(), [])

    def test_rule_a_catches_a_planted_private_folder(self):
        n = self.plant("fleetwatch/plugins.py", 'NOTES = Path.home() / ".cla' + 'ude" / "notebook"')
        self.assertEqual(self.coupling(), [("fleetwatch/plugins.py", n, "~/" + ".claude/notebook")])

    def test_rule_b_catches_each_form_of_an_undeclared_program(self):
        forms = ('subprocess.run(["mytracker", "list"], capture_output=True)',
                 'runner.popen(["mytracker", "list"])',
                 'found = shutil.which("mytracker")',
                 'cmd = ["mytracker", "--json"]',
                 'argv = shlex.split(os.environ.get("FLEETWATCH_TRACKER_CMD", "mytracker sync"))',
                 'argv = shlex.split(override or "mytracker")',
                 'def __init__(self, exe="mytracker"):',
                 'return ["mytracker"]')
        for line in forms:
            with self.subTest(line=line):
                n = self.plant("fleetwatch/archive.py", "    " + line)
                self.assertIn(("fleetwatch/archive.py", n, "undeclared program mytracker"), self.coupling())

    def test_rule_b_passes_declared_tools_and_basics_and_skips_files_outside_the_package(self):
        self.plant("fleetwatch/archive.py", '    subprocess.run(["gh", "api"]); subprocess.run(["ps", "-ax"])')
        self.plant("tests/test_x.py", 'subprocess.run(["mytracker", "list"])')
        self.assertEqual(self.coupling(), [])

    def test_rule_b_is_inert_without_a_dependencies_module(self):
        os.remove(os.path.join(self.repo, "fleetwatch", "dependencies.py"))
        self.plant("fleetwatch/archive.py", '    subprocess.run(["mytracker", "list"])')
        self.assertEqual(self.coupling(), [])

    def test_the_text_mode_reports_a_private_folder(self):
        hits = leak_check.scan_text("fine\nsee ~/" + ".claude/notebook/plan.md\n")
        self.assertEqual([(c, n) for c, n, _ in hits], [("coupling", 2)])


@unittest.skipUnless(shutil.which("git"), "needs git")
class HistoryIsScanned(unittest.TestCase):
    """--history finds what the commits being pushed add, even when a later commit removes it,
    and the author and committer addresses."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.repo = t.name
        self.env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="Dev", GIT_COMMITTER_NAME="Dev",
                        GIT_AUTHOR_EMAIL="dev" + "@" + "example.com",
                        GIT_COMMITTER_EMAIL="dev" + "@" + "example.com")
        self.git("init", "-q", "-b", "main")

    def git(self, *args, env=None):
        return subprocess.run(["git", "-C", self.repo] + list(args), check=True, capture_output=True,
                              text=True, env=env or self.env).stdout.strip()

    def commit(self, name, text, env=None):
        with open(os.path.join(self.repo, name), "w") as fh:
            fh.write(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "change " + name, env=env)
        return self.git("rev-parse", "HEAD")

    def test_a_line_added_then_deleted_is_found(self):
        self.commit("a.txt", "clean\n")
        bad = self.commit("a.txt", "clean\nsee /" + "Users/" + "realperson/notes\n")
        self.commit("a.txt", "clean\n")
        self.assertEqual(leak_check.scan_tree(self.repo), {})
        found = leak_check.scan_history(self.repo, "HEAD")
        self.assertEqual(list(found), ["commit %s a.txt" % bad[:12]])
        self.assertEqual(found["commit %s a.txt" % bad[:12]][0][:2], ("home path", 2))
        # a range that leaves the commit out does not report it
        self.assertEqual(leak_check.scan_history(self.repo, bad + "..HEAD"), {})

    def test_author_and_committer_addresses(self):
        self.commit("a.txt", "x\n")
        env = dict(self.env, GIT_AUTHOR_EMAIL="pat" + "@" + "university.edu",
                   GIT_COMMITTER_EMAIL="noreply" + "@" + "anthropic.com")
        sha = self.commit("b.txt", "y\n", env=env)
        found = leak_check.scan_history(self.repo, "HEAD")
        self.assertEqual([c for c, _, _ in found["commit " + sha[:12]]], ["author email"])

    def test_a_private_term_in_a_path_is_found(self):
        sha = self.commit("secretname-notes.txt", "x\n")
        found = leak_check.scan_history(self.repo, "HEAD", ["secretname"])
        self.assertIn("commit %s secretname-notes.txt" % sha[:12], found)


SCRIPT = os.path.join(ROOT, "scripts", "leak_check.py")
# Assembled from parts so this file does not trip its own check.
PLANTED_HOME = "/" + "Users/" + "realperson/notes/plan.md"
INVENTED_TERM = "zebra" + "finch"


class ScriptRun(unittest.TestCase):
    """Runs leak_check.py as a program, in a temp HOME, so no real term list is read."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = t.name
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.env = dict(os.environ)
        self.env.pop(leak_check.ENV_TERMS, None)
        self.env.pop(leak_check.ENV_EXTRA_TERMS, None)
        self.env.update(HOME=self.home, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        GIT_CEILING_DIRECTORIES=self.tmp)

    def run_script(self, *args, stdin=None, cwd=None, env=None):
        return subprocess.run([sys.executable, SCRIPT] + list(args), input=stdin, cwd=cwd or self.tmp,
                              env=env or self.env, capture_output=True, text=True)

    def body(self, text):
        return self.write_file("body.md", text)

    def write_file(self, name, text):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path


class TextMode(ScriptRun):
    """--text FILE (or - for stdin) scans one body before it is posted."""

    def test_a_clean_body_exits_zero(self):
        proc = self.run_script("--text", self.body("Steps to reproduce:\n1. Run fleetwatch --demo\n"))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, "")

    def test_a_home_path_is_reported_by_line_and_category(self):
        proc = self.run_script("--text", self.body("Hello\nsee %s\n" % PLANTED_HOME))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("line 2: home path", proc.stdout)

    def test_a_private_term_is_reported_and_redacted(self):
        terms = os.path.join(self.tmp, "terms.txt")
        with open(terms, "w") as fh:
            fh.write(INVENTED_TERM + "\n")
        env = dict(self.env, FLEETWATCH_LEAK_TERMS=terms)
        proc = self.run_script("--text", self.body("first\n\nthe %s notes\n" % INVENTED_TERM.upper()), env=env)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("line 3: private term", proc.stdout)
        self.assertNotIn(INVENTED_TERM, (proc.stdout + proc.stderr).lower())

    def test_a_whole_word_matches_case_insensitively_at_word_boundaries(self):
        terms = self.write_file("terms.txt", f"word: {INVENTED_TERM}\n")
        env = dict(self.env, FLEETWATCH_LEAK_TERMS=terms)
        clean = self.run_script("--text", self.body(f"{INVENTED_TERM}song and _{INVENTED_TERM}\n"), env=env)
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        hit = self.run_script("--text", self.body(f"first\n({INVENTED_TERM.upper()})\n"), env=env)
        self.assertEqual(hit.returncode, 1, hit.stdout + hit.stderr)
        self.assertEqual(hit.stdout, "line 2: private term\n")
        self.assertEqual(hit.stderr, "")

    def test_a_plain_term_still_matches_inside_a_word(self):
        terms = self.write_file("terms.txt", f"{INVENTED_TERM}\n")
        env = dict(self.env, FLEETWATCH_LEAK_TERMS=terms)
        hit = self.run_script("--text", self.body(f"{INVENTED_TERM.upper()}song\n"), env=env)
        self.assertEqual(hit.returncode, 1, hit.stdout + hit.stderr)
        self.assertEqual(hit.stdout, "line 1: private term\n")

    def test_a_repo_allowance_is_limited_to_the_named_text_target(self):
        repo = "example-org/widget"
        terms = self.write_file("terms.txt", f"allow {repo}: {INVENTED_TERM.upper()}\nword: {INVENTED_TERM}\n")
        env = dict(self.env, FLEETWATCH_LEAK_TERMS=terms)
        body = self.body(f"a {INVENTED_TERM} here\n")
        clean = self.run_script("--text", body, "--repo", repo, env=env)
        self.assertEqual((clean.returncode, clean.stdout, clean.stderr), (0, "", ""))
        for target in ((), ("--repo", "example-org/other"), ("--repo", "other-org/widget")):
            with self.subTest(target=target):
                hit = self.run_script("--text", body, *target, env=env)
                self.assertEqual((hit.returncode, hit.stdout, hit.stderr), (1, "line 1: private term\n", ""))

    def test_a_private_term_is_redacted_from_other_findings(self):
        terms = self.write_file("terms.txt", f"{INVENTED_TERM}\n")
        env = dict(self.env, FLEETWATCH_LEAK_TERMS=terms)
        address = INVENTED_TERM + "@" + "mail.example.com"
        hit = self.run_script("--text", self.body(f"{address}\n"), env=env)
        self.assertEqual(hit.returncode, 1, hit.stdout + hit.stderr)
        self.assertEqual(hit.stdout, "line 1: email\nline 1: private term\n")
        self.assertEqual(hit.stderr, "")

    def test_all_extra_term_files_are_loaded_without_a_primary_list(self):
        first = self.write_file("first.txt", f"# ignored\nword: {INVENTED_TERM} # also ignored\n")
        second = self.write_file("second.txt", "paperbadger\n")
        env = dict(self.env, FLEETWATCH_LEAK_EXTRA_TERMS=os.pathsep.join((first, second)))
        body = self.body(f"ignored\n{INVENTED_TERM}song\n{INVENTED_TERM.upper()}\npaperbadgers\n")
        hit = self.run_script("--text", body, env=env)
        self.assertEqual(hit.returncode, 1, hit.stdout + hit.stderr)
        self.assertEqual(hit.stdout, "line 3: private term\nline 4: private term\n")
        self.assertEqual(hit.stderr, "")

    def test_an_extra_file_can_exempt_a_term_from_the_primary_list(self):
        repo = "example-org/widget"
        terms = self.write_file("terms.txt", f"{INVENTED_TERM}\n")
        extra = self.write_file("extra.txt", f"allow {repo}: {INVENTED_TERM}\n")
        env = dict(self.env, FLEETWATCH_LEAK_TERMS=terms, FLEETWATCH_LEAK_EXTRA_TERMS=extra)
        body = self.body(INVENTED_TERM)
        clean = self.run_script("--text", body, "--repo", repo, env=env)
        self.assertEqual((clean.returncode, clean.stdout, clean.stderr), (0, "", ""))
        hit = self.run_script("--text", body, "--repo", "example-org/other", env=env)
        self.assertEqual((hit.returncode, hit.stdout, hit.stderr), (1, "line 1: private term\n", ""))

    def test_a_missing_extra_file_warns_and_leaves_other_sources_active(self):
        missing = os.path.join(self.tmp, f"{INVENTED_TERM}.txt")
        extra = self.write_file("extra.txt", f"{INVENTED_TERM}\n")
        env = dict(self.env, FLEETWATCH_LEAK_EXTRA_TERMS=os.pathsep.join((missing, extra)))
        clean = self.run_script("--text", self.body("a clean line"), env=env)
        self.assertEqual((clean.returncode, clean.stdout), (0, ""))
        hit = self.run_script("--text", self.body(INVENTED_TERM), env=env)
        self.assertEqual((hit.returncode, hit.stdout), (1, "line 1: private term\n"))
        for proc in (clean, hit):
            self.assertEqual(len(proc.stderr.splitlines()), 1, proc.stderr)
            self.assertIn("warning:", proc.stderr)
            self.assertIn("FLEETWATCH_LEAK_EXTRA_TERMS", proc.stderr)
            self.assertNotIn(INVENTED_TERM, proc.stderr)

    def test_stdin_is_read_with_a_dash(self):
        proc = self.run_script("--text", "-", stdin="ok\n%s\n" % PLANTED_HOME)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("line 2: home path", proc.stdout)
        clean = self.run_script("--text", "-", stdin="nothing here\n")
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)

    def test_the_term_list_default_lives_in_the_home_config_folder(self):
        os.makedirs(os.path.join(self.home, ".config"))
        with open(os.path.join(self.home, ".config", "fleetwatch-leak-terms.txt"), "w") as fh:
            fh.write(INVENTED_TERM + "\n")
        proc = self.run_script("--text", "-", stdin="a %s here\n" % INVENTED_TERM)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("line 1: private term", proc.stdout)


@unittest.skipUnless(shutil.which("git"), "needs git")
class RootOption(ScriptRun):
    """The tree, --messages and --history scan the current folder's repository, or --root's."""

    def setUp(self):
        super().setUp()
        self.repo = os.path.join(self.tmp, "other")
        os.makedirs(self.repo)
        self.env.update(GIT_AUTHOR_NAME="Dev", GIT_COMMITTER_NAME="Dev",
                        GIT_AUTHOR_EMAIL="dev" + "@" + "example.com",
                        GIT_COMMITTER_EMAIL="dev" + "@" + "example.com")
        with open(os.path.join(self.repo, "a.txt"), "w") as fh:
            fh.write("see %s\n" % PLANTED_HOME)
        for args in (("init", "-q", "-b", "main"), ("add", "-A"), ("commit", "-q", "-m", "first")):
            self.git(*args)
        self.sub = os.path.join(self.repo, "deeper")
        os.makedirs(self.sub)

    def git(self, *args):
        subprocess.run(["git", "-C", self.repo] + list(args), check=True, env=self.env)

    def test_the_default_root_is_the_current_folders_repository(self):
        proc = self.run_script(cwd=self.sub)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("a.txt:1: home path", proc.stdout)

    def test_root_names_another_repository(self):
        proc = self.run_script("--root", self.repo, cwd=self.tmp)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("a.txt:1: home path", proc.stdout)

    def test_messages_and_history_take_the_range_in_that_repository(self):
        msgs = self.run_script("--messages", "HEAD", cwd=self.sub)
        self.assertEqual(msgs.returncode, 0, msgs.stdout + msgs.stderr)
        hist = self.run_script("--history", "HEAD", cwd=self.sub)
        self.assertEqual(hist.returncode, 1, hist.stdout + hist.stderr)
        self.assertIn("a.txt:1: home path", hist.stdout)

    def test_a_private_term_in_a_path_is_redacted_from_reports(self):
        terms = self.write_file("terms.txt", f"{INVENTED_TERM}\n")
        env = dict(self.env, FLEETWATCH_LEAK_TERMS=terms)
        rel = f"{INVENTED_TERM}.txt"
        self.write_file(os.path.join("other", rel), "clean\n")
        self.git("add", "--", rel)
        self.git("commit", "-qm", "another file")
        for mode in ((), ("--history", "HEAD")):
            with self.subTest(mode=mode):
                hit = self.run_script(*mode, "--root", self.repo, env=env)
                self.assertEqual(hit.returncode, 1, hit.stdout + hit.stderr)
                self.assertIn("<redacted>: private term", hit.stdout)
                self.assertNotIn(INVENTED_TERM, hit.stdout + hit.stderr)

    def test_git_modes_fall_back_to_origin_without_a_push_target(self):
        repo = "example-org/widget"
        terms = self.write_file("terms.txt", f"{INVENTED_TERM}\nallow {repo}: {INVENTED_TERM}\n")
        env = dict(self.env, FLEETWATCH_LEAK_TERMS=terms)
        self.write_file(os.path.join("other", "a.txt"), f"a {INVENTED_TERM} here\n")
        self.git("add", "a.txt")
        self.git("commit", "-qm", f"mention {INVENTED_TERM}")
        self.git("remote", "add", "upstream", f"https://example.com/{repo}.git")
        modes = ((), ("--messages", "HEAD^..HEAD"), ("--history", "HEAD^..HEAD"))

        for mode in modes:
            with self.subTest(mode=mode, origin=None):
                hit = self.run_script(*mode, "--root", self.repo, env=env)
                self.assertEqual(hit.returncode, 1, hit.stdout + hit.stderr)
                self.assertIn("private term", hit.stdout)

        self.git("remote", "add", "origin", "https://example.com/example-org/other.git")
        for remote, status in (
            ("https://example.com/example-org/other.git", 1),
            ("file:///example-org/widget", 1),
            (f"https://example.com/{repo}.git", 0),
            (f"ssh://example.com:2222/{repo}", 0),
            (f"git@example.com:{repo}.git", 0),
        ):
            self.git("remote", "set-url", "origin", remote)
            for mode in modes:
                with self.subTest(origin=remote, mode=mode):
                    proc = self.run_script(*mode, "--root", self.repo, env=env)
                    self.assertEqual(proc.returncode, status, proc.stdout + proc.stderr)
                    self.assertEqual(bool(proc.stdout), bool(status), proc.stdout)
                    self.assertNotIn(INVENTED_TERM, proc.stdout + proc.stderr)

    def test_pre_push_uses_the_destination_url_for_allowances(self):
        repo = "example-org/widget"
        terms = self.write_file("terms.txt", f"{INVENTED_TERM}\nallow {repo}: {INVENTED_TERM}\n")
        env = dict(self.env, FLEETWATCH_LEAK_TERMS=terms,
                   PATH=os.pathsep.join((os.path.dirname(sys.executable), self.env["PATH"])))
        self.write_file(os.path.join("other", "a.txt"), f"a {INVENTED_TERM} here\n")
        self.git("add", "a.txt")
        self.git("commit", "-qm", f"mention {INVENTED_TERM}")
        local, remote = subprocess.check_output(["git", "rev-parse", "HEAD", "HEAD^"],
                                                cwd=self.repo, env=env, text=True).split()
        refs = f"refs/heads/trunk {local} refs/heads/trunk {remote}\n"
        scripts = os.path.join(self.repo, "scripts")
        os.mkdir(scripts)
        hook = os.path.join(scripts, "pre-push")
        shutil.copyfile(os.path.join(ROOT, "scripts", "pre-push"), hook)
        shutil.copyfile(SCRIPT, os.path.join(scripts, "leak_check.py"))
        self.git("remote", "add", "origin", "https://example.com/example-org/other.git")

        def pre_push(url):
            return subprocess.run(["sh", hook, "origin", url], cwd=self.repo, env=env, input=refs,
                                  capture_output=True, text=True, timeout=30)

        allowed = pre_push(f"git@example.com:{repo}.git")
        self.assertEqual(allowed.returncode, 0, allowed.stdout + allowed.stderr)
        self.git("remote", "set-url", "origin", f"https://example.com/{repo}.git")
        for url in ("https://example.com/example-org/other.git", "file:///example-org/widget"):
            with self.subTest(url=url):
                refused = pre_push(url)
                self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                self.assertIn("private term", refused.stdout)
                self.assertNotIn(INVENTED_TERM, refused.stdout + refused.stderr)

    def test_outside_a_repository_it_says_so(self):
        proc = self.run_script(cwd=self.home)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("--root", proc.stderr)


@unittest.skipUnless(shutil.which("git"), "needs git")
class AuthorsMode(ScriptRun):
    """--authors RANGE scans only the author and committer addresses of each commit in RANGE."""

    def setUp(self):
        super().setUp()
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        self.env.update(GIT_AUTHOR_NAME="Dev", GIT_COMMITTER_NAME="Dev",
                        GIT_AUTHOR_EMAIL="dev" + "@" + "example.com",
                        GIT_COMMITTER_EMAIL="dev" + "@" + "example.com")
        subprocess.run(["git", "-C", self.repo, "init", "-q", "-b", "main"], check=True, env=self.env)

    def commit(self, text, **extra):
        with open(os.path.join(self.repo, "a.txt"), "w") as fh:
            fh.write(text)
        env = dict(self.env, **extra)
        subprocess.run(["git", "-C", self.repo, "add", "-A"], check=True, env=env)
        subprocess.run(["git", "-C", self.repo, "commit", "-q", "-m", "c"], check=True, env=env)
        return subprocess.run(["git", "-C", self.repo, "rev-parse", "HEAD"], check=True, env=env,
                              capture_output=True, text=True).stdout.strip()

    def test_added_lines_are_not_scanned(self):
        self.commit("clean\n")
        self.commit("see %s\n" % PLANTED_HOME)
        self.commit("clean\n")
        proc = self.run_script("--authors", "HEAD", cwd=self.repo)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, "")

    def test_an_author_or_committer_address_is_reported(self):
        self.commit("x\n")
        sha = self.commit("y\n", GIT_AUTHOR_EMAIL="pat" + "@" + "university.edu")
        other = self.commit("z\n", GIT_COMMITTER_EMAIL="sam" + "@" + "university.edu")
        proc = self.run_script("--authors", "HEAD", cwd=self.repo)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("commit %s: author email" % sha[:12], proc.stdout)
        self.assertIn("commit %s: committer email" % other[:12], proc.stdout)
        self.assertEqual(leak_check.scan_authors(self.repo, sha + "..HEAD"),
                         {"commit " + other[:12]: [("committer email", 0, "sam" + "@" + "university.edu")]})

    def test_a_private_term_in_an_address_is_reported_and_redacted(self):
        terms = os.path.join(self.tmp, "terms.txt")
        with open(terms, "w") as fh:
            fh.write(INVENTED_TERM + "\n")
        self.commit("x\n", GIT_AUTHOR_EMAIL=INVENTED_TERM + "@" + "users.noreply.github.com")
        proc = self.run_script("--authors", "HEAD", cwd=self.repo, env=dict(self.env, FLEETWATCH_LEAK_TERMS=terms))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("author email", proc.stdout)
        self.assertNotIn(INVENTED_TERM, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
