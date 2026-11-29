"""Regression tests for the 2.15.0 black-box report (2026-11-05).

Three defects, three contracts:

- **BB-215-01** a client token must work on *both* accepted channels, the OpenAPI document
  must say which channels exist, and a 401 must tell the caller which one it used. The
  original report could not tell "feature not wired" from "gateway ate the header".
- **BB-215-02** a write addressed by path (`/applications/{id}/…`) is audited against that
  application, not against whatever `X-Application-ID` happened to be missing.
- **BB-215-03** an id that cannot exist is 404 `not_found`, not 400 `bad_request`, and the
  message names the resource (`release`, not `run_id`).
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from clearflight.api import deps as api_deps  # noqa: E402
from clearflight.api.app import create_app  # noqa: E402

PASSWORD = "CorrectHorse9"
APP_ID = "215215215215215"


def _clear_users() -> None:
    r = repos()
    for u in r.users.list():
        r.users.delete(u["id"])


class TestBlackbox215(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _clear_users()
        api_deps._LOGIN_LIMITER.reset()
        api_deps._LOGIN_USER_LIMITER.reset()
        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()
        r = cls.client.post("/api/v1/auth/register",
                            headers={"X-ClearFlight-Return-Token": "1"},
                            json={"username": "bb-admin", "password": PASSWORD})
        assert r.status_code == 201, r.text
        cls.admin = {"Authorization": f"Bearer {r.json()['token']}"}
        # A dedicated application: the audit assertions must not see rows written by
        # other test modules against `default`.
        r = cls.client.post("/api/v1/applications", headers=cls.admin,
                            json={"id": APP_ID, "name": "blackbox regression"})
        assert r.status_code in (201, 409), r.text

    @classmethod
    def tearDownClass(cls):
        try:
            cls.client.__exit__(None, None, None)
        finally:
            _clear_users()

    # ---------------------------------------------------------------- helpers

    def _client_token(self) -> str:
        r = self.client.post(f"/api/v1/applications/{APP_ID}/clients",
                             headers=self.admin, json={"name": "bb"})
        self.assertEqual(r.status_code, 201, r.text)
        body = r.json()
        r = self.client.post("/api/v1/auth/client-token",
                             json={"client_id": body["client_id"],
                                   "client_secret": body["client_secret"]})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["access_token"]

    # ---------------------------------------------------------------- BB-215-01

    def test_client_token_works_on_both_channels(self):
        token = self._client_token()
        for header in ("Authorization", "X-ClearFlight-Token"):
            value = f"Bearer {token}" if header == "Authorization" else token
            h = {header: value, "x-application-id": APP_ID}
            r = self.client.get("/api/v1/components", headers=h)
            self.assertEqual(r.status_code, 200, f"{header}: {r.text}")
            r = self.client.get("/api/v1/releases", headers=h)
            self.assertEqual(r.status_code, 200, f"{header}: {r.text}")

    def test_client_token_identity_is_self_describing(self):
        """`/auth/me` is the one call that answers "does my token resolve?" without
        touching business data -- the report had to guess."""
        token = self._client_token()
        r = self.client.get("/api/v1/auth/me", headers={"X-ClearFlight-Token": token})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual([a["id"] for a in body["apps"]], [APP_ID])
        self.assertFalse(body["is_system_admin"])

    def test_openapi_declares_the_credential_channels(self):
        schema = self.client.get("/api/openapi.json", headers=self.admin).json()
        schemes = schema["components"]["securitySchemes"]
        self.assertEqual(schemes["bearerAuth"]["scheme"], "bearer")
        self.assertEqual(schemes["clearflightToken"]["in"], "header")
        self.assertEqual(schemes["clearflightToken"]["name"], "X-ClearFlight-Token")
        # BB-216-02: `bearerAuth` stays as a definition but is not a requirement. Most SDK
        # generators prefer HTTP auth over apiKey, so advertising both sent every generated
        # client to the one header a fronting gateway rewrites -- 401 on every call.
        self.assertEqual(schema["paths"]["/api/v1/components"]["get"]["security"],
                         [{"clearflightToken": []}])
        self.assertIn("gateway", schemes["bearerAuth"]["description"].lower())
        self.assertNotIn("security", schema["paths"]["/api/v1/auth/login"]["post"])

    def test_401_says_which_channels_were_tried(self):
        # A separate client: `self.client` still carries the session cookie from register,
        # and a cookie-authenticated GET would be a 200.
        anon = TestClient(self.app)
        r = anon.get("/api/v1/components")
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.headers.get("www-authenticate"), 'Bearer realm="clearflight"')
        details = r.json()["error"]["details"]
        self.assertEqual(details["channels"],
                         {"cookie": False, "x_clearflight_token": False,
                          "authorization": False})
        self.assertIn("X-ClearFlight-Token", details["hint"])

        # The interesting case: the header is there but it is not ours (a gateway JWT).
        # Before this, the answer was a bare "Please sign in first" -- indistinguishable
        # from "you sent nothing".
        r = anon.get("/api/v1/components",
                     headers={"Authorization": "Bearer " + "x" * 379})
        self.assertEqual(r.status_code, 401)
        self.assertTrue(r.json()["error"]["details"]["channels"]["authorization"])

    # ---------------------------------------------------------------- BB-215-02

    def test_cross_application_write_is_audited_against_path_application(self):
        """A role lives in one application: the audit row must say so.

        Two things were wrong at once before: the handler wrote `role.create` without an
        `application_id` (so the column fell back to `default` while `details` named the
        real one), and the middleware's path-shaped row did the same because it only read
        the header. Both are asserted here.
        """
        target = f"{APP_ID}/bb-reviewer"
        r = self.client.post(f"/api/v1/applications/{APP_ID}/roles",
                             headers=self.admin,
                             json={"name": "bb-reviewer", "display": "Blackbox reviewer"})
        self.assertEqual(r.status_code, 201, r.text)

        rows = repos().audit.page(action="role.create", application_id=APP_ID,
                                  target_id=target, limit=5)["items"]
        self.assertTrue(rows, "the write must land in its own application's audit trail")
        self.assertEqual(rows[0]["actor"], "bb-admin")

        # One request, one row: the handler already described the write, so the middleware
        # must not append `POST /api/v1/applications/…/roles` on top of it.
        path_rows = repos().audit.page(
            action=f"POST /api/v1/applications/{APP_ID}/roles", limit=5)["items"]
        self.assertEqual(path_rows, [])

        # And `default`'s members must not be able to read it.
        leaked = repos().audit.page(action="role.create", application_id="default",
                                    target_id=target, limit=5)["items"]
        self.assertEqual(leaked, [])

    def test_audit_application_prefers_the_path_over_a_missing_header(self):
        from starlette.requests import Request

        from clearflight.api.app import RequestContextMiddleware

        scope = {"type": "http", "method": "POST", "path": f"/api/v1/applications/{APP_ID}/roles",
                 "headers": [], "path_params": {"app_id": APP_ID}}
        req = Request(scope)
        req.state.application_id = "default"
        self.assertEqual(RequestContextMiddleware._audit_application(req), (APP_ID, "path"))

        # Nothing in the path: the header/query channel decides, and the row says so.
        scope = {"type": "http", "method": "POST", "path": "/api/v1/components",
                 "headers": [], "path_params": {}}
        req = Request(scope)
        req.state.application_id = "tenant-a"
        self.assertEqual(RequestContextMiddleware._audit_application(req), ("tenant-a", "request"))

    # ---------------------------------------------------------------- BB-215-03

    def test_unknown_run_is_404_not_400(self):
        r = self.client.get("/api/v1/runs/does-not-exist", headers=self.admin)
        self.assertEqual(r.status_code, 404, r.text)
        self.assertEqual(r.json()["error"]["code"], "not_found")
        self.assertIn("No such run", r.json()["error"]["message"])

    def test_unknown_release_is_404_and_named_a_release(self):
        r = self.client.get("/api/v1/releases/does-not-exist", headers=self.admin)
        self.assertEqual(r.status_code, 404, r.text)
        self.assertEqual(r.json()["error"]["code"], "not_found")
        self.assertIn("No such release", r.json()["error"]["message"])
        self.assertNotIn("run_id", r.json()["error"]["message"])

    # ---------------------------------------------------------------- adjacent

    def test_client_cannot_be_created_for_an_unknown_application(self):
        """Found while reproducing BB-215-01: the endpoint minted a credential for any id."""
        r = self.client.post("/api/v1/applications/999000999000999/clients",
                             headers=self.admin, json={"name": "ghost"})
        self.assertEqual(r.status_code, 404, r.text)
        self.assertEqual(r.json()["error"]["code"], "not_found")


if __name__ == "__main__":
    unittest.main()
