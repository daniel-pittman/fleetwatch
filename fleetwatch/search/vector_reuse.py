"""Vectors for a build's windows, taken from the database it replaces where the text is unchanged.

Every stored vector is found by a key made from the exact text the model was given. A build asks
only for the keys of its own corpus, so nothing of a text that left the corpus is carried over.
"""
import contextlib
import hashlib
import sqlite3

# Beside the tables a search reads, so a release that does not know this one still can. A text that
# fills several windows has one row, naming one of them.
KEY_TABLE = "vector_keys (key BLOB PRIMARY KEY, chunk_id INTEGER, window INTEGER) WITHOUT ROWID"


def text_key(text):
    return hashlib.sha256(text.encode("utf-8")).digest()


def stored_vectors(db_path, version, model, keys):
    """{key: vector bytes} for those of `keys` the database at `db_path` holds a usable vector for.

    {} when the database is missing, unreadable, without keys, or not made by `model` under index
    version `version`: the caller then embeds. A file found damaged part way gives nothing at all,
    since what was read before the damage is no more trustworthy."""
    import numpy as np
    found = {}
    try:
        with contextlib.closing(sqlite3.connect(db_path.absolute().as_uri() + "?mode=ro", uri=True)) as con:
            meta = dict(con.execute("SELECT key, value FROM meta"))
            if (meta["version"], meta["model"]) != (version, model) \
                    or not meta["backend"].startswith("sentence-transformers"):
                return {}
            size = int(meta["dim"]) * np.dtype("float32").itemsize
            for key in keys:
                row = con.execute("SELECT v.val FROM vector_keys k JOIN vectors v ON v.chunk_id = k.chunk_id"
                                  " AND v.window = k.window WHERE k.key = ?", (key,)).fetchone()
                if row and isinstance(row[0], bytes) and len(row[0]) == size \
                        and np.isfinite(np.frombuffer(row[0], dtype="float32")).all():
                    found[key] = row[0]
    except (sqlite3.Error, KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return {}
    return found


def window_vectors(texts, keys, stored, encode):
    """(vector bytes for each of `texts`, windows served from `stored`, texts embedded).

    `encode` turns a list of texts into rows of floats; it is given each text not in `stored` once."""
    import numpy as np

    def embed(wanted):
        if not wanted:
            return {}
        rows = np.asarray(encode(list(wanted.values())), dtype="float32")
        return {key: row.tobytes() for key, row in zip(wanted, rows)}

    by_key = dict(zip(keys, texts))
    fresh = embed({k: t for k, t in by_key.items() if k not in stored})
    if fresh and stored and len(next(iter(fresh.values()))) != len(next(iter(stored.values()))):
        # Another model now answers to the same name, so no stored vector is comparable.
        fresh.update(embed({k: by_key[k] for k in stored}))
        stored = {}
    vectors = {**stored, **fresh}
    return [vectors[k] for k in keys], sum(k in stored for k in keys), len(fresh)
