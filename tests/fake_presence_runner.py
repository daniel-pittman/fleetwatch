"""Software presence responses without launching a helper process."""

import hashlib
import json
import os
import subprocess

from fleetwatch import p256


def run(argv, **_kwargs):
    code = int(os.environ.get("FW_FAKE_EXIT", "0"))
    if argv[1] == "can-evaluate" or code:
        return subprocess.CompletedProcess(argv, code, "", "")
    message = bytes.fromhex(argv[argv.index("--challenge") + 1])
    assert len(bytes.fromhex(json.loads(message)[1])) == 32
    k = int.from_bytes(hashlib.sha256(b"test nonce" + message).digest(), "big") % p256.N or 1
    r = p256._mul(k, p256.G)[0] % p256.N
    z = int.from_bytes(hashlib.sha256(message).digest(), "big")
    s = (pow(k, -1, p256.N) * (z + r * 7)) % p256.N

    def integer(n):
        raw = n.to_bytes((n.bit_length() + 7) // 8 or 1, "big")
        return b"\x02" + bytes([len(raw) + bool(raw[0] & 128)]) + (b"\0" if raw[0] & 128 else b"") + raw

    body = integer(r) + integer(s)
    signature = b"\x30" + bytes([len(body)]) + body
    if os.environ.get("FW_FAKE_BAD"):
        signature = b"bad"
    return subprocess.CompletedProcess(argv, 0, signature.hex() + "\n", "")
