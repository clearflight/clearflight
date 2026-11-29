"""Regression tests for the 3.3.0 black-box round (2026-11-15).

The QA suite found three platform-surface defects; this file is the retest, and it speaks
HTTP only, like the report it answers.

- **DEF-008**: `GET /system/info` answered any signed-in developer with the pool DSN
  (password included), row counts, PID, platform and the encryption key id.
- **DEF-009**: `/system/metrics`, `/system/cleanup/status` and `/system/events/stats`
  were open to every developer.
- **DEF-010**: CSP `frame-ancestors 'self' *` -- the wildcard cancels `'self'`
  (already fixed in 2.3.0; pinned here because the report still lists it).

DEF-008 had two halves: the endpoint returned the inventory at all, and `redact_url()` could
not redact a libpq keyword DSN (`user=... password=...`), so even the "redacted" pool url
carried the real password.
"""
from __future__ import annotations

import dataclasses
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from clearflight.api.app import create_app  # noqa: E402
from clearflight.core.db import redact_url  # noqa: E402

PASSWORD = "QaRetest9x"

_SHARED = {}


def _clear_users() -> None:
    r = repos()
    for u in r.users.list():
        r.users.delete(u["id"])


def _shared():
    """One app and two identities for the whole module (shared database)."""
    if _SHARED:
        return _SHARED
    _clear_users()
    app = create_app(SETTINGS)
    client = TestClient(app)
    client.__enter__()

    def register(username: str):
        r = client.post("/api/v1/auth/register",
                        headers={"X-ClearFlight-Return-Token": "1"},
                        json={"username": username, "password": PASSWORD})
        assert r.status_code == 201, r.text
        return r.json()["token"]

    admin = register("qa330-admin")       # first account -> system administrator
    plain = register("qa330-plain")       # developer in the default application
    _SHARED.update(app=app, client=client, admin=admin, plain=plain)
    return _SHARED


def tearDownModule() -> None:
    """Leave the database as found: other modules assume an empty users table."""
    _clear_users()


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        shared = _shared()
        cls.app = shared["app"]
        cls.client = shared["client"]
        cls.admin_token = shared["admin"]
        cls.plain_token = shared["plain"]

    def admin(self, **extra) -> dict:
        return {"Authorization": f"Bearer {self.admin_token}", **extra}

    def developer(self, **extra) -> dict:
        return {"Authorization": f"Bearer {self.plain_token}", **extra}


class TestDef008SystemInfo(_Base):
    """The operations inventory is administrator-only, and the DSN is masked in every form.

    DEF-008's first fix trimmed `/system/info` inside an `if`, which only covered the fields
    someone remembered to list. The endpoint is now a handshake with one shape for every
    caller, and the inventory moved to `/system/inventory` behind `require_system_admin`, so
    the boundary is a URL rather than a filter. Both halves are pinned here.
    """

    OPS_ENDPOINTS = ("/api/v1/system/metrics",
                     "/api/v1/system/cleanup/status",
                     "/api/v1/system/events/stats")

    def test_a_developer_sees_no_inventory(self):
        body = self.client.get("/api/v1/system/info", headers=self.developer()).json()

        self.assertNotIn("pid", body["service"])
        self.assertNotIn("platform", body["service"])
        self.assertNotIn("python", body["service"])
        # row counts are business data; schema version is not ( /system/health serves it too)
        self.assertEqual({}, body["database"].get("counts") or {})
        self.assertNotIn("pool", body["database"])
        # key_id is a hash of the passphrase -> an offline cracking oracle
        self.assertNotIn("key_id", body["credentials"])
        self.assertNotIn("key_source", body["credentials"])
        # the backend half used to be forgotten: ansible version and the module list went out
        self.assertNotIn("local_modules", body["backend"])
        self.assertNotIn("ansible_version", body["backend"])

    def test_a_developer_still_gets_what_a_failing_run_needs(self):
        body = self.client.get("/api/v1/system/info", headers=self.developer()).json()
        self.assertTrue(body["service"]["version"])
        self.assertTrue(body["backend"]["effective"])
        self.assertIn("schema_version", body["database"])
        # "can I save a credential here" stays answerable
        self.assertIn("enabled", body["credentials"])

    def test_the_handshake_does_not_depend_on_who_asks(self):
        """The invariant that keeps the next field from leaking: one shape, no branch.

        If a role check ever comes back to `/system/info`, this test fails even when the
        extra field is harmless -- because the *shape* is the thing being asserted.
        """
        as_dev = self.client.get("/api/v1/system/info", headers=self.developer())
        as_admin = self.client.get("/api/v1/system/info", headers=self.admin())
        self.assertEqual(200, as_dev.status_code)
        self.assertEqual(200, as_admin.status_code)
        self.assertEqual(as_dev.json(), as_admin.json())

    def test_the_inventory_is_administrator_only(self):
        self.assertEqual(403, self.client.get("/api/v1/system/inventory",
                                              headers=self.developer()).status_code)
        body = self.client.get("/api/v1/system/inventory", headers=self.admin()).json()
        self.assertIn("pid", body["service"])
        self.assertIn("pool", body["database"])
        self.assertIn("counts", body["database"])
        self.assertIn("key_id", body["credentials"])
        self.assertIn("local_modules", body["backend"])

    def test_no_response_carries_the_database_password(self):
        """Every endpoint either identity can reach: the secret never appears, in either DSN shape."""
        secret = _dsn_password(SETTINGS.db_url)
        if not secret:
            self.skipTest("the harness DSN has no password to leak")
        leaks = (f"password={secret}", f":{secret}@", f"password='{secret}'",
                 f'password="{secret}"')
        for path, headers in (("/api/v1/system/info", self.developer()),
                              ("/api/v1/system/info", self.admin()),
                              ("/api/v1/system/inventory", self.admin())):
            body = self.client.get(path, headers=headers).text
            for leak in leaks:
                self.assertNotIn(leak, body, f"{path} leaked the password")
        # and the administrator who *is* shown the DSN sees it masked
        pool = self.client.get("/api/v1/system/inventory",
                               headers=self.admin()).json()["database"]["pool"]
        self.assertIn("***", pool["url"])

    def test_the_three_operations_endpoints_are_administrator_only(self):
        for path in self.OPS_ENDPOINTS:
            with self.subTest(path=path):
                self.assertEqual(403, self.client.get(path, headers=self.developer()).status_code)
                self.assertEqual(200, self.client.get(path, headers=self.admin()).status_code)


class TestDef008Redaction(unittest.TestCase):
    """`redact_url` must handle the shape the pool actually keeps."""

    def test_keyword_dsn(self):
        self.assertEqual(
            "user=clearflight password=*** dbname=cf host=h port=5432",
            redact_url("user=clearflight password=s3cret dbname=cf host=h port=5432"))

    def test_url_dsn(self):
        self.assertEqual("postgresql://u:***@h:5432/db",
                         redact_url("postgresql://u:s3cret@h:5432/db"))

    def test_a_quoted_value_with_spaces(self):
        self.assertEqual("user=u password=*** dbname=d",
                         redact_url("user=u password='p a s s' dbname=d"))

    def test_an_empty_password_does_not_swallow_the_next_key(self):
        self.assertEqual("user=u password=*** dbname=d",
                         redact_url("user=u password= dbname=d"))

    def test_a_password_at_the_end(self):
        self.assertEqual("host=h password=***", redact_url("host=h password=p"))

    def test_redaction_is_idempotent(self):
        once = redact_url("user=u password=p dbname=d")
        self.assertEqual(once, redact_url(once))

    def test_a_dsn_without_a_password_is_untouched(self):
        self.assertEqual("user=u dbname=d", redact_url("user=u dbname=d"))
        self.assertEqual("postgresql://h/db", redact_url("postgresql://h/db"))


class TestDef010FrameAncestors(_Base):
    """A wildcard in the configuration must never reach the wire, whatever the config says."""

    def test_a_wildcard_is_reduced_and_the_header_stays_strict(self):
        wild = dataclasses.replace(SETTINGS, frame_ancestors="'self' *")
        app = create_app(wild)
        client = TestClient(app)
        with client:
            csp = client.get("/api/v1/ping").headers.get("content-security-policy") or ""
        self.assertIn("frame-ancestors 'self'", csp)
        self.assertNotIn("frame-ancestors 'self' *", csp)
        self.assertNotIn(" *", csp.split("frame-ancestors")[-1].split(";")[0])


def _dsn_password(dsn: str) -> str:
    """The password inside the configured DSN, whichever shape it has."""
    text = str(dsn or "")
    if "://" in text:
        from urllib.parse import urlsplit
        return urlsplit(text).password or ""
    for token in text.split():
        if token.startswith("password="):
            return token.split("=", 1)[1].strip("'\"")
    return ""
