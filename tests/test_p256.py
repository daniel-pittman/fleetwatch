"""Fixed P-256 vector generated once with CryptoKit's software signing key d=7."""
import unittest

from fleetwatch import p256

PUBLIC = bytes.fromhex(
    "8e533b6fa0bf7b4625bb30667c01fb607ef9f8b8a80fef5b300628703187b2a"
    "373eb1dbde03318366d069f83a6f5900053c73633cb041b21c55e1a86c1f400b4")
SIGNATURE = bytes.fromhex(
    "3044022076146b3f789c9bbb9b4f13bdcd3afaf126583d74abbc686910e63b5b4692956e"
    "022061c076721f33d739e2b2bd4e08cd7fb932e3623daf9606370799e28ed4b3dc7e")


class P256Tests(unittest.TestCase):
    def test_reference_vector(self):
        self.assertTrue(p256.verify(PUBLIC, b"fleetwatch vector", SIGNATURE))

    def test_invalid_message_and_key(self):
        self.assertFalse(p256.verify(PUBLIC, b"fleetwatch Vector", SIGNATURE))
        self.assertFalse(p256.verify(bytes(64), b"fleetwatch vector", SIGNATURE))

    def test_bad_der(self):
        for signature in (b"", b"\x30\x00", SIGNATURE[:-1],
                          SIGNATURE.replace(b"\x02\x20", b"\x02\x21", 1)):
            with self.subTest(signature=signature.hex()):
                self.assertFalse(p256.verify(PUBLIC, b"fleetwatch vector", signature))
