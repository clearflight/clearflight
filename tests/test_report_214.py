"""Online retest report for 2.1.4 (2026-10-28) regressions.

The suite behind that report talks HTTP only, so every case here drives the API. Each test
names the finding it guards:

| id | finding |
| --- | --- |
| B7 | `POST /auth/logout` was a no-op: it deleted the `Authorization` header, not the session |
| A7 | No `X-Frame-Options` / CSP on the deployed instance |
| A6 | A binary artifact answered 404 "not found" |
| A8 | SSE events carried no `id:`, so a reconnect could not replay what it missed |

Plus the capability that used to need the removed CLI: creating / resetting / disabling /
deleting accounts, system administrators only.
"""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, write_workflow  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

import clearflight.events as events  # noqa: E402
from clearflight.api.app import create_app  # noqa: E402

PASSWORD = "ReportHorse9"
GATEWAY_TOKEN = "E" * 379          # what the fronting gateway puts into Authorization
CSRF = {"X-ClearFlight-CSRF": "1"}

WF_TEXT = """
name: r214-wf
stages:
  - name: s
    steps:
      - name: x
        module: shell
        args: {cmd: "echo r214"}
"""


def _clear_users() -> None:
    r = repos()
    for u in r.users.list():
        r.users.delete(u["id"])


_SHARED = {}


def _shared():
    """One app + one client + three identities for the whole module.

    Everyone in this file shares one database (see _harness), and re-registering the same
    username in another class would fail -- so the identities are created once.
    """
    if _SHARED:
        return _SHARED
    _clear_users()
    write_workflow(WF_TEXT, name="r214-wf")
    app = create_app(SETTINGS)
    client = TestClient(app)
    client.__enter__()

    def register(username: str) -> dict:
        r = client.post("/api/v1/auth/register",
                        headers={"X-ClearFlight-Return-Token": "1"},
                        json={"username": username, "password": PASSWORD})
        assert r.status_code == 201, r.text
        return {"token": r.json()["token"], "user": r.json()["user"]}

    admin = register("r214-admin")       # first account -> system administrator
    plain = register("r214-plain")
    # App admin but *not* system admin: the boundary this file cares about. Registration
    # already made them a developer of `default`, so promote instead of adding again.
    r = client.patch(f"/api/v1/applications/default/members/{plain['user']['id']}",
                     headers={"Authorization": f"Bearer {admin['token']}"},
                     json={"role": "admin"})
    assert r.status_code == 200, r.text

    _SHARED.update(app=app, client=client, admin=admin, plain=plain)
    return _SHARED


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        shared = _shared()
        cls.app = shared["app"]
        cls.client = shared["client"]
        cls.admin_token = shared["admin"]["token"]
        cls.plain_token = shared["plain"]["token"]

    def browser(self) -> TestClient:
        """A client with its own cookie jar = one browser."""
        client = TestClient(self.app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        return client

    def login(self, username: str, password: str = PASSWORD) -> TestClient:
        client = self.browser()
        r = client.post("/api/v1/auth/login",
                        headers={"X-ClearFlight-Return-Token": "1"},
                        json={"username": username, "password": password})
        self.assertEqual(r.status_code, 200, r.text)
        client.token = r.json()["token"]
        return client

    def admin_headers(self, **extra) -> dict:
        return {"Authorization": f"Bearer {self.admin_token}", **extra}


class TestLogoutRevokesTheRealSession(_Base):
    """B7: logout answered 200 and changed nothing, so a token stayed valid for seven days."""

    def test_logout_with_the_token_on_the_alt_header_revokes_it(self):
        session = self.login("r214-plain")
        out = self.client.post("/api/v1/auth/logout",
                               headers={"X-ClearFlight-Token": session.token, **CSRF})
        self.assertEqual(out.status_code, 200, out.text)
        me = self.client.get("/api/v1/auth/me", headers={"X-ClearFlight-Token": session.token})
        self.assertEqual(me.status_code, 401,
                         "logout must revoke the session it was called with")

    def test_logout_from_the_browser_revokes_the_cookie_session(self):
        session = self.login("r214-plain")
        self.assertEqual(session.post("/api/v1/auth/logout", headers=CSRF).status_code, 200)
        # The token is gone server-side, not just the cookie: replaying it must fail
        me = self.client.get("/api/v1/auth/me",
                             headers={"Authorization": f"Bearer {session.token}"})
        self.assertEqual(me.status_code, 401, me.text)

    def test_logout_works_even_when_the_gateway_rewrote_authorization(self):
        """The exact production shape: valid cookie, Authorization replaced by the gateway."""
        session = self.login("r214-plain")
        out = session.post("/api/v1/auth/logout",
                           headers={"Authorization": f"Bearer {GATEWAY_TOKEN}", **CSRF})
        self.assertEqual(out.status_code, 200, out.text)
        me = self.client.get("/api/v1/auth/me",
                             headers={"Authorization": f"Bearer {session.token}"})
        self.assertEqual(me.status_code, 401, me.text)


class TestSecurityHeaders(_Base):
    """A7: the deployment had nosniff only -- no frame protection at all."""

    def test_frame_and_mime_headers_are_present(self):
        h = self.client.get("/api/v1/ping").headers
        self.assertEqual(h.get("x-frame-options"), "SAMEORIGIN")
        self.assertEqual(h.get("x-content-type-options"), "nosniff")
        csp = h.get("content-security-policy") or ""
        # frame-ancestors is the one that survives a proxy that strips X-Frame-Options
        self.assertIn("frame-ancestors 'self'", csp)
        self.assertIn("object-src 'none'", csp)

    def test_the_csp_does_not_forbid_inline_scripts(self):
        """A wrong CSP breaks the SPA silently; these directives leave scripts/styles alone."""
        csp = self.client.get("/api/v1/ping").headers.get("content-security-policy") or ""
        for directive in ("default-src", "script-src", "style-src"):
            self.assertNotIn(directive, csp)


class TestBinaryArtifactPreview(_Base):
    """A6: a binary artifact answered 404, which reads as "the artifact is gone"."""

    def _run(self) -> str:
        r = self.client.post("/api/v1/runs", headers=self.admin_headers(),
                             json={"workflow": "r214-wf", "params": {}})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["id"]

    def test_binary_is_415_and_missing_file_is_still_404(self):
        run_id = self._run()
        base = Path(SETTINGS.artifacts_dir(run_id))
        base.mkdir(parents=True, exist_ok=True)
        (base / "blob.bin").write_bytes(b"\x00\x01\x02\xff" * 20)
        repos().artifacts.add(run_id=run_id, rel_path="blob.bin")

        binary = self.client.get(f"/api/v1/runs/{run_id}/artifacts/preview?path=blob.bin",
                                 headers=self.admin_headers())
        self.assertEqual(binary.status_code, 415, binary.text)
        self.assertEqual(binary.json()["error"]["code"], "unsupported_media_type")

        missing = self.client.get(f"/api/v1/runs/{run_id}/artifacts/preview?path=none.bin",
                                  headers=self.admin_headers())
        self.assertEqual(missing.status_code, 404, missing.text)


class TestSseEventIds(_Base):
    """A8: no `id:` line meant a reconnect received nothing published while it was away."""

    def test_frames_carry_an_id(self):
        frame = events.sse_format({"type": "step", "seq": 42})
        self.assertTrue(frame.startswith("id: 42\n"), frame)
        self.assertIn("event: step", frame)

    def test_replay_returns_what_the_client_missed(self):
        async def scenario():
            events.bind_loop(asyncio.get_running_loop())
            q = events.new_queue("r214-run")
            events.publish({"run_id": "r214-run", "type": "step"})
            events.publish({"run_id": "r214-run", "type": "step"})
            await asyncio.sleep(0)          # let the loop-thread callbacks run
            first = q.get_nowait()
            second = q.get_nowait()
            self.assertTrue(first.get("seq") and second.get("seq"), (first, second))

            # A subscriber that reconnects after seeing `first` gets `second` replayed
            q2 = events.new_queue("r214-run")
            top = events.replay(q2, int(first["seq"]), run_id="r214-run")
            self.assertEqual(top, second["seq"])
            again = q2.get_nowait()
            self.assertEqual(again["seq"], second["seq"])
            events.drop_queue(q, "r214-run")
            events.drop_queue(q2, "r214-run")

        asyncio.run(scenario())


class TestAccountAdministration(_Base):
    """The operations that used to live in the CLI, now UI-backed and system-admin only."""

    def _create(self, username: str, **extra) -> dict:
        body = {"username": username, "password": PASSWORD, **extra}
        r = self.client.post("/api/v1/users", headers=self.admin_headers(), json=body)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def test_an_application_admin_cannot_touch_accounts(self):
        """Deleting an account reaches across applications: app admin is not enough."""
        headers = {"Authorization": f"Bearer {self.plain_token}"}
        self.assertEqual(
            self.client.post("/api/v1/users", headers=headers,
                             json={"username": "r214-nope", "password": PASSWORD}).status_code,
            403)
        self.assertEqual(
            self.client.patch(f"/api/v1/users/{self._user_id('r214-plain')}", headers=headers,
                              json={"disabled": True}).status_code, 403)
        self.assertEqual(
            self.client.delete(f"/api/v1/users/{self._user_id('r214-plain')}",
                               headers=headers).status_code, 403)

    def test_the_application_list_of_an_account_is_system_admin_only(self):
        """`with_apps` shows which teams an account belongs to -- cross-tenant information."""
        r = self.client.get("/api/v1/users", params={"with_apps": "true"},
                            headers={"Authorization": f"Bearer {self.plain_token}"})
        self.assertEqual(r.status_code, 403, r.text)
        ok = self.client.get("/api/v1/users", params={"with_apps": "true"},
                             headers=self.admin_headers())
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertIn("apps", ok.json()[0])

    def _user_id(self, username: str) -> str:
        for u in self.client.get("/api/v1/users", headers=self.admin_headers()).json():
            if u["username"] == username:
                return u["id"]
        raise AssertionError(f"{username} not in directory")

    def test_create_reset_disable_delete(self):
        created = self._create("r214-newbie", display_name="Newbie")
        self.assertEqual(created["username"], "r214-newbie")
        self.assertNotIn("password", created)
        # The password works right away
        self.login("r214-newbie")

        # Reset: the old password stops working, the new one starts
        r = self.client.patch(f"/api/v1/users/{created['id']}",
                              headers=self.admin_headers(),
                              json={"password": "AnotherHorse7"})
        self.assertEqual(r.status_code, 200, r.text)
        bad = self.browser().post("/api/v1/auth/login",
                                  headers={"X-ClearFlight-Return-Token": "1"},
                                  json={"username": "r214-newbie", "password": PASSWORD})
        self.assertEqual(bad.status_code, 401, bad.text)
        self.login("r214-newbie", "AnotherHorse7")

        # Disable: sign-in refused, and existing sessions are dropped
        session = self.login("r214-newbie", "AnotherHorse7")
        r = self.client.patch(f"/api/v1/users/{created['id']}",
                              headers=self.admin_headers(), json={"disabled": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(session.get("/api/v1/auth/me").status_code, 401)
        refused = self.browser().post("/api/v1/auth/login", json={
            "username": "r214-newbie", "password": "AnotherHorse7"})
        self.assertEqual(refused.status_code, 403, refused.text)

        # Delete: gone from the directory and from the login page
        r = self.client.delete(f"/api/v1/users/{created['id']}", headers=self.admin_headers())
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn("r214-newbie",
                         [u["username"] for u in
                          self.client.get("/api/v1/users", headers=self.admin_headers()).json()])

    def test_you_cannot_delete_yourself(self):
        me = self._user_id("r214-admin")
        r = self.client.delete(f"/api/v1/users/{me}", headers=self.admin_headers())
        self.assertEqual(r.status_code, 409, r.text)

    def test_deleting_the_last_app_admin_needs_an_explicit_force(self):
        """An application whose only admin is deleted would have nobody to manage it."""
        app_id = "760000000000001"   # distinct from every other module's fixtures
        # Created by the app admin (not the system administrator): the creator becomes its admin
        r = self.client.post("/api/v1/applications",
                             headers={"Authorization": f"Bearer {self.plain_token}"},
                             json={"id": app_id, "name": "R214 lone"})
        self.assertEqual(r.status_code, 201, r.text)
        created = self._create("r214-lonely", application_id=app_id, role="admin")
        # Now step the creator down, leaving exactly one administrator
        plain_id = self._user_id("r214-plain")
        r = self.client.patch(f"/api/v1/applications/{app_id}/members/{plain_id}",
                              headers=self.admin_headers(), json={"role": "developer"})
        self.assertEqual(r.status_code, 200, r.text)

        guarded = self.client.delete(f"/api/v1/users/{created['id']}", headers=self.admin_headers())
        self.assertEqual(guarded.status_code, 409, guarded.text)
        self.assertIn("only administrator", guarded.json()["error"]["message"])

        forced = self.client.delete(f"/api/v1/users/{created['id']}?force=true",
                                    headers=self.admin_headers())
        self.assertEqual(forced.status_code, 200, forced.text)


def tearDownModule():
    """Leave no accounts behind: every /api request requires a login once the user table is
    non-empty, so a later module that expects the zero-config anonymous admin would 401."""
    _clear_users()


if __name__ == "__main__":
    unittest.main()
