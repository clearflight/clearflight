"""The browser session is a cookie, not a header (2.2.0).

Why these tests exist: the token used to sit in localStorage and travel in `Authorization`
(plus `?session=` for SSE/downloads). That handed any XSS bug a ready-to-exfiltrate credential
and put the token into URL logs. The cookie is HttpOnly, so page scripts cannot read it, and the
only attack it re-opens is CSRF -- which is exactly what the second half of this module asserts.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from clearflight.api.app import create_app  # noqa: E402

PASSWORD = "CookieHorse9"
CSRF = {"X-ClearFlight-CSRF": "1"}


class TestSessionCookie(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(SETTINGS)
        ctx = TestClient(cls.app)
        ctx.__enter__()
        cls.addClassCleanup(ctx.__exit__, None, None, None)
        r = ctx.post("/api/v1/auth/register",
                     headers={"X-ClearFlight-Return-Token": "1"},
                     json={"username": "cookie-user", "password": PASSWORD})
        assert r.status_code in (201, 409), r.text
        cls.token = r.json()["token"] if r.status_code == 201 else ""

    def _browser(self) -> TestClient:
        """A client with its own cookie jar, standing in for one browser."""
        client = TestClient(self.app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        r = client.post("/api/v1/auth/login",
                        headers={"X-ClearFlight-Return-Token": "1"},
                        json={"username": "cookie-user", "password": PASSWORD})
        self.assertEqual(r.status_code, 200, r.text)
        self.token = r.json()["token"]
        return client

    def test_login_sets_an_httponly_lax_cookie(self):
        client = TestClient(self.app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        r = client.post("/api/v1/auth/login",
                        headers={"X-ClearFlight-Return-Token": "1"},
                        json={"username": "cookie-user", "password": PASSWORD})
        cookie = r.headers.get("set-cookie", "")
        lowered = cookie.lower()
        self.assertIn("clearflight_session=", cookie)
        self.assertIn("httponly", lowered)
        self.assertIn("samesite=lax", lowered)
        self.assertIn("path=/", lowered)

    def test_the_cookie_alone_authenticates(self):
        me = self._browser().get("/api/v1/auth/me")
        self.assertEqual(me.status_code, 200, me.text)
        self.assertEqual(me.json()["username"], "cookie-user")

    def test_a_write_without_the_csrf_header_is_refused(self):
        r = self._browser().post("/api/v1/workflows/validate", json={"path": ""})
        self.assertEqual(r.status_code, 403, r.text)
        self.assertEqual(r.json()["error"]["code"], "csrf_required")

    def test_a_write_with_the_csrf_header_passes(self):
        r = self._browser().post("/api/v1/workflows/validate", headers=CSRF,
                                 json={"path": ""})
        self.assertNotEqual(r.status_code, 403, r.text)

    def test_logout_clears_the_cookie_and_the_session(self):
        client = self._browser()
        out = client.post("/api/v1/auth/logout", headers=CSRF)
        self.assertEqual(out.status_code, 200, out.text)
        self.assertIn("clearflight_session=", out.headers.get("set-cookie", ""))
        self.assertIn("Max-Age=0", out.headers.get("set-cookie", ""))
        self.assertEqual(client.get("/api/v1/auth/me").status_code, 401)

    def test_the_token_is_no_longer_accepted_in_the_url(self):
        client = TestClient(self.app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        token = self.token or self._browser().token
        r = client.get(f"/api/v1/auth/me?session={token}")
        self.assertEqual(r.status_code, 401,
                         "?session= must be gone: tokens in URLs end up in logs")


if __name__ == "__main__":
    unittest.main()
