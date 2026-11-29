"""Application API clients: credential issuing, token exchange, permission boundary, revocation.

What matters is not "it runs" but a few security semantics:
- the secret appears only once, in the create / rotate response, never in the list
- a token is admin only inside its own application, 403 across applications
- revocation takes effect immediately (not when the token expires)
- after a rotation the old secret stops working at once
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, write_component, write_workflow  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from clearflight.api import deps as api_deps  # noqa: E402
from clearflight.api.app import create_app  # noqa: E402

PASSWORD = "CorrectHorse9"

WORKFLOW = """
name: client-wf
stages:
  - name: build
    steps:
      - {name: x, module: shell, args: {cmd: "echo x"}}
"""

COMPONENT = """
name: client-comp
display: client test
default_version: "1.0.0"
pipelines:
  - id: p1
    name: client-wf
"""


def _clear_users() -> None:
    r = repos()
    for u in r.users.list():
        r.users.delete(u["id"])


class TestClientCredentials(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _clear_users()
        api_deps._LOGIN_LIMITER.reset()
        api_deps._LOGIN_USER_LIMITER.reset()
        write_workflow(WORKFLOW, name="client-wf")
        write_component(COMPONENT, name="client-comp")
        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()
        r = cls.client.post("/api/v1/auth/register",
                            headers={"X-ClearFlight-Return-Token": "1"},
                            json={"username": "cli-admin", "password": PASSWORD})
        assert r.status_code == 201, r.text
        cls.admin = {"Authorization": f"Bearer {r.json()['token']}"}

        r = cls.client.post("/api/v1/auth/register",
                            headers={"X-ClearFlight-Return-Token": "1"},
                            json={"username": "cli-dev", "password": PASSWORD})
        assert r.status_code == 201, r.text
        cls.dev = {"Authorization": f"Bearer {r.json()['token']}"}

    @classmethod
    def tearDownClass(cls):
        try:
            cls.client.__exit__(None, None, None)
        finally:
            _clear_users()

    # ---------------------------------------------------------------- helpers

    def _new_client(self, name: str = "ci") -> dict:
        r = self.client.post("/api/v1/applications/default/clients",
                             headers=self.admin, json={"name": name})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def _token(self, client_id: str, secret: str):
        return self.client.post("/api/v1/auth/client-token",
                                json={"client_id": client_id, "client_secret": secret})

    # ---------------------------------------------------------------- credentials

    def test_create_returns_secret_once(self):
        body = self._new_client("seed")
        self.assertTrue(body["client_id"].startswith("cid_"))
        self.assertTrue(body["client_secret"].startswith("cs_"))
        self.assertEqual(body["secret_hint"], body["client_secret"][:6])

        rows = self.client.get("/api/v1/applications/default/clients",
                               headers=self.admin).json()
        hit = [c for c in rows if c["client_id"] == body["client_id"]][0]
        self.assertNotIn("client_secret", hit, "The list must not return the secret")
        self.assertNotIn(body["client_secret"], str(hit))

    def test_new_application_gets_a_client(self):
        r = self.client.post("/api/v1/applications", headers=self.admin,
                             json={"id": "321321321321321", "name": "client-created application"})
        self.assertEqual(r.status_code, 201, r.text)
        body = r.json()
        self.assertIsNotNone(body.get("client"))
        self.assertTrue(body["client"]["client_secret"].startswith("cs_"))

    # ---------------------------------------------------------------- token exchange

    def test_token_exchange(self):
        body = self._new_client("exchange")
        r = self._token(body["client_id"], body["client_secret"])
        self.assertEqual(r.status_code, 200, r.text)
        out = r.json()
        self.assertTrue(out["access_token"].startswith("cfc1."))
        self.assertEqual(out["token_type"], "Bearer")
        self.assertEqual(out["application_id"], "default")
        self.assertGreaterEqual(out["expires_in"], 60)

    def test_wrong_secret_rejected(self):
        body = self._new_client("wrong")
        r = self._token(body["client_id"], "cs_nope")
        self.assertEqual(r.status_code, 403, r.text)
        self.assertEqual(r.json()["error"]["code"], "forbidden")

    def test_unknown_client_rejected_same_way(self):
        r = self._token("cid_doesnotexist", "cs_x")
        self.assertEqual(r.status_code, 403, r.text)
        # Do not distinguish "unknown id" from "wrong secret", that would be an enumeration oracle
        self.assertIn("client_id or client_secret is incorrect", r.json()["error"]["message"])

    # ---------------------------------------------------------------- permissions

    def test_token_can_write_components(self):
        body = self._new_client("writer")
        token = self._token(body["client_id"], body["client_secret"]).json()["access_token"]
        h = {"Authorization": f"Bearer {token}"}

        r = self.client.post("/api/v1/components", headers=h, json={
            "name": "by-ci", "display": "created by CI",
            "pipelines": [{"name": "client-wf"}]})
        self.assertEqual(r.status_code, 201, r.text)

        r = self.client.put("/api/v1/components/by-ci", headers=h,
                            json={"description": "edited by CI"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["description"], "edited by CI")

    def test_token_cannot_cross_applications(self):
        body = self._new_client("cross")
        token = self._token(body["client_id"], body["client_secret"]).json()["access_token"]
        r = self.client.get("/api/v1/components", headers={
            "Authorization": f"Bearer {token}", "x-application-id": "999999999999999"})
        self.assertEqual(r.status_code, 403, r.text)
        self.assertEqual(r.json()["error"]["code"], "not_member")

    def test_developer_cannot_manage_clients(self):
        r = self.client.get("/api/v1/applications/default/clients", headers=self.dev)
        self.assertEqual(r.status_code, 403, r.text)
        r = self.client.post("/api/v1/applications/default/clients",
                             headers=self.dev, json={"name": "nope"})
        self.assertEqual(r.status_code, 403, r.text)

    # ---------------------------------------------------------------- revocation and rotation

    def test_revoke_invalidates_token_immediately(self):
        body = self._new_client("revoke")
        token = self._token(body["client_id"], body["client_secret"]).json()["access_token"]
        h = {"Authorization": f"Bearer {token}"}
        self.assertEqual(self.client.get("/api/v1/components", headers=h).status_code, 200)

        r = self.client.delete(
            f"/api/v1/applications/default/clients/{body['client_id']}", headers=self.admin)
        self.assertEqual(r.status_code, 200, r.text)

        self.assertEqual(self.client.get("/api/v1/components", headers=h).status_code, 401,
                         "An already issued token must stop working right after revocation")
        self.assertEqual(self._token(body["client_id"], body["client_secret"]).status_code, 403)

    def test_rotate_invalidates_old_secret(self):
        body = self._new_client("rotate")
        r = self.client.post(
            f"/api/v1/applications/default/clients/{body['client_id']}/rotate",
            headers=self.admin)
        self.assertEqual(r.status_code, 200, r.text)
        new_secret = r.json()["client_secret"]
        self.assertNotEqual(new_secret, body["client_secret"])

        self.assertEqual(self._token(body["client_id"], body["client_secret"]).status_code, 403)
        self.assertEqual(self._token(body["client_id"], new_secret).status_code, 200)

    def test_revoke_hides_from_list(self):
        body = self._new_client("hidden")
        self.client.delete(f"/api/v1/applications/default/clients/{body['client_id']}",
                           headers=self.admin)
        rows = self.client.get("/api/v1/applications/default/clients",
                               headers=self.admin).json()
        self.assertNotIn(body["client_id"], [c["client_id"] for c in rows])


class TestTokenFormat(unittest.TestCase):
    """Signing and expiry of the token itself, without HTTP."""

    def test_roundtrip(self):
        from clearflight.core import client_token

        token = client_token.issue("cid_x", "default", ttl=3600)
        payload = client_token.verify(token)
        self.assertEqual(payload["cid"], "cid_x")
        self.assertEqual(payload["app"], "default")

    def test_tampered_payload_rejected(self):
        from clearflight.core import client_token

        token = client_token.issue("cid_x", "default")
        head, body, sig = token.split(".")
        forged = f"{head}.{body[:-2]}AA.{sig}"
        self.assertIsNone(client_token.verify(forged))

    def test_expired_rejected(self):
        import base64
        import json
        import time

        from clearflight.core import client_token

        payload = {"cid": "cid_x", "app": "default", "exp": int(time.time()) - 10}
        raw = json.dumps(payload, separators=(",", ":")).encode()
        body = f"{client_token.PREFIX}.{base64.urlsafe_b64encode(raw).decode().rstrip('=')}"
        token = f"{body}.{client_token._sign(body)}"
        self.assertIsNone(client_token.verify(token))

    def test_garbage_rejected(self):
        from clearflight.core import client_token

        for bad in ("", "abc", "cfc1.x.y", "bearer token", None):
            self.assertIsNone(client_token.verify(bad or ""))

    def test_key_source_reports_env_file_or_generated(self):
        """The handshake field that explains "replica A's token fails on replica B".

        It must also stay read-only: calling it on a deployment that has never issued a token
        must not create the key file as a side effect.
        """
        import shutil
        import tempfile
        from unittest import mock

        from clearflight.core import client_token
        from clearflight.core.config import get_settings

        settings = get_settings()
        tmpdir = tempfile.mkdtemp()
        path = Path(tmpdir) / "client_token.key"
        try:
            with mock.patch.object(settings, "client_token_key", "configured-secret"):
                self.assertEqual("env", client_token.key_source())
            with mock.patch.object(settings, "client_token_key", ""), \
                    mock.patch.object(type(settings), "client_token_key_path", new=path):
                self.assertEqual("generated", client_token.key_source())
                self.assertFalse(path.exists(), "key_source must not create the key")
                path.write_text("k" * 44, encoding="utf-8")
                self.assertEqual("file", client_token.key_source())
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_signing_key_is_not_the_public_constant(self):
        import hashlib

        from clearflight.core import client_token

        client_token.reset_token_key_cache()
        self.assertNotEqual(
            client_token._key(),
            hashlib.sha256(b"cfc1:").digest(),
            "the token signing key must never degrade to sha256(b'cfc1:')",
        )

    def test_token_forged_with_public_constant_rejected(self):
        import base64
        import hashlib
        import hmac
        import json
        import time

        from clearflight.core import client_token

        payload = {"cid": "cid_x", "app": "default", "exp": int(time.time()) + 3600}
        body = "cfc1." + base64.urlsafe_b64encode(
            json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
        forged_sig = base64.urlsafe_b64encode(
            hmac.new(hashlib.sha256(b"cfc1:").digest(),
                     body.encode("ascii"), hashlib.sha256).digest()).decode().rstrip("=")
        self.assertIsNone(client_token.verify(f"{body}.{forged_sig}"))


if __name__ == "__main__":
    unittest.main()
