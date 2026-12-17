"""Black-box test report (2026-10-27) regressions: 13 defects found from the outside.

The suite in that report only speaks HTTP, so every case here goes through the API (or the
engine, where a case needs a real running process). Each test names the BB id it guards.

| id | defect |
| --- | --- |
| BB-01 | Credentials are addressable by id across tenants |
| BB-02 | `?path=` reads another application's workflow |
| BB-03 | `workflow_path` runs another application's pipeline |
| BB-04 | Any application admin can trigger the platform-wide cleanup |
| BB-05 | A run created with `backend` cannot be canceled |
| BB-06 | An unanswered approval gate times out but keeps waiting, never failing the run |
| BB-07 | No security response headers |
| BB-08 | CORS preflight rejected with 401 |
| BB-09 | Non-members can read an application's role list |
| BB-10 | A client token sees every application in `/auth/me` |
| BB-11 | Timestamps in one response use different time zones |
| BB-12 | The same version can be released twice in one environment |
| BB-13 | The reported version is hard-coded |
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import (SETTINGS, repos, wait_until, write_component,  # noqa: E402
                      write_workflow)

import clearflight  # noqa: E402
from clearflight.api.app import create_app  # noqa: E402
from clearflight.engine import Engine  # noqa: E402
from clearflight.schema import load_workflow_file  # noqa: E402

PASSWORD = "CorrectHorse9"
OTHER_APP = "880000000000001"
OWN_APP = "990000000000001"
OTHER_SECRET = "bb-other-secret"

WF_TEXT = """
name: bb-wf
stages:
  - name: s
    steps:
      - name: x
        module: shell
        args: {cmd: "echo bb"}
"""

GATE_WF = """
name: bb-gate
stages:
  - name: s
    steps:
      - name: approve
        module: shell
        args: {cmd: "echo approved"}
        trigger: manual
"""


def _clear_users() -> None:
    r = repos()
    for u in r.users.list():
        r.users.delete(u["id"])


_SHARED = {}


def _bootstrap_client():
    """One client and one set of identities for every test class in this module.

    Re-creating them per class re-registered the same usernames and failed; and the sessions
    held by earlier classes die as soon as the users are cleared.
    """
    if _SHARED:
        return _SHARED
    _clear_users()
    write_workflow(WF_TEXT, name="bb-wf")
    from fastapi.testclient import TestClient

    app = create_app(SETTINGS)
    client = TestClient(app)
    client.__enter__()
    _SHARED.update(app=app, client=client,
                   admin=_register(client, "bb-admin"),      # first user -> system admin
                   other=_register(client, "bb-other"))
    r = client.post("/api/v1/applications", headers=_SHARED["admin"],
                    json={"id": OTHER_APP, "name": "BB other", "secret": OTHER_SECRET})
    assert r.status_code in (201, 409), r.text
    return _SHARED


def _register(client, username: str) -> dict:
    r = client.post("/api/v1/auth/register",
                    headers={"X-ClearFlight-Return-Token": "1"},
                    json={"username": username, "password": PASSWORD})
    assert r.status_code == 201, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        shared = _bootstrap_client()
        cls.app = shared["app"]
        cls.client = shared["client"]
        cls.admin = shared["admin"]
        cls.other = shared["other"]

    @classmethod
    def tearDownClass(cls):
        pass

    @classmethod
    def _register(cls, username: str) -> dict:
        r = cls.client.post("/api/v1/auth/register",
                            headers={"X-ClearFlight-Return-Token": "1"},
                            json={"username": username, "password": PASSWORD})
        assert r.status_code == 201, r.text
        return {"Authorization": f"Bearer {r.json()['token']}"}

    def _hdr(self, token: dict, app_id: str = "default", secret: str = "") -> dict:
        h = {**token, "X-Application-ID": app_id}
        if secret:
            h["X-Application-Secret"] = secret
        return h

    def _fresh_client(self):
        """A client with an empty cookie jar: the shared one carries a live session cookie,
        which would authenticate requests that are supposed to fail."""
        from fastapi.testclient import TestClient

        client = TestClient(self.app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        return client

    def _own_app_headers(self) -> dict:
        """A second application administered by `other` (who is *not* a system admin)."""
        if not _SHARED.get("own_ready"):
            r = self.client.post("/api/v1/applications", headers=self.admin,
                                 json={"id": OWN_APP, "name": "BB own"})
            assert r.status_code in (201, 409), r.text
            m = self.client.post(f"/api/v1/applications/{OWN_APP}/members",
                                 headers=self.admin,
                                 json={"username": "bb-other", "role": "admin"})
            assert m.status_code in (201, 409), m.text
            _SHARED["own_ready"] = True
        return self._hdr(self.other, OWN_APP)


class TestCredentialTenantBoundary(_Base):
    """BB-01."""

    def test_credential_id_from_another_tenant_is_not_found(self):
        body = {"name": "bb-victim-cred", "type": "basic",
                "inputs": {"user": "svc", "password": "bb-pass-1234"}}
        r = self.client.post("/api/v1/credentials", headers=self.admin, json=body)
        assert r.status_code in (201, 409), r.text
        cred = self.client.get("/api/v1/credentials/bb-victim-cred",
                               headers=self.admin).json()
        cid = cred["id"]

        attacker = self._own_app_headers()
        for method, path in (("get", f"/api/v1/credentials/{cid}"),
                             ("post", f"/api/v1/credentials/{cid}"),
                             ("delete", f"/api/v1/credentials/{cid}")):
            kwargs = {"json": {"inputs": {"password": "ATTACKER"}}} if method == "post" else {}
            res = getattr(self.client, method)(path, headers=attacker, **kwargs)
            self.assertEqual(res.status_code, 404,
                             f"{method.upper()} {path} leaked across tenants: "
                             f"{res.status_code} {res.text[:120]}")

        # and the credential is intact
        again = self.client.get("/api/v1/credentials/bb-victim-cred", headers=self.admin)
        self.assertEqual(again.status_code, 200)


class TestWorkflowPathBoundary(_Base):
    """BB-02 / BB-03."""

    def _victim_path(self) -> str:
        # The file lives in the `default` application's workflow dir; the attacker passes its
        # absolute path from inside another application.
        return write_workflow(WF_TEXT, name="bb-victim")

    def test_reading_another_app_workflow_by_path_is_rejected(self):
        attacker = self._own_app_headers()
        r = self.client.get("/api/v1/workflows/bb-wf",
                            params={"path": self._victim_path()}, headers=attacker)
        self.assertEqual(r.status_code, 404,
                         f"reading another application's workflow by path: {r.status_code}")

    def test_running_another_app_workflow_by_path_is_rejected(self):
        attacker = self._own_app_headers()
        r = self.client.post("/api/v1/runs", headers=attacker,
                             json={"workflow": "", "workflow_path": self._victim_path()})
        # Two independent guards: the path policy (403, outside this application's roots) and
        # WorkflowService._confine (404). Either is fine; what matters is that no run starts.
        self.assertIn(r.status_code, (400, 403, 404),
                      f"running another application's workflow by path: "
                      f"{r.status_code} {r.text[:160]}")


class TestGlobalCleanupPermission(_Base):
    """BB-04."""

    def test_application_admin_cannot_run_global_cleanup(self):
        attacker = self._own_app_headers()
        r = self.client.post("/api/v1/system/cleanup", params={"dry_run": "true"},
                             headers=attacker)
        self.assertEqual(r.status_code, 403,
                         f"an application admin reached platform cleanup: {r.status_code}")

    def test_system_admin_still_can(self):
        r = self.client.post("/api/v1/system/cleanup", params={"dry_run": "true"},
                             headers=self.admin)
        self.assertEqual(r.status_code, 200, r.text[:160])


class TestBackendRunIsCancelable(_Base):
    """BB-05."""

    def test_run_created_with_explicit_backend_can_be_canceled(self):
        write_workflow("""
name: bb-slow
stages:
  - name: s
    steps:
      - name: slow
        module: shell
        args: {cmd: "sleep 6"}
""", name="bb-slow")
        r = self.client.post("/api/v1/runs", headers=self.admin,
                             json={"workflow": "bb-slow", "backend": "local"})
        self.assertEqual(r.status_code, 201, r.text)
        rid = r.json()["id"]

        c = self.client.post(f"/api/v1/runs/{rid}/cancel", headers=self.admin)
        self.assertEqual(c.status_code, 200, c.text)

        wait_until(lambda: (repos().runs.get(rid) or {}).get("status") not in
                   ("pending", "running"), timeout=15)
        row = repos().runs.get(rid)
        self.assertEqual(row["status"], "canceled",
                         f"cancel was acknowledged but the run finished as {row['status']}")


class TestApprovalGateTimeout(_Base):
    """BB-06."""

    def test_unanswered_gate_times_out_but_keeps_waiting(self):
        write_workflow(GATE_WF, name="bb-gate")
        old = SETTINGS.manual_gate_timeout
        SETTINGS.manual_gate_timeout = 1
        self.addCleanup(setattr, SETTINGS, "manual_gate_timeout", old)

        engine = Engine(settings=SETTINGS, repos=repos())
        wf = load_workflow_file(write_workflow(GATE_WF, name="bb-gate"))
        rid = engine.submit(wf, {}, application_id="default")
        self.addCleanup(lambda: repos().runs.delete(rid))

        def approve_row():
            return next((s for s in repos().steps.list_by_run(rid)
                         if s["name"] == "approve"), {})

        wait_until(lambda: "timed out" in (approve_row().get("message") or ""), timeout=20)
        row = repos().runs.get(rid)
        self.assertEqual(row["status"], "waiting",
                         f"a timed-out gate must keep the run waiting, got {row['status']}")
        step = approve_row()
        self.assertEqual(step["status"], "waiting")
        self.assertEqual(step["gate_deadline"], "")

        # The timeout did not close the gate: a late approval still finishes the release.
        self.assertTrue(engine.trigger_step(rid, "s", "approve"))
        wait_until(lambda: repos().runs.get(rid)["status"] == "success", timeout=20)


class TestSecurityHeaders(_Base):
    """BB-07."""

    def test_headers_present(self):
        r = self.client.get("/api/v1/system/health")
        self.assertEqual(r.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(r.headers.get("x-frame-options"), "SAMEORIGIN")
        self.assertTrue(r.headers.get("referrer-policy"))


class TestCorsPreflight(_Base):
    """BB-08."""

    def test_preflight_is_not_401(self):
        r = self.client.options("/api/v1/runs", headers={
            "Origin": "http://example.test",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        })
        self.assertIn(r.status_code, (200, 204),
                      f"CORS preflight answered {r.status_code}")
        self.assertIn("access-control-allow-headers", {k.lower() for k in r.headers})


class TestRoleListMembership(_Base):
    """BB-09."""

    def test_non_member_cannot_list_roles(self):
        # `other` is a member of `default` (registration does that) but not of OTHER_APP.
        # The header names an application it belongs to; the path names the victim.
        attacker = self._own_app_headers()
        r = self.client.get(f"/api/v1/applications/{OTHER_APP}/roles", headers=attacker)
        self.assertEqual(r.status_code, 403,
                         f"a non-member read another application's roles: {r.status_code} {r.text[:120]}")


class TestClientTokenMe(_Base):
    """BB-10."""

    def test_client_token_sees_only_its_own_application(self):
        app = self._own_app_headers()["X-Application-ID"]
        made = self.client.post(f"/api/v1/applications/{app}/clients",
                                headers=self._hdr(self.other, app),
                                json={"name": "bb-ci"})
        self.assertEqual(made.status_code, 201, made.text)
        creds = made.json()

        tok = self.client.post("/api/v1/auth/client-token", json={
            "client_id": creds["client_id"], "client_secret": creds["client_secret"]})
        self.assertEqual(tok.status_code, 200, tok.text)
        headers = {"Authorization": f"Bearer {tok.json()['access_token']}",
                   "X-Application-ID": app}

        me = self.client.get("/api/v1/auth/me", headers=headers)
        self.assertEqual(me.status_code, 200, me.text)
        body = me.json()
        self.assertEqual([a["id"] for a in body["apps"]], [app],
                         "a machine token must not see other applications")
        self.assertFalse(body["is_system_admin"])


class TestTimestampConsistency(_Base):
    """BB-11."""

    def test_created_and_started_share_a_timezone(self):
        write_workflow(WF_TEXT, name="bb-wf")
        engine = Engine(settings=SETTINGS, repos=repos())
        wf = load_workflow_file(write_workflow(WF_TEXT, name="bb-wf"))
        rid = engine.submit(wf, {}, application_id="default")
        self.addCleanup(lambda: repos().runs.delete(rid))
        wait_until(lambda: not engine.is_active(rid), timeout=20)

        row = repos().runs.get(rid)
        offsets = {v[-6:] for k, v in row.items()
                   if k.endswith("_at") and isinstance(v, str) and len(v) > 10}
        self.assertLessEqual(len(offsets), 1,
                             f"timestamps in one row use different offsets: {offsets}")


class TestDuplicateRelease(_Base):
    """BB-12."""

    def test_same_version_in_the_same_environment_is_rejected_while_running(self):
        write_workflow("""
name: bb-rel
stages:
  - name: s
    steps:
      - name: slow
        module: shell
        args: {cmd: "sleep 5"}
""", name="bb-rel")
        write_component("""
name: bb-comp
pipelines:
  - id: p1
    name: bb-rel
    env: prod
""", name="bb-comp")

        body = {"component": "bb-comp", "version": "9.9.9", "env": "prod"}
        first = self.client.post("/api/v1/releases", headers=self.admin, json=body)
        self.assertEqual(first.status_code, 201, first.text)
        second = self.client.post("/api/v1/releases", headers=self.admin, json=body)
        self.assertEqual(second.status_code, 409,
                         f"the same version started twice: {second.status_code} {second.text[:120]}")


class TestVersionReported(_Base):
    """BB-13."""

    def test_version_matches_the_package(self):
        ping = self.client.get("/api/v1/ping")
        self.assertEqual(ping.json()["version"], clearflight.__version__)
        health = self.client.get("/api/v1/system/health")
        self.assertEqual(health.json()["version"], clearflight.__version__)
        self.assertEqual(health.headers.get("x-clearflight-version"), clearflight.__version__)
        # No literal here: pinning "2.2.0" is the same mistake as the hardcoded version the
        # report filed (BB-13) -- it goes stale on every release. What matters is that the
        # three places agree and the value looks like a release. A pre-release suffix is part
        # of a release number (`1.0.0-beta`), so the shape allows one.
        self.assertRegex(clearflight.__version__, r"^\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?$")


class TestApiResponsesAreNotCacheable(_Base):
    """A cached 401 replayed after a successful sign-in looks exactly like "session expired"."""

    def test_api_answers_carry_no_store(self):
        ok = self.client.get("/api/v1/system/health")
        self.assertIn("no-store", ok.headers.get("cache-control", ""), ok.headers)

    def test_unauthorized_answers_are_not_cacheable(self):
        r = self._fresh_client().get("/api/v1/auth/me", headers={"Authorization": "Bearer bogus"})
        self.assertEqual(r.status_code, 401, r.text)
        self.assertIn("no-store", r.headers.get("cache-control", ""), r.headers)


class TestHealthFingerprint(_Base):
    """Observation item: the anonymous probe leaked the key fingerprint."""

    def test_anonymous_health_hides_the_key_fingerprint(self):
        health = self.client.get("/api/v1/system/health")
        self.assertIn("crypto", health.json())
        self.assertNotIn("key_id", health.json()["crypto"],
                         f"anonymous probe discloses key_id: {health.json()['crypto']}")
        self.assertNotIn("key_source", health.json()["crypto"])

    def test_authenticated_status_still_shows_it(self):
        r = self.client.get("/api/v1/credentials/status", headers=self.admin)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("key_id", r.json(), "troubleshooting lost the fingerprint")


class TestClientTokenOwnership(_Base):
    """C12: /auth/me reported the application named in the header, not the token's own."""

    def test_app_comes_from_the_token_not_the_header(self):
        app = self._own_app_headers()["X-Application-ID"]
        made = self.client.post(f"/api/v1/applications/{app}/clients",
                                headers=self._hdr(self.other, app),
                                json={"name": "c12-ci"})
        self.assertEqual(made.status_code, 201, made.text)
        creds = made.json()
        tok = self.client.post("/api/v1/auth/client-token", json={
            "client_id": creds["client_id"], "client_secret": creds["client_secret"]}).json()

        # Ask through another application's context: the answer must still be the token's own.
        me = self.client.get("/api/v1/auth/me", headers={
            "Authorization": f"Bearer {tok['access_token']}", "X-Application-ID": "default"})
        self.assertEqual(me.status_code, 200, me.text)
        self.assertEqual([a["id"] for a in me.json()["apps"]], [app])


class TestGatewayRewritesAuthorization(_Base):
    """Deployment finding: the fronting gateway replaces Authorization with its own JWT.

    Measured on the published instance: a 43-character session token arrived at the app as a
    379-character platform token, so every authenticated call 401'd even though the login had
    just succeeded.
    """

    def _session_token(self, username: str) -> str:
        reg = self.client.post("/api/v1/auth/register",
                               headers={"X-ClearFlight-Return-Token": "1"},
                               json={"username": username, "password": PASSWORD})
        self.assertEqual(reg.status_code, 201, reg.text)
        return reg.json()["token"]

    def test_token_on_alt_header_survives_a_rewritten_authorization(self):
        token = self._session_token("gw-user")
        r = self.client.get("/api/v1/auth/me", headers={
            "Authorization": "Bearer " + "E" * 379,     # what the gateway injects
            "X-ClearFlight-Token": token,
        })
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["username"], "gw-user")

    def test_a_rewritten_authorization_alone_is_still_rejected(self):
        r = self._fresh_client().get("/api/v1/auth/me",
                                     headers={"Authorization": "Bearer " + "E" * 379})
        self.assertEqual(r.status_code, 401, r.text)


class TestCancelConvergence(_Base):
    """A run that finished on its own must not be relabelled canceled afterwards."""

    def test_cancel_if_active_refuses_a_finished_run(self):
        engine = Engine(settings=SETTINGS, repos=repos())
        wf = load_workflow_file(write_workflow(WF_TEXT, name="bb-cancel-wf"))
        rid = engine.submit(wf, {}, application_id="default")
        self.addCleanup(lambda: repos().runs.delete(rid))
        wait_until(lambda: not engine.is_active(rid), timeout=20)

        self.assertFalse(repos().runs.cancel_if_active(rid, "late cancel"))
        self.assertEqual(repos().runs.get(rid)["status"], "success")


class TestReadyProbe(_Base):
    """/system/ready is anonymous: it answers "can I serve", not "how much data is there"."""

    def test_ready_does_not_report_inventory(self):
        checks = self.client.get("/api/v1/system/ready").json()["checks"]
        self.assertNotIn("counts", checks)
        self.assertNotIn("users", checks)
        self.assertIn("database", checks)


if __name__ == "__main__":
    unittest.main()
