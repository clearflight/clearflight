"""Black-box test report (2026-11-06, 2.16.1): the two defects that are code, not deployment.

| id | defect |
| --- | --- |
| BB-216-01 | An application client token can list the platform user directory |
| BB-216-02 | OpenAPI advertises `bearerAuth`, which a fronting gateway replaces |

BB-216-03 (release stats cards mislabelled in Chinese) could not be reproduced: the served
`releases.js` and `zh-CN.js` are byte-identical to this tree, and the Chinese page renders
all five cards (components / total releases / in progress / success / success rate) at
768–1440 px, each with the matching localized label from the `zh-CN` pack. The guard for it is
a browser assertion in `test_ui_smoke.py`, so a real regression cannot slip through.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos  # noqa: E402

from clearflight.api.app import create_app  # noqa: E402

PASSWORD = "CorrectHorse9"
APP = "771600000000001"


def _register(client, username: str) -> dict:
    r = client.post("/api/v1/auth/register",
                    headers={"X-ClearFlight-Return-Token": "1"},
                    json={"username": username, "password": PASSWORD})
    assert r.status_code == 201, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        r = repos()
        for u in r.users.list():
            r.users.delete(u["id"])
        from fastapi.testclient import TestClient

        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()
        # First account becomes the system administrator, the second a plain member of
        # `default` -- the same pair the report compared against each other.
        cls.admin = _register(cls.client, "bb216-admin")
        cls.dev = _register(cls.client, "bb216-dev")
        made = cls.client.post("/api/v1/applications", headers=cls.admin,
                               json={"id": APP, "name": "BB 216"})
        assert made.status_code in (201, 409), made.text
        # `bb216-dev` stays a plain developer of `default` -- the control that proves the
        # rule for people did not move while the rule for machine tokens was fixed.

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None, None)

    @classmethod
    def _client_token(cls, name: str = "bb216-ci") -> str:
        # Issued by the system administrator on purpose: `bb216-dev` is the plain developer
        # used as the control below, and making them an app admin would remove that control.
        made = cls.client.post(f"/api/v1/applications/{APP}/clients",
                               headers={**cls.admin, "X-Application-ID": APP},
                               json={"name": name})
        assert made.status_code == 201, made.text
        creds = made.json()
        tok = cls.client.post("/api/v1/auth/client-token", json={
            "client_id": creds["client_id"], "client_secret": creds["client_secret"]})
        assert tok.status_code == 200, tok.text
        return tok.json()["access_token"]


class TestClientTokenCannotReadUserDirectory(_Base):
    """BB-216-01.

    The token is `admin` of its own application, which used to satisfy
    `require_admin_any_app` -- so `GET /users` answered 200 with every account on the
    platform, including people who were never members. A human `developer` got 403 on the
    same URL, i.e. the machine credential was weaker-checked than the person.
    """

    def test_client_token_gets_403_on_the_user_directory(self):
        token = self._client_token()
        r = self.client.get("/api/v1/users",
                            headers={"X-ClearFlight-Token": token, "X-Application-ID": APP})
        self.assertEqual(r.status_code, 403, r.text)
        details = r.json()["error"]["details"]
        self.assertEqual(details["required"], "user_session")
        self.assertEqual(details["channel"], "client_token")

    def test_bearer_variant_is_blocked_the_same_way(self):
        token = self._client_token("bb216-ci-bearer")
        r = self.client.get("/api/v1/users",
                            headers={"Authorization": f"Bearer {token}",
                                     "X-Application-ID": APP})
        self.assertEqual(r.status_code, 403, r.text)

    def test_human_administrator_still_reads_the_directory(self):
        r = self.client.get("/api/v1/users", headers=self.admin)
        self.assertEqual(r.status_code, 200, r.text)
        names = {u["username"] for u in r.json()}
        self.assertIn("bb216-admin", names)
        self.assertIn("bb216-dev", names)

    def test_plain_member_is_still_403(self):
        # The rule did not move for people: only app admins may invite, and a developer
        # is not one. This is the constant the report compared the token against.
        r = self.client.get("/api/v1/users", headers=self.dev)
        self.assertEqual(r.status_code, 403, r.text)

    def test_token_still_reads_its_own_application(self):
        # The fix must not turn into "client tokens cannot read anything": in-app reads
        # are exactly what the credential is for.
        token = self._client_token("bb216-ci-read")
        r = self.client.get("/api/v1/components",
                            headers={"X-ClearFlight-Token": token, "X-Application-ID": APP})
        self.assertEqual(r.status_code, 200, r.text)

    def test_token_lists_only_its_own_application(self):
        # Same class of leak as BB-216-01, one endpoint over: the cross-application listing
        # must not widen just because the caller is a machine.
        token = self._client_token("bb216-ci-apps")
        r = self.client.get("/api/v1/applications",
                            headers={"X-ClearFlight-Token": token, "X-Application-ID": APP})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([a["id"] for a in r.json()], [APP], r.text)


class TestOpenApiDoesNotSendClientsToADeadHeader(_Base):
    """BB-216-02."""

    def _schema(self) -> dict:
        return self.client.get("/api/openapi.json", headers=self.admin).json()

    def test_only_the_gateway_proof_header_is_required(self):
        schema = self._schema()
        security = schema["paths"]["/api/v1/runs"]["get"]["security"]
        self.assertEqual(security, [{"clearflightToken": []}])

    def test_bearer_auth_is_still_documented_as_a_conditional_channel(self):
        # Deleting the definition would hide a channel that does work on a direct
        # deployment; the point is that it is never *required*.
        scheme = self._schema()["components"]["securitySchemes"]["bearerAuth"]
        self.assertEqual(scheme["scheme"], "bearer")
        self.assertIn("gateway", scheme["description"].lower())

    def test_401_points_at_the_header_that_survives(self):
        anon = self.client.__class__(self.app)
        anon.__enter__()
        self.addCleanup(anon.__exit__, None, None, None)
        # A token in `Authorization` that the service cannot resolve: either expired or
        # replaced by the gateway. The hint must name the header that always works.
        r = anon.get("/api/v1/components",
                     headers={"Authorization": "Bearer " + "x" * 379})
        self.assertEqual(r.status_code, 401, r.text)
        hint = r.json()["error"]["details"]["hint"]
        self.assertIn("X-ClearFlight-Token", hint)
        self.assertIn("gateway", hint.lower())


if __name__ == "__main__":
    unittest.main()
