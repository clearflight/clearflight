"""Concurrent key/token loading (N-04).

`_load_key` and `_load_token_key` must be idempotent under concurrent first use: every
thread converges on one key, the key file is created exactly once, and no caller overwrites
another's write.
"""
from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from clearflight.core import client_token
from clearflight.core import crypto
from clearflight.core.config import get_settings


def _run_threads(n: int, fn) -> list:
    out: list = []
    lock = threading.Lock()

    def worker():
        result = fn()
        with lock:
            out.append(result)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


class CryptoKeyConcurrencyTest(unittest.TestCase):
    def setUp(self):
        # A prior test in the full suite may already have resolved a key; clear it so
        # this test exercises the genuine "first use" generate-and-persist path.
        crypto._KEY_CACHE.clear()
        crypto._CACHE.clear()

    def tearDown(self):
        crypto._KEY_CACHE.clear()
        crypto._CACHE.clear()

    def test_concurrent_first_load_generates_one_key(self):
        settings = get_settings()
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "secret.key"
            with mock.patch.object(settings, "secret_key", ""), \
                    mock.patch.object(type(settings), "secret_key_path", new=path):
                keys = _run_threads(8, lambda: crypto._load_key(settings)["key"])
            self.assertEqual(len(set(keys)), 1, "all threads must agree on one key")
            self.assertTrue(path.exists())
            self.assertEqual(crypto._read_key_file(path), keys[0])
            self.assertEqual(crypto._load_key(settings)["source"], "generated")


class TokenKeyConcurrencyTest(unittest.TestCase):
    def setUp(self):
        # Same as above: a prior test may have populated the token-key cache, which
        # would skip the generate-and-persist branch we want to exercise.
        client_token.reset_token_key_cache()

    def tearDown(self):
        client_token.reset_token_key_cache()

    def test_concurrent_first_load_generates_one_token_key(self):
        settings = get_settings()
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "client_token.key"
            with mock.patch.object(settings, "client_token_key", ""), \
                    mock.patch.object(type(settings), "client_token_key_path", new=path):
                keys = _run_threads(8, client_token._load_token_key)
            self.assertEqual(len(set(keys)), 1, "all threads must agree on one token key")
            self.assertTrue(path.exists())
            self.assertEqual(path.read_text(encoding="utf-8").strip(), keys[0])


if __name__ == "__main__":
    unittest.main()
