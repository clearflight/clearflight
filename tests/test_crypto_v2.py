"""P1-1: credential encryption v2 (random salt) and read-only degradation tests.

- v2 format: `$encrypted$v2$<salt_b64>$<token>`, a fresh random salt per value
- compatibility: old v1 ciphertext (fixed-salt derivation / raw Fernet key) still decrypts
- degradation: writing a credential with a secret field is rejected when encryption is
  unavailable (503 crypto_unavailable)
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos  # noqa: E402

from clearflight.core import crypto  # noqa: E402
from clearflight.core.config import get_settings  # noqa: E402
from clearflight.services.credentials import CredentialService  # noqa: E402
from clearflight.services.errors import AppError  # noqa: E402

PASSPHRASE = "unit-test-passphrase"
RAW_KEY = None  # generated in setUpClass


class CryptoV2TestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        global RAW_KEY
        RAW_KEY = crypto.generate_key()

    def setUp(self):
        # Note: do not switch to the harness SETTINGS object — other test modules call
        # reload_settings() and replace the global singleton. crypto uses get_settings(),
        # so we must operate on the "current" object.
        self._settings = get_settings()
        self._orig = self._settings.secret_key
        crypto.reset_cache()

    def tearDown(self):
        get_settings().secret_key = self._orig
        crypto.reset_cache()

    def _use_passphrase(self, pp: str = PASSPHRASE):
        get_settings().secret_key = pp
        crypto.reset_cache()

    # ------------------------------------------------------------ v2 format

    def test_passphrase_encrypts_v2_with_random_salt(self):
        self._use_passphrase()
        c1 = crypto.encrypt("hello")
        c2 = crypto.encrypt("hello")
        self.assertTrue(c1.startswith(crypto.V2_PREFIX))
        # random salt: same passphrase and plaintext still give different ciphertext
        self.assertNotEqual(c1, c2)
        self.assertEqual(crypto.decrypt(c1), "hello")
        self.assertEqual(crypto.decrypt(c2), "hello")
        # key_id is the passphrase fingerprint
        self.assertTrue(crypto.key_id().startswith("p:"))
        self.assertEqual(crypto.status()["kdf"], "v2-random-salt")

    def test_v2_wrong_passphrase_fails(self):
        self._use_passphrase()
        cipher = crypto.encrypt("secret-value")
        self._use_passphrase(PASSPHRASE + "-other")
        with self.assertRaises(crypto.CredentialKeyMismatch):
            crypto.decrypt(cipher)

    def test_v2_key_id_mismatch_reported(self):
        self._use_passphrase()
        cipher = crypto.encrypt("x")
        with self.assertRaises(crypto.CredentialKeyMismatch):
            crypto.decrypt(cipher, row_key_id="p:deadbeef00")

    # ------------------------------------------------------------ v1 compatibility

    def test_v1_ciphertext_still_decrypts(self):
        """Old v1 ciphertext from fixed-salt derivation: still decrypts once a passphrase is set."""
        self._use_passphrase()
        legacy_key = crypto._derive_v1(PASSPHRASE)
        cipher = crypto.encrypt_with("old-value", legacy_key)  # v1 format
        self.assertTrue(cipher.startswith(crypto.PREFIX))
        self.assertFalse(crypto.is_v2(cipher))
        row_kid = crypto.key_id_for(legacy_key)
        self.assertEqual(crypto.decrypt(cipher, row_key_id=row_kid), "old-value")

    def test_raw_fernet_key_unchanged(self):
        """raw Fernet key source: behaves exactly like v1."""
        get_settings().secret_key = RAW_KEY
        crypto.reset_cache()
        cipher = crypto.encrypt("hello")
        self.assertTrue(cipher.startswith(crypto.PREFIX))
        self.assertFalse(crypto.is_v2(cipher))
        self.assertEqual(crypto.decrypt(cipher, row_key_id=crypto.key_id()), "hello")
        self.assertFalse(crypto.key_id().startswith("p:"))
        self.assertEqual(crypto.status()["kdf"], "v1-static-salt")

    # ------------------------------------------------------------ rekey semantics

    def test_encrypt_decrypt_with_passphrase_roundtrip(self):
        """rekey case: decrypt_with(passphrase) reads v1/v2, encrypt_with(passphrase) produces v2."""
        v1 = crypto.encrypt_with("v", crypto._derive_v1(PASSPHRASE))
        v2 = crypto.encrypt_with("v", PASSPHRASE)
        self.assertFalse(crypto.is_v2(v1))
        self.assertTrue(crypto.is_v2(v2))
        self.assertEqual(crypto.decrypt_with(v1, PASSPHRASE), "v")
        self.assertEqual(crypto.decrypt_with(v2, PASSPHRASE), "v")
        # a Fernet key cannot decrypt v2 (it needs the KDF from the passphrase)
        with self.assertRaises(crypto.CredentialCryptoError):
            crypto.decrypt_with(v2, RAW_KEY)

    # ------------------------------------------------------------ read-only degradation

    def test_write_rejected_when_crypto_unavailable(self):
        """P1-1 core: plain mode rejects writing a credential that has a secret field."""
        svc = CredentialService(repos=repos(), settings=SETTINGS,
                                application_id="default")
        svc.ensure_seeded()
        with mock.patch.object(crypto, "mode", return_value="plain"), \
                mock.patch.object(crypto, "reason", return_value="cryptography unavailable"):
            with self.assertRaises(AppError) as ctx:
                svc.create("should-fail", "api",
                           {"api_url": "https://x", "api_token": "tok",
                            "header_name": "Authorization"})
        self.assertEqual(ctx.exception.code, "crypto_unavailable")
        self.assertEqual(ctx.exception.status, 503)

    def test_status_exposes_writable(self):
        info = crypto.status()
        self.assertIn("writable", info)
        self.assertIn("kdf", info)


if __name__ == "__main__":
    unittest.main(verbosity=2)
