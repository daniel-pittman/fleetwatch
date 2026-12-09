"""Board rows for source watches: one per session whose watched sources carry a flag.

The watch run writes each source it checked as a small record under a `sources` key in the session's watch
state document. This module only reads those records. A row holds the source's label and a flag word, never
a URL or anything fetched, so a label that is not plain words is dropped instead of shown.
"""
import glob
import os
import re

from . import data

# flag word as stored -> words on the board; an unknown flag is ignored, never shown
FLAG_WORDS = {"new": "new", "changed": "changed", "gone": "gone", "blocked": "blocked",
              "needs-signin": "needs sign-in", "stale": "stale", "due": "due"}
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,39}")
OWNER_STATES = ("stopped", "quiet", "parked", "active")


def source_parts(doc):
    """["bylaws changed", ...] for the flagged entries of a watch state document's `sources`, in stored
    order. A missing or malformed list, a label that is not plain words and an unknown flag give nothing."""
    sources = doc.get("sources") if isinstance(doc, dict) else None
    if not isinstance(sources, list):
        return []
    parts = []
    for src in sources:
        if not isinstance(src, dict):
            continue
        label, word = src.get("label"), FLAG_WORDS.get(src.get("flag")) if isinstance(src.get("flag"), str) else None
        if word and isinstance(label, str) and LABEL.fullmatch(label):
            parts.append("%s %s" % (label, word))
    return parts


def board_rows(now=None):
    """One BoardRow per state file whose session has flagged sources. Reads only."""
    from .watches import SID, BoardRow, state_dir
    out = []
    for path in sorted(glob.glob(os.path.join(glob.escape(state_dir()), "*.json"))):
        try:
            doc = data.load_json(path)
        except (OSError, ValueError):
            continue
        sid = doc.get("sessionId") if isinstance(doc, dict) else None
        if not isinstance(sid, str) or not SID.fullmatch(sid):
            continue
        parts = source_parts(doc)
        if not parts:
            continue
        owner = data.clean(doc.get("session") or sid).strip()[:80]
        who = doc.get("owner_state") if doc.get("owner_state") in OWNER_STATES else "stopped"
        out.append(BoardRow("watch-src:" + sid, sid, owner, who, parts=parts, checked=data.to_epoch(doc.get("checked"))))
    return out
