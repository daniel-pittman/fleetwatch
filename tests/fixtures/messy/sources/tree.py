"""A messy docs root for source tests, built at test time inside a temp folder.

- `notes/` holds the index's Markdown and the source's files;
- `node_modules/` is a large fake dependency tree and `.git/` a fake repository, both of which
  no index reads;
- `shared` is a symlinked folder that points outside the root.
"""
from pathlib import Path


def build(root, *, packages=120, depth=3, objects=64):
    root = Path(root)
    (root / "notes").mkdir(parents=True)
    (root / "notes" / "widget-overview.md").write_text("# Widget overview\n\nNotes by alex.\n")
    modules = root / "node_modules"
    for n in range(packages):
        folder = modules / ("pkg-%03d" % n)
        for level in range(depth):
            folder = folder / ("lib%d" % level)
        folder.mkdir(parents=True)
        (folder / "index.js").write_text("module.exports = %d;\n" % n)
    git = root / ".git" / "objects"
    for n in range(objects):
        (git / ("%02x" % n)).mkdir(parents=True)
    outside = root.parent / (root.name + "-shared")
    (outside / "drafts").mkdir(parents=True)
    (outside / "drafts" / "plan.md").write_text("# Plan\n")
    (root / "shared").symlink_to(outside, target_is_directory=True)
    return root
