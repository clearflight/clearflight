"""Online retest report for 2.3.0 (2026-10-29) findings.

Same rules as `test_report_214.py`: the suite behind the report speaks HTTP only, so every
case here drives the API (or the settings object where the finding is about a value that
never reaches the wire).

| id | finding |
| --- | --- |
| R1 | Successful responses carried `frame-ancestors 'self' *` -- the wildcard cancelled the `'self'` |
| R2 | Applications (tenants) could not be deleted at all: 405, and no entry in the UI |
| R3 | Login answered with the same token it had just put in an HttpOnly cookie |
| R4 | CORS answered `*`, or echoed the caller's Origin |
| R5 | Audit wrote two rows per write: `POST /path` and the semantic action |
| R6 | A developer could read the whole `settings` block from `/system/info` |
| R7 | `X-ClearFlight-CSRF` was a constant, valid for every session |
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
from clearflight.core.config import Settings  # noqa: E402

PASSWORD = "ReportHorse9"
CSRF = {"X-ClearFlight-CSRF": "1"}

#: Test tenants live in a range no other module uses (the retest itself uses 99...).
APP_EMPTY = "750000000000001"
APP_BUSY = "750000000000002"


def _clear_users() -> None:
    r = repos()
    for u in r.users.list():
        r.users.delete(u["id"])


def _drop_application(app_id: str) -> None:
    try:
        repos().applications.purge(app_id)
    except Exception:
        pass


_SHARED = {}


def _shared():
    """One app instance and two identities for the whole module (shared database)."""
    if _SHARED:
        return _SHARED
    _clear_users()
    for app_id in (APP_EMPTY, APP_BUSY):
        _drop_application(app_id)
    app = create_app(SETTINGS)
    client = TestClient(app)
    client.__enter__()

    def register(username: str) -> dict:
        r = client.post("/api/v1/auth/register",
                        headers={"X-ClearFlight-Return-Token": "1"},
                        json={"username": username, "password": PASSWORD})
        assert r.status_code == 201, r.text
        return {"token": r.json()["token"], "user": r.json()["user"]}

    admin = register("r230-admin")          # first account -> system administrator
    plain = register("r230-plain")
    # App admin but not system admin: the boundary R2 has to respect.
    r = client.patch(f"/api/v1/applications/default/members/{plain['user']['id']}",
                     headers={"Authorization": f"Bearer {admin['token']}"},
                     json={"role": "admin"})
    assert r.status_code == 200, r.text
    _SHARED.update(app=app, client=client, admin=admin, plain=plain)
    return _SHARED


def tearDownModule() -> None:
    """Leave the shared database as we found it: another module's "users table is empty"
    assumption is exactly what broke once before (2.2.0 -> test_rerun)."""
    for app_id in (APP_EMPTY, APP_BUSY, "750000000000003", "750000000000004"):
        _drop_application(app_id)
    _clear_users()


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        shared = _shared()
        cls.app = shared["app"]
        cls.client = shared["client"]
        cls.admin_token = shared["admin"]["token"]
        cls.plain_token = shared["plain"]["token"]

    def browser(self) -> TestClient:
        client = TestClient(self.app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        return client

    def login(self, username: str, password: str = PASSWORD) -> TestClient:
        client = self.browser()
        r = client.post("/api/v1/auth/login", headers={"X-ClearFlight-Return-Token": "1"},
                        json={"username": username, "password": password})
        self.assertEqual(r.status_code, 200, r.text)
        client.token = r.json()["token"]
        return client

    def admin_headers(self, **extra) -> dict:
        return {"Authorization": f"Bearer {self.admin_token}", **extra}

    def plain_headers(self, **extra) -> dict:
        return {"Authorization": f"Bearer {self.plain_token}", **extra}

    def create_application(self, app_id: str, name: str) -> None:
        r = self.client.post("/api/v1/applications", headers=self.admin_headers(),
                             json={"id": app_id, "name": name})
        self.assertIn(r.status_code, (201, 409), r.text)
        self.addCleanup(_drop_application, app_id)


class TestCspDoesNotAllowEveryFrameAncestor(_Base):
    """R1: `'self' *` in the header reads as "ourselves" but means "anyone"."""

    def test_wildcards_are_removed_from_the_setting(self):
        s = Settings()
        s.frame_ancestors = "'self' *"
        self.assertEqual(s.csp_frame_ancestors(), "'self'")
        s.frame_ancestors = "*"
        self.assertEqual(s.csp_frame_ancestors(), "'self'",
                         "a bare wildcard must never reach the wire")
        s.frame_ancestors = "https:"
        self.assertEqual(s.csp_frame_ancestors(), "'self'")

    def test_an_explicit_origin_survives(self):
        s = Settings()
        s.frame_ancestors = "'self' https://panel.example.com"
        self.assertEqual(s.csp_frame_ancestors(), "'self' https://panel.example.com")

    def test_the_header_carries_no_wildcard_even_when_configured(self):
        original = SETTINGS.frame_ancestors
        SETTINGS.frame_ancestors = "'self' *"
        try:
            app = create_app(SETTINGS)
            client = TestClient(app)
            csp = client.get("/api/v1/ping").headers.get("content-security-policy") or ""
            self.assertIn("frame-ancestors 'self';", csp,
                          f"the deployment's bad value leaked into the header: {csp!r}")
            self.assertNotIn("*", csp)
        finally:
            SETTINGS.frame_ancestors = original


class TestApplicationDeletion(_Base):
    """R2: a tenant created by mistake stayed forever (405, and no UI entry)."""

    def test_a_system_administrator_can_delete_an_empty_application(self):
        self.create_application(APP_EMPTY, "r230-empty")
        self.assertEqual(
            self.client.get(f"/api/v1/applications/{APP_EMPTY}",
                            headers=self.admin_headers()).status_code, 200)
        out = self.client.delete(f"/api/v1/applications/{APP_EMPTY}",
                                 headers=self.admin_headers())
        self.assertEqual(out.status_code, 200, out.text)
        self.assertEqual(
            self.client.get(f"/api/v1/applications/{APP_EMPTY}",
                            headers=self.admin_headers()).status_code, 404,
            "a deleted application must be gone, not just hidden")
        names = [a["id"] for a in
                 self.client.get("/api/v1/applications", headers=self.admin_headers()).json()]
        self.assertNotIn(APP_EMPTY, names)

    def test_the_builtin_application_is_never_deletable(self):
        out = self.client.delete("/api/v1/applications/default", headers=self.admin_headers())
        self.assertEqual(out.status_code, 409, out.text)
        self.assertIn("built-in", out.text)

    def test_history_blocks_the_delete_until_it_is_forced(self):
        self.create_application(APP_BUSY, "r230-busy")
        repos().runs.create("r230-run-1", "r230-wf", "/tmp/r230-wf.yml", {}, "local",
                            application_id=APP_BUSY)
        self.addCleanup(lambda: repos().runs.delete("r230-run-1"))

        refused = self.client.delete(f"/api/v1/applications/{APP_BUSY}",
                                     headers=self.admin_headers())
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertIn("still holds", refused.text)
        self.assertIn("force", refused.text)
        self.assertIsNotNone(repos().runs.get("r230-run-1"),
                             "a refused delete must not touch the data")

        out = self.client.delete(f"/api/v1/applications/{APP_BUSY}?force=true",
                                 headers=self.admin_headers())
        self.assertEqual(out.status_code, 200, out.text)
        self.assertIsNone(repos().runs.get("r230-run-1"),
                          "force means the run history goes with the tenant")

    def test_only_a_system_administrator_may_delete(self):
        """An application admin manages members and settings -- not the tenant's existence."""
        self.create_application("750000000000003", "r230-other")
        out = self.client.delete("/api/v1/applications/750000000000003",
                                 headers=self.plain_headers())
        self.assertEqual(out.status_code, 403, out.text)
        self.assertEqual(
            self.client.get("/api/v1/applications/750000000000003",
                            headers=self.admin_headers()).status_code, 200)

    def test_deleting_takes_the_memberships_with_it(self):
        self.create_application("750000000000004", "r230-members")
        r = self.client.post("/api/v1/users", headers=self.admin_headers(),
                             json={"username": "r230-member", "password": PASSWORD,
                                   "application_id": "750000000000004",
                                   "role": "developer"})
        self.assertEqual(r.status_code, 201, r.text)
        user_id = r.json()["id"]
        self.addCleanup(lambda: repos().users.delete(user_id))

        out = self.client.delete("/api/v1/applications/750000000000004", headers=self.admin_headers())
        self.assertEqual(out.status_code, 200, out.text)
        # The account survives (it is platform-level) but no longer belongs anywhere here
        self.assertIsNotNone(repos().users.get(user_id))
        self.assertIsNone(repos().members.get("750000000000004", user_id))


class TestCorsIsNoLongerReflected(_Base):
    """R4: `*` on every response, and the caller's Origin echoed back."""

    def test_a_foreign_origin_gets_no_grant(self):
        r = self.client.get("/api/v1/ping", headers={"Origin": "https://evil.example.com"})
        acao = r.headers.get("access-control-allow-origin")
        self.assertIsNone(acao, f"a foreign origin was granted access: {acao!r}")

    def test_a_whitelisted_origin_is_granted_with_credentials(self):
        cfg = dataclasses.replace(SETTINGS, cors_origins="https://panel.example.com")
        app = create_app(cfg)
        client = TestClient(app)
        r = client.get("/api/v1/ping", headers={"Origin": "https://panel.example.com"})
        self.assertEqual(r.headers.get("access-control-allow-origin"),
                         "https://panel.example.com")
        self.assertEqual(r.headers.get("access-control-allow-credentials"), "true")
        # ... and the next origin over is still refused
        other = client.get("/api/v1/ping", headers={"Origin": "https://other.example.com"})
        self.assertIsNone(other.headers.get("access-control-allow-origin"))


class TestLoginDoesNotHandTheTokenToScript(_Base):
    """R3: the HttpOnly cookie was pointless while the same value came back in JSON."""

    def test_the_body_carries_no_token_by_default(self):
        client = self.browser()
        r = client.post("/api/v1/auth/login",
                        json={"username": "r230-plain", "password": PASSWORD})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body.get("token", ""), "", "the browser session must stay in the cookie")
        self.assertIn("clearflight_session", client.cookies)
        self.assertTrue(body["user"]["username"])

    def test_a_machine_client_can_ask_for_it(self):
        client = self.browser()
        r = client.post("/api/v1/auth/login", headers={"X-ClearFlight-Return-Token": "1"},
                        json={"username": "r230-plain", "password": PASSWORD})
        token = r.json()["token"]
        self.assertTrue(token)
        me = self.client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(me.status_code, 200, "the returned token must still work as Bearer")


class TestCsrfDoubleSubmit(_Base):
    """R7: `X-ClearFlight-CSRF: 1` worked for every session, so a leaked value was never session-bound."""

    def test_the_session_specific_value_is_accepted(self):
        client = self.login("r230-plain")
        value = client.cookies.get("clearflight_csrf")
        self.assertTrue(value, "login must hand the page a CSRF value")
        r = client.post("/api/v1/auth/logout", headers={"X-ClearFlight-CSRF": value})
        self.assertEqual(r.status_code, 200, r.text)

    def test_a_wrong_value_is_refused(self):
        client = self.login("r230-plain")
        r = client.post("/api/v1/auth/logout", headers={"X-ClearFlight-CSRF": "not-the-cookie"})
        self.assertEqual(r.status_code, 403, r.text)
        self.assertIn("csrf", r.text.lower())

    def test_the_legacy_constant_still_works(self):
        """Integrations written before 2.4 send 1; it keeps working until the flag is off."""
        client = self.login("r230-plain")
        self.assertEqual(client.post("/api/v1/auth/logout", headers=CSRF).status_code, 200)


class TestAuditRecordsOneRowPerWrite(_Base):
    """R5: `POST /api/v1/schedules` and `schedule.create` both landed under one request id."""

    def _rows(self, request_id: str):
        with repos().pool.acquire() as conn:
            return [r["action"] for r in conn.execute(
                "SELECT action FROM audit_logs WHERE request_id=%s", (request_id,))]

    def test_a_successful_write_is_recorded_once_with_its_semantic_action(self):
        r = self.client.post("/api/v1/users", headers=self.admin_headers(**CSRF),
                             json={"username": f"r230-audit-{id(self) % 10000}",
                                   "password": PASSWORD})
        self.assertEqual(r.status_code, 201, r.text)
        self.addCleanup(lambda: repos().users.delete(r.json()["id"]))
        actions = self._rows(r.headers.get("x-request-id", ""))
        self.assertEqual(actions, ["user.create"],
                         f"expected a single semantic row, got {actions}")

    def test_a_rejected_write_still_leaves_a_trace(self):
        dup = {"username": "r230-plain", "password": PASSWORD}   # already exists -> 409
        r = self.client.post("/api/v1/users", headers=self.admin_headers(**CSRF), json=dup)
        self.assertEqual(r.status_code, 409, r.text)
        actions = self._rows(r.headers.get("x-request-id", ""))
        self.assertEqual(len(actions), 1, f"a refusal must be recorded exactly once: {actions}")
        self.assertIn("POST /api/v1/users", actions[0])


class TestSystemInfoIsTrimmedForDevelopers(_Base):
    """R6: the whole runtime configuration was readable by any signed-in developer."""

    def test_a_developer_sees_a_trimmed_settings_block(self):
        body = self.client.get("/api/v1/system/info", headers=self.plain_headers()).json()
        self.assertNotIn("data_dir", body["settings"])
        self.assertNotIn("workflow_dirs", body["settings"])
        # what a failing run report actually needs stays readable
        self.assertIn("backend", body["settings"])
        self.assertTrue(body["service"]["version"])

    def test_a_system_administrator_still_sees_it(self):
        # 3.3.0: `/system/info` has one shape for everyone; the settings block moved to the
        # administrator-only inventory endpoint rather than being filtered per role.
        body = self.client.get("/api/v1/system/inventory", headers=self.admin_headers()).json()
        self.assertIn("data_dir", body["settings"])

    def test_metrics_are_administrator_only(self):
        """Reversed in the 3.3.0 black-box round (DEF-009).

        2.3.0 kept these readable on purpose -- "the first thing a stuck run needs" -- but the
        histogram labels publish the route table and the request rate to every developer, and
        the operations page that consumes them is platform state. Operators still read it; the
        boundary is `require_system_admin`, not "any signed-in user".
        """
        self.assertEqual(403, self.client.get("/api/v1/system/metrics",
                                              headers=self.plain_headers()).status_code)
        self.assertEqual(200, self.client.get("/api/v1/system/metrics",
                                              headers=self.admin_headers()).status_code)
