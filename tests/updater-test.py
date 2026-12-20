"""worker 自动更新（签名清单/防回滚）单元测试。"""
import base64
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "worker"))

import updater  # noqa: E402

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from cryptography.hazmat.primitives.serialization import (  # noqa: E402
    Encoding, PublicFormat, PrivateFormat)


class TestVersionCompare(unittest.TestCase):
    def test_tuple_ordering(self):
        self.assertGreater(updater._ver_tuple("2026.12.20-4"), updater._ver_tuple("2026.12.20-3"))
        self.assertGreater(updater._ver_tuple("2026.12.21-1"), updater._ver_tuple("2026.12.20-9"))
        self.assertEqual(updater._ver_tuple("2026.12.20-4"), updater._ver_tuple("2026.12.20-4"))

    def test_downgrade_blocked_by_compare(self):
        # 防回滚：清单版本不高于当前版本时 maybe_update 直接返回 False（不下载）
        self.assertFalse(updater._ver_tuple("2026.12.20-2") > updater._ver_tuple("2026.12.20-3"))


class TestSignature(unittest.TestCase):
    def _key(self):
        priv = Ed25519PrivateKey.generate()
        pub_pem = priv.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
        return priv, pub_pem

    def test_valid_signature_passes(self):
        priv, pub_pem = self._key()
        data = b'{"version":"2026.12.20-4"}'
        sig = base64.b64encode(priv.sign(data)).decode()
        with tempfile.NamedTemporaryFile("wb", suffix=".pem", delete=False) as fh:
            fh.write(pub_pem)
            path = fh.name
        try:
            updater._verify_signature(data, sig, path)
        finally:
            os.unlink(path)

    def test_tampered_manifest_rejected(self):
        priv, pub_pem = self._key()
        data = b'{"version":"2026.12.20-4"}'
        sig = base64.b64encode(priv.sign(data)).decode()
        with tempfile.NamedTemporaryFile("wb", suffix=".pem", delete=False) as fh:
            fh.write(pub_pem)
            path = fh.name
        try:
            with self.assertRaises(Exception):
                updater._verify_signature(b'{"version":"9999.1.1"}', sig, path)
        finally:
            os.unlink(path)

    def test_other_key_rejected(self):
        priv, _pub = self._key()
        _priv2, other_pub = self._key()
        data = b"hello"
        sig = base64.b64encode(priv.sign(data)).decode()
        with tempfile.NamedTemporaryFile("wb", suffix=".pem", delete=False) as fh:
            fh.write(other_pub)
            path = fh.name
        try:
            with self.assertRaises(Exception):
                updater._verify_signature(data, sig, path)
        finally:
            os.unlink(path)


class TestCurrentJson(unittest.TestCase):
    def test_state_roundtrip(self):
        old_here = updater.HERE
        with tempfile.TemporaryDirectory() as d:
            updater.HERE = os.path.join(d, "worker")
            os.makedirs(updater.HERE)
            try:
                st = {"current": "2026.12.20-4", "previous": "2026.12.20-3", "good": "2026.12.20-4"}
                updater._write_state(st)
                got = updater._read_state()
                self.assertEqual(got, st)
            finally:
                updater.HERE = old_here


if __name__ == "__main__":
    unittest.main(verbosity=2)
