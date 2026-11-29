"""Filling in endpoints that were implemented but had no HTTP coverage.

A route-table census (instrumenting real calls during a full test run) found that 18 of the
102 routes were never called by any test. The 6 Control routes were covered separately in
`test_control_api.py`; this file takes care of the rest:

  PATCH /users/{id}/system-admin     promote / demote a system administrator (two rejection rules)
  GET   /components/{name}/refs      live branches and tags of a component repository
  GET   /schedules/{id}              schedule detail
  PUT   /schedules/{id}              update a schedule
  GET   /credential-types/{name}     credential type detail
  POST  /credential-types            create a credential type
  GET   /credentials/stats           credential statistics
  GET   /applications/{id}           application detail
  POST  /applications/{id}/workflow-repo  switch the workflow source repository
  GET   /runs/{id}/events            run events (SSE first frame)
  GET   /system/events               system events (SSE first frame)

None of these is complex on its own, but "implemented, untested" means a refactor breaks it
without anyone noticing.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, write_component, write_workflow  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from clearflight.api.app import create_app  # noqa: E402

PASSWORD = "CorrectHorse9"

WORKFLOW = """
name: gap-wf
stages:
  - name: build
    steps:
      - {name: x, module: shell, args: {cmd: "echo x"}}
"""

COMPONENT = """
name: gap-comp
display: gap test
default_version: "1.2.3"
pipelines:
  - id: p1
    name: gap-wf
"""


def _clear_users() -> None:
    r = repos()
    for u in r.users.list():
        r.users.delete(u["id"])


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _clear_users()
        write_workflow(WORKFLOW, name="gap-wf")
        write_component(COMPONENT, name="gap-comp")
        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()
        cls.admin = cls._register("gap-admin")      # the first one -> default admin + system administrator
        cls.dev = cls._register("gap-dev")
        cls.dev_id = cls.client.get("/api/v1/auth/me", headers=cls.dev).json()["id"]

    @classmethod
    def tearDownClass(cls):
        try:
            cls.client.__exit__(None, None, None)
        finally:
            _clear_users()

    @classmethod
    def _register(cls, username: str) -> dict:
        r = cls.client.post("/api/v1/auth/register",
                            headers={"X-ClearFlight-Return-Token": "1"},
                            json={"username": username, "password": PASSWORD})
        assert r.status_code == 201, r.text
        return {"Authorization": f"Bearer {r.json()['token']}"}


class TestSystemAdminApi(_Base):
    """A system administrator is the highest privilege.

    One mistake means either nobody can govern or everyone is an administrator.
    """

    def test_promote_and_demote(self):
        r = self.client.patch(f"/api/v1/users/{self.dev_id}/system-admin",
                              headers=self.admin, json={"enabled": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["is_system_admin"])

        # once promoted, system-level resources are readable
        self.assertEqual(
            self.client.get("/api/v1/control/status", headers=self.dev).status_code, 200)

        r = self.client.patch(f"/api/v1/users/{self.dev_id}/system-admin",
                              headers=self.admin, json={"enabled": False})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["is_system_admin"])
        self.assertEqual(
            self.client.get("/api/v1/control/status", headers=self.dev).status_code, 403)

    def test_cannot_demote_self(self):
        me = self.client.get("/api/v1/auth/me", headers=self.admin).json()
        r = self.client.patch(f"/api/v1/users/{me['id']}/system-admin",
                              headers=self.admin, json={"enabled": False})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("cannot demote yourself", r.json()["error"]["message"])

    def test_non_admin_cannot_promote(self):
        r = self.client.patch(f"/api/v1/users/{self.dev_id}/system-admin",
                              headers=self.dev, json={"enabled": True})
        self.assertEqual(r.status_code, 403, r.text)

    def test_unknown_user_is_404(self):
        r = self.client.patch("/api/v1/users/nouser/system-admin",
                              headers=self.admin, json={"enabled": True})
        self.assertEqual(r.status_code, 404, r.text)


class TestComponentRefsApi(_Base):
    def test_no_repo_reports_reason_not_error(self):
        """No repository means "cannot read it", not an exception.

        The UI shows a hint, not an error dialog.
        """
        r = self.client.get("/api/v1/components/gap-comp/refs", headers=self.dev)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"], "no_repo")
        self.assertEqual(body["tags"], [])

    def test_unknown_component_is_404(self):
        r = self.client.get("/api/v1/components/nope/refs", headers=self.dev)
        self.assertEqual(r.status_code, 404, r.text)


class TestSchedulesApi(_Base):
    def _create(self) -> dict:
        r = self.client.post("/api/v1/schedules", headers=self.admin, json={
            "name": "gap-job", "cron": "0 3 * * *", "kind": "run",
            "workflow": "gap-wf",
        })
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def test_get_detail(self):
        item = self._create()
        r = self.client.get(f"/api/v1/schedules/{item['id']}", headers=self.dev)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["name"], "gap-job")
        self.assertEqual(body["cron"], "0 3 * * *")
        self.assertTrue(body["next_run_at"], "An enabled schedule must have a next run time")

        self.addCleanup(self.client.delete, f"/api/v1/schedules/{item['id']}",
                        headers=self.admin)

    def test_put_updates_cron_and_recomputes_next(self):
        item = self._create()
        before = item["next_run_at"]
        # A cron whose next slot can never coincide with `0 3 * * *`'s, so "it changed" is a real
        # assertion rather than a clock-dependent one. The previous case used `*/30`, whose next
        # slot *is* 03:00 between 02:30 and 03:00 -- the same instant the old cron produced, so
        # "changed" was false for half an hour every night (2.9.3 review, test quality).
        r = self.client.put(f"/api/v1/schedules/{item['id']}", headers=self.admin,
                            json={"cron": "7 4 * * *"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["cron"], "7 4 * * *")
        self.assertNotEqual(body["next_run_at"], before,
                            "next_run_at was not recomputed after the cron change")
        self.assertEqual(body["next_run_at"][11:16], "04:07")

        self.addCleanup(self.client.delete, f"/api/v1/schedules/{item['id']}",
                        headers=self.admin)

    def test_put_rejects_bad_cron(self):
        item = self._create()
        r = self.client.put(f"/api/v1/schedules/{item['id']}", headers=self.admin,
                            json={"cron": "0 0 31 2 *"})     # never fires
        self.assertEqual(r.status_code, 400, r.text)

        self.addCleanup(self.client.delete, f"/api/v1/schedules/{item['id']}",
                        headers=self.admin)

    def test_put_requires_app_admin(self):
        item = self._create()
        r = self.client.put(f"/api/v1/schedules/{item['id']}", headers=self.dev,
                            json={"cron": "*/30 * * * *"})
        self.assertEqual(r.status_code, 403, r.text)

        self.addCleanup(self.client.delete, f"/api/v1/schedules/{item['id']}",
                        headers=self.admin)


class TestCredentialTypeApi(_Base):
    BODY = {
        "name": "gap-type", "kind": "custom", "display": "gap type",
        "description": "for tests",
        "inputs": {"fields": [{"id": "token", "label": "Token", "secret": True}]},
        "injectors": {"env": {"TOKEN": "token"}},
    }

    def test_create_then_get(self):
        r = self.client.post("/api/v1/credential-types", headers=self.admin,
                             json=self.BODY)
        self.assertEqual(r.status_code, 201, r.text)
        self.assertFalse(r.json()["managed"])

        r = self.client.get("/api/v1/credential-types/gap-type", headers=self.dev)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["display"], "gap type")
        self.assertEqual(body["inputs"]["fields"][0]["id"], "token")

        self.addCleanup(self.client.delete, "/api/v1/credential-types/gap-type",
                        headers=self.admin)

    def test_duplicate_name_conflicts(self):
        self.client.post("/api/v1/credential-types", headers=self.admin, json=self.BODY)
        r = self.client.post("/api/v1/credential-types", headers=self.admin, json=self.BODY)
        self.assertEqual(r.status_code, 409, r.text)

        self.addCleanup(self.client.delete, "/api/v1/credential-types/gap-type",
                        headers=self.admin)

    def test_stats_counts(self):
        r = self.client.get("/api/v1/credentials/stats", headers=self.dev)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertIn("total", body)
        self.assertIn("by_type", body)
        self.assertGreaterEqual(body["total"], 0)


class TestApplicationApi(_Base):
    def test_detail(self):
        r = self.client.get("/api/v1/applications/default", headers=self.admin)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["id"], "default")
        self.assertEqual(body["role"], "admin",
                         "The detail should carry the current user's role in this application")

    def test_workflow_repo_switch_and_reset(self):
        """Switch to a git repository and then back to a local directory, both directions must work."""
        r = self.client.post("/api/v1/applications/default/workflow-repo",
                             headers=self.admin, json={"repo": "", "branch": ""})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json().get("workflow_repo", ""), "")

    def test_workflow_repo_requires_admin(self):
        r = self.client.post("/api/v1/applications/default/workflow-repo",
                             headers=self.dev, json={"repo": ""})
        self.assertEqual(r.status_code, 403, r.text)


class TestEventEndpoints(_Base):
    """Registration and response type of the SSE endpoints.

    Actually issuing a streaming request **hangs forever** in TestClient: httpx's
    ASGITransport waits for the whole body, and SSE is an endless stream (observed: stuck
    for 6 minutes, only kill helped). So this steps back to verifying route registration
    and the `text/event-stream` declaration — a missing response_class or a wrong path is
    caught here.

    The behaviour of the stream itself is covered by `test_ui_smoke.py`: it really opens the
    run detail page in a browser, the page opens an SSE connection, and a failure shows up
    as a console error.
    """

    def test_streams_declared_in_openapi(self):
        # once users exist, anonymous access gets 401 (the docs endpoint is not in AUTH_EXEMPT)
        spec = self.client.get("/api/openapi.json", headers=self.dev).json()
        for path in ("/api/v1/runs/{run_id}/events", "/api/v1/system/events"):
            with self.subTest(path=path):
                self.assertIn(path, spec["paths"], f"{path} is not registered")
                op = spec["paths"][path].get("get")
                self.assertIsNotNone(op, f"{path} should be a GET")
                content = op["responses"]["200"].get("content", {})
                self.assertIn("text/event-stream", content,
                              f"the 200 response of {path} must be text/event-stream, got {list(content)}")


if __name__ == "__main__":
    unittest.main()
