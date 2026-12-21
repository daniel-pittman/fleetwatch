"""Building real indexes in a temp HOME for the index and search journeys.

Indexes are made the way a user makes them: `fleetwatch index add` from inside a session, then
`fleetwatch index refresh`, then `fleetwatch search`, all through the real CLI. Three stand-ins
keep that possible on a machine with no network and no search models:

- every index builds TF-IDF keyword vectors (`similarity.backend: tfidf` in the index's
  search_overrides.yaml, the documented setting), so no embedding model is downloaded;
- the cross-encoder `search --all` insists on is a small script named in
  `similarity.embedding_pythons` (the documented way to borrow another interpreter), which scores
  each pair by the query words the text holds; an importable sentence-transformers in the test's
  own environment is hidden so that script is the one used;
- `paths.build_python` in settings.toml is a script that runs the real build, or, while a flag
  file exists, kills the refresh that started it: a logout or shutdown in the window between the
  corpus write and the engine build.
"""
import importlib.util
import os
from pathlib import Path
import re
import sys

try:
    import yaml
except ImportError:      # the memory extra is not installed; the tests skip
    yaml = None

from tests.fixtures.messy import harness as H

HAVE_EXTRAS = all(importlib.util.find_spec(m) is not None for m in ("yaml", "numpy", "spacy"))
HAVE_MODEL = HAVE_EXTRAS and importlib.util.find_spec("en_core_web_sm") is not None
SKIP_EXTRAS = ("the memory extra (PyYAML, numpy, spaCy with en_core_web_sm) is not installed; "
               "these journeys build real indexes")

# Session names and IDs of the corpus's index owners.
OWNERS = (("Widget Docs", H.AAAA), ("Widget Review", H.BBBB), ("Widget Archive", H.CCCC))

RERANKER = """#!%(python)s
import json, sys, re
from array import array
if len(sys.argv) < 6:
    sys.exit(0)            # the probe: "can this interpreter import sentence_transformers"
pairs = json.load(open(sys.argv[3]))
words = lambda s: set(re.findall(r"[a-z0-9]+", s.lower()))
scores = array("f", [float(len(words(q) & words(t))) + 1.0 / (1 + len(t)) for q, t in pairs])
with open(sys.argv[4], "wb") as fh:
    scores.tofile(fh)
"""

BUILD_PYTHON = """#!%(python)s
import os, signal, sys
flag = %(flag)r
if os.path.exists(flag):
    os.unlink(flag)
    os.kill(os.getppid(), signal.SIGKILL)
    sys.exit(1)
os.execv(%(python)r, [%(python)r] + sys.argv[1:])
"""

HIDE_ST = "raise ImportError('sentence-transformers is hidden in these journeys')\n"


class IndexHome(H.Home):
    """A temp HOME whose indexes build with TF-IDF and whose builds can be killed on demand."""

    def __init__(self, test, protected=("sealed",)):
        super().__init__(test, settings="")
        self.kill_flag = self.root / "kill-next-build"
        build = self.root / "stand-ins" / "build-python"
        build.parent.mkdir()
        build.write_text(BUILD_PYTHON % {"python": sys.executable, "flag": str(self.kill_flag)})
        build.chmod(0o755)
        self.reranker = self.root / "stand-ins" / "reranker-python"
        self.reranker.write_text(RERANKER % {"python": sys.executable})
        self.reranker.chmod(0o755)
        hide = self.root / "stand-ins" / "hide" / "sentence_transformers"
        hide.mkdir(parents=True)
        (hide / "__init__.py").write_text(HIDE_ST)
        self.env["PYTHONPATH"] = os.pathsep.join((str(hide.parent), self.env["PYTHONPATH"]))
        self.env["HF_HUB_OFFLINE"] = "1"
        self.env["TRANSFORMERS_OFFLINE"] = "1"
        root_settings = ('timezone = "UTC"\n\n[paths]\nbuild_python = "%s"\n\n[groups]\n'
                         'protected = [%s]\n' % (build, ", ".join('"%s"' % g for g in protected)))
        (self.config / "settings.toml").write_text(root_settings)
        self.registry_dir = self.config / "indexes"
        (self.registry_dir / "registry.d").mkdir(parents=True)
        self.index_data = self.data / "fleetwatch" / "indexes"

    def groups(self, groups):
        """Declare the registry's groups before any `index add` (readers per group)."""
        (self.registry_dir / "registry.yaml").write_text(yaml.safe_dump(
            {"groups": {g: {"readers": list(r)} for g, r in groups.items()}}, sort_keys=False))

    def add_docs_index(self, session, sid, docs, group="team", include=None):
        """`index add --docs` from inside the session; returns the index name."""
        self.transcript(sid, [{"type": "user", "sessionId": sid, "uuid": "u-" + sid[:8],
                               "timestamp": "2026-12-14T16:00:00Z", "cwd": "/Users/alex/widget",
                               "message": {"role": "user", "content": "outline the widget plan"}}])
        args = ["index", "add", "--group", group, "--docs", str(docs)]
        for glob in include or ():
            args += ["--include", glob]
        r = self.as_session(session, sid, *args)
        if r.returncode != 0:
            raise AssertionError("index add failed: %s%s" % (r.stdout, r.stderr))
        name = re.search(r"added index (\S+)", r.stdout).group(1)
        self.overrides(name)
        return name

    def overrides(self, name):
        (self.registry_dir / name / "search_overrides.yaml").write_text(yaml.safe_dump({
            "similarity": {"backend": "tfidf", "model": "none",
                           "reranker": "BAAI/bge-reranker-base",
                           "embedding_pythons": [str(self.reranker)]}}))

    def entry_file(self, name):
        return self.registry_dir / "registry.d" / (name + ".yaml")

    def edit_entry(self, name, change):
        path = self.entry_file(name)
        doc = yaml.safe_load(path.read_text())
        change(doc["indexes"][name])
        path.write_text(yaml.safe_dump(doc, sort_keys=False))

    def refresh(self, session, sid, name, kill=False, timeout=300):
        """`index refresh NAME --no-tag` from inside the owner's session."""
        if kill:
            self.kill_flag.write_text("1")
        r = self.as_session(session, sid, "index", "refresh", name, "--no-tag", timeout=timeout)
        if kill and self.kill_flag.exists():
            raise AssertionError("the refresh never reached the build: %s%s" % (r.stdout, r.stderr))
        return r

    def search(self, session, sid, *args, timeout=300):
        return self.as_session(session, sid, "search", *args, timeout=timeout)

    def config_file(self, name):
        return self.registry_dir / name / "search_config.yaml"


def hits(output):
    """(index or "", file name) of each result printed by `fleetwatch search`."""
    out = []
    for line in output.splitlines():
        m = re.match(r"\s*\d+\. \[\S+\s+[-0-9.]+\s*\]\s+\S+\s+area \S+\s+\S+\s+(\S+)(?:.*\[([^\]]+)\])?\s*$",
                     line)
        if m:
            out.append((m.group(2) or "", m.group(1)))
    return out


def words_of(output):
    return set(w.lower() for w in re.findall(r"[^\W\d_]{2,}", output))


def write_docs(folder, files):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        p = folder / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return folder
