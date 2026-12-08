"""Keep test executables in the process-scoped fixture."""

import ast
from pathlib import Path
import unittest


TESTS = Path(__file__).resolve().parent

# These calls change directory search permissions, not a regular file's execute
# bit. Their exact syntax is pinned so a new chmod site needs review.
DIRECTORY_MODES = {
    ("test_policy.py", "folder.chmod(511)"),
    ("test_persona_board.py", "config.parent.chmod(448)"),
    ("test_persona_board.py", "config.parent.parent.chmod(448)"),
    ("test_persona_examples.py", "os.chmod(folder, 448)"),
    ("test_persona_modules.py", "home.chmod(509)"),
    ("test_persona_modules.py", "self.state.chmod(511)"),
    ("test_persona_modules.py", "self.state.chmod(1023)"),
    ("test_persona_modules.py", "self.state.chmod(509)"),
    ("test_persona_modules.py", "target.parent.chmod(511)"),
    ("test_persona_modules.py", "folder.chmod(504)"),
    ("test_persona_modules.py", "self.root.chmod(1023)"),
    ("test_persona_modules.py", "(self.config / 'persona').chmod(511)"),
    ("test_persona_modules.py", "self.root.chmod(511)"),
    ("test_persona_modules.py", "self.root.chmod(448)"),
    ("test_refresh_reconcile.py", "os.chmod(refresh.ROOT, 493)"),
    ("test_resume.py", "os.chmod(folder, 511)"),
    ("test_resume.py", "os.chmod(folder, 464)"),
    ("test_resume.py", "os.chmod(real, 448)"),
}

# These variable modes restore existing non-executable files or are constrained
# by their test data. A change to the expression requires an audit.
NONEXECUTABLE_MODES = {
    ("test_persona_modules.py", "path.chmod(mode | stat.S_IWGRP)"),
    ("test_persona_modules.py", "path.chmod(mode)"),
    ("test_presence.py", "target.chmod(int(mode, 8))"),
    ("test_settings_edit.py", "os.chmod(self.path, mode)"),
}

SAFE_MODE_COPIES = {
    ("test_codex_parse.py", "shutil.copy(plain, both)"),
    ("test_leak_check.py", "shutil.copy(os.path.join(ROOT, rel), os.path.join(self.repo, rel))"),
}


class StandInGuard(unittest.TestCase):
    def test_executable_creation_is_confined_to_shared_fixture(self):
        violations = []
        for path in TESTS.rglob("*.py"):
            if path.name == "shared_executables.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
                if not isinstance(call.func, ast.Attribute):
                    continue
                name = call.func.attr
                key = (path.name, ast.unparse(call))
                if name in {"chmod", "fchmod", "lchmod"}:
                    if key in DIRECTORY_MODES or key in NONEXECUTABLE_MODES:
                        continue
                    index = 1 if isinstance(call.func.value, ast.Name) and call.func.value.id == "os" else 0
                    try:
                        mode = ast.literal_eval(call.args[index])
                    except (IndexError, ValueError, TypeError):
                        violations.append((path.name, call.lineno, "variable chmod mode"))
                    else:
                        if mode & 0o111:
                            violations.append((path.name, call.lineno, "executable chmod"))
                elif name == "open" and isinstance(call.func.value, ast.Name) and call.func.value.id == "os":
                    flags = ast.unparse(call.args[1]) if len(call.args) > 1 else ""
                    if "O_CREAT" not in flags:
                        continue
                    try:
                        mode = ast.literal_eval(call.args[2])
                    except (IndexError, ValueError, TypeError):
                        violations.append((path.name, call.lineno, "unknown os.open mode"))
                    else:
                        if mode & 0o111:
                            violations.append((path.name, call.lineno, "executable os.open"))
                elif name in {"copy", "copy2", "copymode", "copystat"}:
                    if isinstance(call.func.value, ast.Name) and call.func.value.id == "shutil" and key not in SAFE_MODE_COPIES:
                        violations.append((path.name, call.lineno, "mode-preserving copy"))
        self.assertEqual([], violations)


if __name__ == "__main__":
    unittest.main()
