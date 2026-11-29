"""P0-1 tenant auth binding: application access key (X-Application-Secret) boundary tests.

Model:
- admin: once CLEARFLIGHT_AUTH_TOKEN is configured, requests carrying the admin token may access any
  tenant.
- tenant secret: applications.secret is not empty -> accessing that tenant's resources
  requires a matching X-Application-Secret header (or ?application_secret= as a query
  fallback).
- an application without a secret (including default) stays open, for backwards
  compatibility.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS  # noqa: E402

from clearflight.api.app import create_app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

APP_A = "333333333333333"   # has a secret
APP_B = "444444444444444"   # has a secret
APP_C = "555555555555555"   # no secret
SECRET_A = "s3cret-alpha"
SECRET_B = "s3cret-beta"
ADMIN_TOKEN = "admintok-p01"


class TenantAuthTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()
        # register three applications (the default context has no secret)
        for app_id, name, secret in (
            (APP_A, "tenant-alpha", SECRET_A),
            (APP_B, "tenant-beta", SECRET_B),
            (APP_C, "tenant-gamma", ""),
        ):
            r = cls.client.post("/api/v1/applications",
                                json={"id": app_id, "name": name, "secret": secret})
            assert r.status_code in (201, 409), r.text  # 409: tolerated on repeated test runs

    @classmethod
    def tearDownClass(cls):
        try:
            cls.client.__exit__(None, None, None)
        finally:
            SETTINGS.auth_token = ""

    # ------------------------------------------------------------ basic boundaries

    def test_unknown_application_rejected(self):
        r = self.client.get("/api/v1/credentials",
                            headers={"X-Application-ID": "999999999999999"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()["error"]["code"], "tenant_unknown")

    def test_secret_required(self):
        r = self.client.get("/api/v1/credentials",
                            headers={"X-Application-ID": APP_A})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()["error"]["code"], "tenant_forbidden")

    def test_wrong_secret_rejected(self):
        r = self.client.get("/api/v1/credentials",
                            headers={"X-Application-ID": APP_A,
                                     "X-Application-Secret": "wrong"})
        self.assertEqual(r.status_code, 403)

    def test_correct_secret_allowed(self):
        r = self.client.get("/api/v1/credentials",
                            headers={"X-Application-ID": APP_A,
                                     "X-Application-Secret": SECRET_A})
        self.assertEqual(r.status_code, 200)

    def test_cross_tenant_secret_rejected(self):
        """A's secret must not grant access to B."""
        r = self.client.get("/api/v1/credentials",
                            headers={"X-Application-ID": APP_B,
                                     "X-Application-Secret": SECRET_A})
        self.assertEqual(r.status_code, 403)

    def test_query_secret_fallback(self):
        """SSE / download cases: the secret can go through the ?application_secret= query."""
        r = self.client.get(f"/api/v1/credentials?application_id={APP_A}"
                            f"&application_secret={SECRET_A}")
        self.assertEqual(r.status_code, 200)

    # ------------------------------------------------------------ compatibility regressions

    def test_no_secret_application_open(self):
        r = self.client.get("/api/v1/credentials",
                            headers={"X-Application-ID": APP_C})
        self.assertEqual(r.status_code, 200)

    def test_default_application_open(self):
        r = self.client.get("/api/v1/credentials")
        self.assertEqual(r.status_code, 200)

    def test_health_exempt(self):
        r = self.client.get("/api/v1/system/health",
                            headers={"X-Application-ID": APP_A})
        self.assertEqual(r.status_code, 200)

    # ------------------------------------------------------------ response redaction

    def test_application_out_never_leaks_secret(self):
        r = self.client.get("/api/v1/applications")
        self.assertEqual(r.status_code, 200)
        for item in r.json():
            self.assertNotIn("secret", item)
            self.assertIn("has_secret", item)
        by_id = {x["id"]: x for x in r.json()}
        self.assertTrue(by_id[APP_A]["has_secret"])
        self.assertFalse(by_id[APP_C]["has_secret"])

    # ------------------------------------------------------------ secret rotation

    def test_rotate_requires_self_context(self):
        """The default context (no secret) cannot change A's secret."""
        r = self.client.post(f"/api/v1/applications/{APP_A}/secret",
                             json={"secret": "hijack"})
        self.assertEqual(r.status_code, 403)
        # A's secret was not tampered with
        r = self.client.get("/api/v1/credentials",
                            headers={"X-Application-ID": APP_A,
                                     "X-Application-Secret": SECRET_A})
        self.assertEqual(r.status_code, 200)

    def test_rotate_with_current_secret(self):
        new_secret = "rotated-once"
        r = self.client.post(f"/api/v1/applications/{APP_B}/secret",
                             json={"secret": new_secret},
                             headers={"X-Application-ID": APP_B,
                                      "X-Application-Secret": SECRET_B})
        self.assertEqual(r.status_code, 200)
        # the old secret stops working, the new one takes effect
        r = self.client.get("/api/v1/credentials",
                            headers={"X-Application-ID": APP_B,
                                     "X-Application-Secret": SECRET_B})
        self.assertEqual(r.status_code, 403)
        r = self.client.get("/api/v1/credentials",
                            headers={"X-Application-ID": APP_B,
                                     "X-Application-Secret": new_secret})
        self.assertEqual(r.status_code, 200)
        # restore it so other cases are not affected
        r = self.client.post(f"/api/v1/applications/{APP_B}/secret",
                             json={"secret": SECRET_B},
                             headers={"X-Application-ID": APP_B,
                                      "X-Application-Secret": new_secret})
        self.assertEqual(r.status_code, 200)

    # ------------------------------------------------------------ admin

    def test_admin_token_bypasses_tenant_secret(self):
        SETTINGS.auth_token = ADMIN_TOKEN
        try:
            # no Bearer -> 401 (an admin token is configured)
            r = self.client.get("/api/v1/credentials",
                                headers={"X-Application-ID": APP_A,
                                         "X-Application-Secret": SECRET_A})
            self.assertEqual(r.status_code, 401)
            # admin Bearer -> no secret needed for any tenant
            r = self.client.get("/api/v1/credentials",
                                headers={"X-Application-ID": APP_A,
                                         "Authorization": f"Bearer {ADMIN_TOKEN}"})
            self.assertEqual(r.status_code, 200)
            # admin can rotate any application secret
            r = self.client.post(f"/api/v1/applications/{APP_A}/secret",
                                 json={"secret": SECRET_A},
                                 headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
            self.assertEqual(r.status_code, 200)
        finally:
            SETTINGS.auth_token = ""


if __name__ == "__main__":
    unittest.main(verbosity=2)
