"""Verify DER encoded ECDSA signatures over SHA-256 on NIST P-256.

The public key is the 64-byte x||y raw point from CryptoKit. This is
verification only; the private key remains in the Secure Enclave.
"""
import hashlib

P = 0xffffffff00000001000000000000000000000000ffffffffffffffffffffffff
N = 0xffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551
G = (0x6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296,
     0x4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5)


def _add(a, b):
    if a is None:
        return b
    if b is None:
        return a
    if a[0] == b[0] and (a[1] + b[1]) % P == 0:
        return None
    if a == b:
        slope = (3 * a[0] * a[0] - 3) * pow(2 * a[1], -1, P) % P
    else:
        slope = (b[1] - a[1]) * pow((b[0] - a[0]) % P, -1, P) % P
    x = (slope * slope - a[0] - b[0]) % P
    return x, (slope * (a[0] - x) - a[1]) % P


def _mul(k, point):
    answer = None
    while k:
        if k & 1:
            answer = _add(answer, point)
        point = _add(point, point)
        k >>= 1
    return answer


def _integer(data, offset):
    if offset + 2 > len(data) or data[offset] != 2:
        raise ValueError("bad DER integer")
    size = data[offset + 1]
    end = offset + 2 + size
    if size == 0 or end > len(data):
        raise ValueError("bad DER length")
    raw = data[offset + 2:end]
    if raw[0] & 0x80 or (size > 1 and raw[0] == 0 and not raw[1] & 0x80):
        raise ValueError("nonminimal DER integer")
    return int.from_bytes(raw, "big"), end


def verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Return false for invalid keys, signatures, or malformed DER; never raise."""
    try:
        if len(public_key) != 64:
            return False
        x = int.from_bytes(public_key[:32], "big")
        y = int.from_bytes(public_key[32:], "big")
        if x >= P or y >= P or (y * y - x * x * x + 3 * x -
                                0x5ac635d8aa3a93e7b3ebbd55769886bc651d06b0cc53b0f63bce3c3e27d2604b) % P:
            return False
        if len(signature) < 8 or len(signature) > 72 or signature[0] != 0x30 \
                or signature[1] != len(signature) - 2:
            return False
        r, offset = _integer(signature, 2)
        s, offset = _integer(signature, offset)
        if offset != len(signature) or not (1 <= r < N and 1 <= s < N):
            return False
        z = int.from_bytes(hashlib.sha256(message).digest(), "big")
        inverse = pow(s, -1, N)
        point = _add(_mul(z * inverse % N, G), _mul(r * inverse % N, (x, y)))
        return point is not None and point[0] % N == r
    except (ValueError, TypeError, IndexError, ZeroDivisionError):
        return False
