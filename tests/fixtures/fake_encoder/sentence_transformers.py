"""A stand-in for sentence-transformers: importable from this folder, with no model to load.

A text's vector is the unit sum of one fixed pseudo-random vector per word, so equal texts get equal
vectors and texts that share words score alike. Environment variables steer it:

FAKE_ENCODER_LOG         file that gets one JSON line per encode call: the texts, and this process's ID
FAKE_ENCODER_DIM         vector length (default 16)
FAKE_ENCODER_DELAY       seconds each encode call takes
FAKE_ENCODER_HANG_AFTER  encode calls after which the next one never returns; 0 hangs while loading
"""
import hashlib
import json
import os
import time

import numpy as np


def _word(word, dim):
    seed = int.from_bytes(hashlib.sha256(word.encode()).digest()[:8], "big")
    return np.random.default_rng(seed).normal(size=dim)


def _log(texts):
    if os.environ.get("FAKE_ENCODER_LOG"):
        with open(os.environ["FAKE_ENCODER_LOG"], "a") as fh:
            fh.write(json.dumps({"pid": os.getpid(), "texts": texts}) + "\n")


def _hang():
    while True:         # alive and printing, embedding nothing
        print("still here", flush=True)
        time.sleep(0.1)


class SentenceTransformer:
    def __init__(self, name):
        self.calls = 0
        self.hang_after = int(os.environ.get("FAKE_ENCODER_HANG_AFTER", -1))
        if self.hang_after == 0:
            _log([])
            _hang()

    def encode(self, texts, batch_size=64, show_progress_bar=False, normalize_embeddings=True):
        _log(list(texts))
        if self.calls == self.hang_after:
            _hang()
        self.calls += 1
        time.sleep(float(os.environ.get("FAKE_ENCODER_DELAY", 0)))
        dim = int(os.environ.get("FAKE_ENCODER_DIM", 16))
        rows = [np.sum([_word(w, dim) for w in t.lower().split()] or [_word("", dim)], axis=0) for t in texts]
        return np.array([r / np.linalg.norm(r) for r in rows], dtype="float32")
