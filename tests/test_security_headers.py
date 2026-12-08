"""Security response headers (N-05).

HSTS must be present over https and absent over http (so a local HTTP deployment is not
locked out of itself); COOP/CORP/Permissions-Policy go on every response.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from clearflight.api.app import create_app  # noqa: E402


class SecurityHeadersTest(unittest.TestCase):
    def _client(self, base_url=None) -> TestClient:
        kwargs = {"base_url": base_url} if base_url else {}
        client = TestClient(create_app(SETTINGS), **kwargs)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        return client

    def test_baseline_headers_over_http(self):
        client = self._client()
        r = client.get("/api/v1/ping")
        self.assertEqual(r.headers.get("cross-origin-opener-policy"), "same-origin")
        self.assertEqual(r.headers.get("cross-origin-resource-policy"), "same-origin")
        self.assertIn("camera=()", r.headers.get("permissions-policy", ""))
        # No HSTS on plain HTTP: it would make a local deployment refuse HTTP forever.
        self.assertNotIn("strict-transport-security", r.headers)

    def test_hsts_only_over_https(self):
        client = self._client(base_url="https://testserver")
        r = client.get("/api/v1/ping")
        self.assertIn("strict-transport-security", r.headers)
        self.assertIn("max-age=31536000", r.headers["strict-transport-security"])


if __name__ == "__main__":
    unittest.main()
