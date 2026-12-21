"""Codex rollout files in messy shapes, written into a temp sessions folder at test time.

Shapes: a well-formed session; a sub-agent message with a timestamp that does not parse, then a
reply to it and a new prompt; a sub-agent message with no timestamp; a compressed (.jsonl.zst)
session; a damaged file (a cut-off JSON line followed by bytes that are not UTF-8); and an
empty sessions folder. Text is invented; every session works in /Users/alex/widget.
"""
import json
from pathlib import Path
import shutil
import subprocess

GOOD = "11111111-1111-4111-8111-111111111111"
BAD_STAMP = "22222222-2222-4222-8222-222222222222"
NO_STAMP = "33333333-3333-4333-8333-333333333333"
ZST = "44444444-4444-4444-8444-444444444444"
DAMAGED = "55555555-5555-4555-8555-555555555555"

DAY = "2026/12/14"


def meta(sid, ts="2026-12-14T16:00:00.000Z"):
    return {"timestamp": ts, "type": "session_meta",
            "payload": {"id": sid, "cwd": "/Users/alex/widget", "timestamp": ts}}


def user(text, ts):
    return {"timestamp": ts, "type": "response_item",
            "payload": {"type": "message", "role": "user",
                        "content": [{"type": "input_text", "text": text}]}}


def assistant(text, ts):
    return {"timestamp": ts, "type": "response_item",
            "payload": {"type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": text}]}}


def agent(text, ts=None):
    rec = {"type": "response_item",
           "payload": {"type": "agent_message", "author": "helper",
                       "content": [{"type": "input_text", "text": text}]}}
    if ts is not None:
        rec["timestamp"] = ts
    return rec


def _write(folder, sid, records, raw_tail=b""):
    path = Path(folder) / DAY / ("rollout-2026-12-14T09-00-00-%s.jsonl" % sid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in records) + raw_tail)
    return path


def build(folder, compressed=True):
    """Write every shape into `folder`; returns {shape: path}. The compressed shape needs the
    zstd command and is left out without it."""
    t = lambda m: "2026-12-14T16:%02d:00.000Z" % m
    out = {
        "good": _write(folder, GOOD, [
            meta(GOOD), user("How do we torque the widget gearbox bolts?", t(1)),
            assistant("Torque the gearbox bolts in a star pattern to the table value.", t(2))]),
        "bad stamp": _write(folder, BAD_STAMP, [
            meta(BAD_STAMP), user("List the axle parts for the spring batch.", t(1)),
            assistant("The axle parts are the shaft, two bearings and a seal.", t(2)),
            agent("Helper note about the marmalade crate inventory.", "not-a-time"),
            assistant("Reply to the helper: the marmalade crates are counted.", t(3)),
            user("Which harness color ships with the March build?", t(4)),
            assistant("The March build ships with the periwinkle harness.", t(5))]),
        "no stamp": _write(folder, NO_STAMP, [
            meta(NO_STAMP), user("Summarize the bracket drawings.", t(1)),
            assistant("The bracket drawings show three mounting holes.", t(2)),
            agent("Helper finished the zeppelin bracket checklist.")]),
        "damaged": _write(folder, DAMAGED, [
            meta(DAMAGED), user("Check the gasket order for the widget line.", t(1)),
            assistant("The gasket order covers forty units.", t(2))],
            raw_tail=b'{"timestamp": "2026-12-14T16:03:00.000Z", "type": "response_it\n\xff\xfe\x00broken'),
    }
    zstd = shutil.which("zstd")
    if compressed and zstd:
        plain = _write(folder, ZST, [
            meta(ZST), user("What finish goes on the widget housing?", t(1)),
            assistant("The housing takes a matte saffron powder coat.", t(2))])
        subprocess.run([zstd, "-q", "--rm", str(plain)], check=True)
        out["compressed"] = Path(str(plain) + ".zst")
    return out
