"""2.9.3 review 🔴1: an unreadable user table must not become "there are no users".

The zero-config anonymous administrator exists for a genuinely empty database
(local / POC installs). The old code caught every exception from `has_users()` and
returned that same principal, so a locked database, an I/O error or a driver fault
handed cross-tenant admin access to any unauthenticated caller.

Three answers must stay distinguishable:

    table empty      -> anonymous admin (zero-config install)
    table has users  -> 401
    table unreadable -> 503, and no Principal at all
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from clearflight.api.app import IdentityUnavailable, create_app  # noqa: E402
from clearflight.services.users import UserService  # noqa: E402

#: Not AUTH_EXEMPT, and needing identity: whatever happens here reflects the middleware.
PROBE = "/api/v1/applications"


class IdentityFailureIsClosed(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def setUp(self):
        # The zero-config branch is only reachable without an operator token
        self._saved = SETTINGS.auth_token
        SETTINGS.auth_token = ""
        self.addCleanup(setattr, SETTINGS, "auth_token", self._saved)

    def _probe(self):
        return self.client.get(PROBE)

    # ---------------------------------------------------------------- unreadable

    def test_unreadable_user_table_returns_503(self):
        with mock.patch.object(UserService, "has_users",
                               side_effect=RuntimeError("database is locked")):
            r = self._probe()
        self.assertEqual(r.status_code, 503, r.text)
        self.assertEqual(r.json()["error"]["code"], "identity_unavailable")

    def test_unreadable_user_table_grants_nothing(self):
        """The response must not look like a successful admin request."""
        with mock.patch.object(UserService, "has_users",
                               side_effect=RuntimeError("database is locked")):
            r = self._probe()
        # No Principal was produced: the envelope carries no resource data at all
        self.assertEqual(r.json()["error"]["details"], {})
        self.assertNotIn("items", r.text)

    def test_resolve_identity_raises_rather_than_returning_a_principal(self):
        """Unit level: the exception is the contract, not an anonymous Principal."""
        from clearflight.api.app import RequestContextMiddleware

        with mock.patch.object(UserService, "has_users", side_effect=RuntimeError("boom")):
            with self.assertRaises(IdentityUnavailable):
                RequestContextMiddleware._resolve_identity(self._middleware(), None)

    def _middleware(self):
        """A throwaway middleware instance: _resolve_identity only reads self.settings."""

        class _Stub:
            settings = SETTINGS

        return _Stub()

    # ---------------------------------------------------------------- legit paths

    def test_empty_table_still_gets_the_anonymous_admin(self):
        """Regression guard: this is the feature the fix must not remove."""
        with mock.patch.object(UserService, "has_users", return_value=False):
            r = self._probe()
        self.assertEqual(r.status_code, 200, r.text)

    def test_installed_deployment_still_gets_401(self):
        with mock.patch.object(UserService, "has_users", return_value=True):
            r = self._probe()
        self.assertEqual(r.status_code, 401, r.text)
        self.assertEqual(r.json()["error"]["code"], "unauthorized")


if __name__ == "__main__":
    unittest.main()
