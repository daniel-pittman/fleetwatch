"""Checks for the optional Claude Code plugin and root marketplace manifest."""

import json
import os
import re
import shlex
import stat
import subprocess
import tempfile
import textwrap
import tomllib
import unittest
from pathlib import Path

from fleetwatch.hooks import HOOK_EVENTS, wiring
from tests import shared_executables

REPO_ROOT = Path(__file__).resolve().parent.parent
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
MARKETPLACE_PATH = REPO_ROOT / ".claude-plugin" / "marketplace.json"
PLUGIN_ROOT = REPO_ROOT / "integrations" / "claude-code"
PLUGIN_MANIFEST_PATH = PLUGIN_ROOT / ".claude-plugin" / "plugin.json"
HOOKS_PATH = PLUGIN_ROOT / "hooks" / "hooks.json"
WRAPPER_PATH = PLUGIN_ROOT / "hooks" / "fleetwatch-hook"
PLUGIN_README_PATH = PLUGIN_ROOT / "README.md"

# The plugin must wire exactly the hooks `fleetwatch hook --list` reports: (hook_name, claude_event).
EXPECTED_HOOKS = tuple(sorted(HOOK_EVENTS.items()))
KEBAB_CASE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
HOOK_COMMAND_PREFIX = '"${CLAUDE_PLUGIN_ROOT}/hooks/fleetwatch-hook" '

FAKE_FLEETWATCH = textwrap.dedent("""\
    #!/bin/sh
    if [ "${FAKE_FLEETWATCH_EXIT}" = 2 ]; then
        printf '%s\\n' 'fleetwatch: error: unrecognized arguments: hook' >&2
        printf '%s\\n' 'partial output'
        exit 2
    fi
    printf '%s\\n' "$*"
    cat
""")


def _load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _expected_hooks():
    """Return the (hook_name, event) pairs reported by `fleetwatch hook --list`."""
    return list(EXPECTED_HOOKS)


def _extract_hooks_from_config(hooks_doc):
    """Return list of (hook_name, event, handler) tuples from hooks/hooks.json."""
    hooks_map = hooks_doc.get("hooks")
    if not isinstance(hooks_map, dict):
        raise AssertionError("hooks.json must wrap events in a top-level 'hooks' object")
    found = []
    for event, groups in hooks_map.items():
        if not isinstance(groups, list) or not groups:
            raise AssertionError(f"event {event!r} must map to a non-empty list of matcher groups")
        for group in groups:
            if not isinstance(group, dict):
                raise AssertionError(f"matcher group under {event!r} must be an object")
            handlers = group.get("hooks")
            if not isinstance(handlers, list) or not handlers:
                raise AssertionError(f"matcher group under {event!r} must have a non-empty 'hooks' list")
            for handler in handlers:
                command = handler.get("command", "")
                if not isinstance(command, str) or not command.startswith(HOOK_COMMAND_PREFIX):
                    raise AssertionError(
                        f"hook under {event!r} must invoke the quoted plugin wrapper: got {command!r}"
                    )
                rest = shlex.split(command[len(HOOK_COMMAND_PREFIX):])
                if len(rest) != 1:
                    raise AssertionError(f"expected one hook name argument under {event!r}: got {rest!r}")
                found.append((rest[0], event, handler))
    return found


class ClaudePluginTests(unittest.TestCase):
    def test_plugin_manifest_parses_and_has_required_fields(self):
        manifest = _load_json(PLUGIN_MANIFEST_PATH)
        self.assertEqual("fleetwatch", manifest.get("name"))
        self.assertRegex(manifest["name"], KEBAB_CASE)
        self.assertTrue(isinstance(manifest.get("version"), str) and manifest["version"].strip())
        self.assertTrue(isinstance(manifest.get("description"), str) and manifest["description"].strip())
        author = manifest.get("author")
        self.assertIsInstance(author, dict)
        self.assertTrue(isinstance(author.get("name"), str) and author["name"].strip())
        self.assertNotIn("email", author)
        self.assertTrue(str(manifest.get("homepage", "")).startswith("https://"))
        self.assertEqual("MIT", manifest.get("license"))
        # hooks/hooks.json is auto-loaded from the default location; listing it
        # in plugin.json would load the file twice.
        self.assertNotIn("hooks", manifest)

    def test_plugin_version_matches_pyproject(self):
        pyproject = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
        package_version = pyproject["project"]["version"]
        plugin_version = _load_json(PLUGIN_MANIFEST_PATH).get("version")
        self.assertEqual(
            package_version,
            plugin_version,
            "plugin.json version must match pyproject.toml version on every release bump",
        )

    def test_marketplace_manifest_points_to_plugin(self):
        marketplace = _load_json(MARKETPLACE_PATH)
        plugin_manifest = _load_json(PLUGIN_MANIFEST_PATH)
        self.assertEqual("fleetwatch", marketplace.get("name"))
        self.assertTrue(isinstance(marketplace.get("description"), str) and marketplace["description"].strip())
        owner = marketplace.get("owner")
        self.assertIsInstance(owner, dict)
        self.assertTrue(isinstance(owner.get("name"), str) and owner["name"].strip())
        self.assertNotIn("email", owner)

        plugins = marketplace.get("plugins")
        self.assertIsInstance(plugins, list)
        self.assertEqual(1, len(plugins))
        entry = plugins[0]
        self.assertEqual(plugin_manifest["name"], entry.get("name"))
        source = entry.get("source")
        self.assertEqual("./integrations/claude-code", source)
        self.assertNotIn("..", source)
        self.assertNotIn("\\", source)
        resolved = (REPO_ROOT / source).resolve()
        self.assertEqual(PLUGIN_ROOT.resolve(), resolved)
        self.assertTrue((resolved / ".claude-plugin" / "plugin.json").is_file())
        # Setting version on both the marketplace entry and plugin.json triggers a
        # validator warning because plugin.json takes precedence.
        self.assertNotIn("version", entry)

    def test_hooks_json_matches_expected_commands_and_timeouts(self):
        hooks_doc = _load_json(HOOKS_PATH)
        extracted = _extract_hooks_from_config(hooks_doc)
        actual_pairs = [(name, event) for name, event, _ in extracted]
        self.assertEqual(sorted(_expected_hooks()), sorted(actual_pairs))
        for name, event, handler in extracted:
            expected = dict(wiring(name)["hooks"][0], command=HOOK_COMMAND_PREFIX + name)
            self.assertEqual(expected, handler, f"{event}/{name} must match `fleetwatch hook --list`")
        self.assertEqual("Bash", hooks_doc["hooks"]["PostToolUse"][0]["matcher"])

    def test_wrapper_exists_and_is_executable(self):
        self.assertTrue(WRAPPER_PATH.is_file())
        mode = WRAPPER_PATH.stat().st_mode
        self.assertTrue(mode & stat.S_IXUSR, "hooks/fleetwatch-hook must have execute permission")
        self.assertTrue(os.access(WRAPPER_PATH, os.X_OK))

    def test_plugin_readme_documents_install_requirements_and_removal(self):
        readme = PLUGIN_README_PATH.read_text(encoding="utf-8")
        self.assertIn("optional", readme.lower())
        self.assertIn("fleetwatch 1.13 or later", readme)
        self.assertIn("PATH", readme)
        self.assertIn("/plugin marketplace add daniel-pittman/fleetwatch", readme)
        self.assertIn("/plugin install fleetwatch@fleetwatch", readme)
        self.assertIn("/plugin uninstall fleetwatch@fleetwatch", readme)
        for hook_name, event in _expected_hooks():
            self.assertIn(f"fleetwatch hook {hook_name}", readme)
            self.assertIn(event, readme)

    def test_wrapper_fails_open_when_fleetwatch_not_on_path(self):
        with tempfile.TemporaryDirectory(prefix="fw-plugin-missing-") as tmp:
            empty_bin = Path(tmp) / "empty-bin"
            empty_bin.mkdir()
            home_dir = Path(tmp) / "home"
            home_dir.mkdir()
            env = {
                "HOME": str(home_dir),
                "PATH": str(empty_bin),
            }
            payload = json.dumps({"session_id": "demo-1", "cwd": "/Users/alex/widget"})
            result = subprocess.run(
                [str(WRAPPER_PATH), "status-question"],
                input=payload,
                text=True,
                capture_output=True,
                env=env,
                timeout=10,
            )
            self.assertEqual(0, result.returncode)
            self.assertEqual("", result.stdout)
            self.assertEqual("", result.stderr)

    def test_wrapper_fails_open_without_arguments(self):
        with tempfile.TemporaryDirectory(prefix="fw-plugin-noargs-") as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            home_dir = Path(tmp) / "home"
            home_dir.mkdir()
            shared_executables.link(bin_dir, "fleetwatch", "claude-plugin-fake-fleetwatch", FAKE_FLEETWATCH)
            env = {
                "HOME": str(home_dir),
                "PATH": f"{bin_dir}:/usr/bin:/bin",
            }
            result = subprocess.run(
                [str(WRAPPER_PATH)],
                input="{}",
                text=True,
                capture_output=True,
                env=env,
                timeout=10,
            )
            self.assertEqual(0, result.returncode)
            self.assertEqual("", result.stdout)
            self.assertEqual("", result.stderr)

    def test_wrapper_discards_output_from_an_older_cli(self):
        with tempfile.TemporaryDirectory(prefix="fw-plugin-older-") as tmp:
            home_dir = Path(tmp) / "home"
            home_dir.mkdir()
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            shared_executables.link(bin_dir, "fleetwatch", "claude-plugin-fake-fleetwatch", FAKE_FLEETWATCH)
            env = {"HOME": str(home_dir), "PATH": str(bin_dir), "FAKE_FLEETWATCH_EXIT": "2"}
            for name, _ in _expected_hooks():
                with self.subTest(name=name):
                    result = subprocess.run([str(WRAPPER_PATH), name], input="{}", env=env,
                                            capture_output=True, text=True, timeout=10)
                    self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_wrapper_hands_over_a_design_review(self):
        with tempfile.TemporaryDirectory(prefix="fw-plugin-review-") as tmp:
            shared_executables.link(tmp, "fleetwatch", "claude-plugin-fake-review",
                                    "#!/bin/sh\necho 'fleetwatch design review of report'\necho '1. note'\nexit 2\n")
            result = subprocess.run([str(WRAPPER_PATH), "design-review"], input="{}", capture_output=True, text=True,
                                    env={"HOME": tmp, "PATH": tmp + ":/usr/bin:/bin"}, timeout=10)
            self.assertEqual((result.returncode, result.stdout, result.stderr),
                             (2, "fleetwatch design review of report\n1. note\n", ""))

    def test_hooks_json_commands_forward_to_fleetwatch_with_spaces_in_root(self):
        hooks_doc = _load_json(HOOKS_PATH)
        extracted = _extract_hooks_from_config(hooks_doc)
        with tempfile.TemporaryDirectory(prefix="fw-plugin-exec-") as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            home_dir = Path(tmp) / "home"
            home_dir.mkdir()
            shared_executables.link(bin_dir, "fleetwatch", "claude-plugin-fake-fleetwatch", FAKE_FLEETWATCH)
            spaced_root = Path(tmp) / "plugin root with spaces"
            spaced_root.symlink_to(PLUGIN_ROOT)

            env = {
                "HOME": str(home_dir),
                "PATH": f"{bin_dir}:/usr/bin:/bin",
                "CLAUDE_PLUGIN_ROOT": str(spaced_root),
            }
            for hook_name, event, handler in extracted:
                payload = json.dumps({"hook_event_name": event, "session_id": "demo-2", "cwd": "/Users/alex/widget"}) + "\n"
                result = subprocess.run(
                    ["/bin/sh", "-c", handler["command"]],
                    input=payload,
                    text=True,
                    capture_output=True,
                    env=env,
                    timeout=10,
                )
                self.assertEqual(0, result.returncode, f"{event}/{hook_name} stderr: {result.stderr}")
                self.assertEqual("", result.stderr)
                argv_line, _, forwarded_stdin = result.stdout.partition("\n")
                self.assertEqual(f"hook {hook_name}", argv_line)
                self.assertEqual(payload, forwarded_stdin)


if __name__ == "__main__":
    unittest.main()
