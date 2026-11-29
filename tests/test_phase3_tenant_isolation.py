"""Tenant isolation, audit, credential permissions and event stream.

Each case crosses one boundary that must stay closed:

| # | Case | What it guards against |
| --- | --- | --- |
| 1 | `TestRunOwnership` | Reading logs / context / artifacts / snapshot / forms across tenants |
| 1 | `test_write_ops_reject_foreign_run` | Cancel / rerun / delete / trigger across tenants |
| 2 | `test_sse_rejects_foreign_run` | Subscribing to single-run SSE across tenants |
| 3 | `TestAuditScope` | Any member browsing the platform-wide audit trail |
| 4 | `test_secret_in_query_is_masked` | Tenant secret / token in audit details |
| 5 | `TestEventScope` | Global SSE delivers to all; one subscription sees every tenant |
| 6 | `TestCredentialPermissions` | An ordinary developer writing credentials / global types |
| 12 | `test_type_update_reports_impact` | No trace of the impact of a global type change |
"""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, wait_until, write_workflow  # noqa: E402

from clearflight import events  # noqa: E402
from clearflight.api.app import create_app  # noqa: E402
from clearflight.engine import Engine  # noqa: E402
from clearflight.schema import load_workflow_file  # noqa: E402
from clearflight.services.errors import NotFound  # noqa: E402
from clearflight.services.runs import RunService  # noqa: E402

PASSWORD = "CorrectHorse9"
VICTIM_APP = "770000000000001"
VICTIM_SECRET = "victim-app-secret"

WORKFLOW = """
name: p3-wf
stages:
  - name: s
    steps:
      - name: x
        module: shell
        args: {cmd: "echo hello-p3"}
"""

TYPE_BODY = {
    "name": "p3-tenant-type",
    "kind": "custom",
    "display": "P3 type",
    "inputs": {"fields": [
        {"id": "password", "label": "password", "type": "string", "secret": True},
    ]},
    "injectors": {"env": {"P3_TOKEN": "{{ password }}"}},
}


def _clear_users() -> None:
    r = repos()
    for u in r.users.list():
        r.users.delete(u["id"])


class _ApiCase(unittest.TestCase):
    """Shared HTTP identities: owner (system administrator + default admin) / dev
    (developer)."""

    @classmethod
    def setUpClass(cls):
        _clear_users()
        write_workflow(WORKFLOW, name="p3-wf")
        from fastapi.testclient import TestClient

        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()
        cls.owner = cls._register("p3-owner")
        cls.dev = cls._register("p3-dev")
        r = cls.client.post("/api/v1/applications", headers=cls.owner,
                            json={"id": VICTIM_APP, "name": "victim application",
                                  "secret": VICTIM_SECRET})
        assert r.status_code in (201, 409), r.text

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

    # ------------------------------------------------------------------ helpers

    def _run_in(self, app_id: str = VICTIM_APP) -> str:
        """Run once inside the given application (through the engine directly, so it needs no
        workflow directory configured)."""
        engine = Engine(settings=SETTINGS, repos=repos())
        wf = load_workflow_file(write_workflow(WORKFLOW, name="p3-wf"))
        rid = engine.submit(wf, {}, application_id=app_id)
        self.addCleanup(lambda: repos().runs.delete(rid))
        wait_until(lambda: not engine.is_active(rid), timeout=30)
        return rid

    def _victim_headers(self) -> dict:
        return {**self.owner, "X-Application-ID": VICTIM_APP,
                "X-Application-Secret": VICTIM_SECRET}

    def _dev_headers(self, app_id: str = "default") -> dict:
        return {**self.dev, "X-Application-ID": app_id}


class TestRunOwnership(_ApiCase):
    """Fetching run data by run_id directly must verify ownership."""

    READ_PATHS = (
        "/api/v1/runs/{rid}/logs",
        "/api/v1/runs/{rid}/logs/download",
        "/api/v1/runs/{rid}/context",
        "/api/v1/runs/{rid}/context/x",
        "/api/v1/runs/{rid}/artifacts",
        "/api/v1/runs/{rid}/workflow",
        "/api/v1/runs/{rid}/input-forms",
        "/api/v1/runs/{rid}/steps/s/x/inputs",
    )

    def test_read_endpoints_reject_foreign_run(self):
        rid = self._run_in()
        for tpl in self.READ_PATHS:
            r = self.client.get(tpl.format(rid=rid), headers=self._dev_headers())
            self.assertEqual(r.status_code, 404,
                             f"{tpl} should be 404, actual {r.status_code}: {r.text[:120]}")
            self.assertNotIn("hello-p3", r.text, f"{tpl} leaked run content")

    def test_own_app_member_still_reads(self):
        """The fix must not block legitimate reads inside the same application."""
        rid = self._run_in(VICTIM_APP)
        r = self.client.get(f"/api/v1/runs/{rid}/logs", headers=self._victim_headers())
        self.assertEqual(r.status_code, 200, r.text[:200])
        self.assertIn("hello-p3", " ".join(i.get("message", "") for i in r.json()["items"]))

    def test_detail_and_cancel_agree(self):
        """When detail returns 404, cancel/rerun/delete must 404 as well — one cannot block
        while another does not."""
        rid = self._run_in()
        svc = RunService(repos(), application_id="default")
        for name, call in (
            ("cancel", lambda: svc.cancel(rid)),
            ("rerun", lambda: svc.rerun(rid, "s", "x")),
            ("rerun_plan", lambda: svc.rerun_plan(rid, "s", "x")),
            ("delete", lambda: svc.delete(rid)),
            ("trigger", lambda: svc.trigger_step(rid, "s", "x")),
            ("submit_inputs", lambda: svc.submit_inputs(rid, "s", "x", {})),
            ("logs", lambda: svc.logs(rid)),
            ("context", lambda: svc.context(rid)),
            ("context_key", lambda: svc.context_key(rid, "x")),
            ("artifacts", lambda: svc.artifacts(rid)),
            ("artifact_file", lambda: svc.artifact_file(rid, "a.txt")),
            ("artifact_preview", lambda: svc.artifact_preview(rid, "a.txt")),
            ("step_inputs", lambda: svc.step_inputs(rid, "s", "x")),
            ("input_forms", lambda: svc.input_forms(rid)),
            ("step_roles", lambda: svc.step_roles(rid, "s", "x")),
            ("assert_run", lambda: svc.assert_run(rid)),
        ):
            with self.assertRaises(NotFound, msg=f"{name} did not verify run ownership"):
                call()
        # The `snapshot()` contract is Optional: missing / not in the current application both
        # return None
        self.assertIsNone(svc.snapshot(rid), "a cross-tenant snapshot should return no content")
        # It really is still there
        self.assertIsNotNone(repos().runs.get(rid), "a cross-tenant delete must not really delete")

    def test_sse_rejects_foreign_run(self):
        rid = self._run_in()
        calls = []
        real = __import__("clearflight.api.routers.runs", fromlist=["new_queue"]).new_queue

        def spy(run_id=None, application_id=None):
            calls.append((run_id, application_id))
            raise RuntimeError("probe")

        import clearflight.api.routers.runs as runs_router
        runs_router.new_queue = spy
        try:
            r = self.client.get(f"/api/v1/runs/{rid}/events", headers=self._dev_headers())
            code = r.status_code
        except Exception:      # noqa: BLE001 - raised by the probe
            code = 500
        finally:
            runs_router.new_queue = real
        self.assertEqual(code, 404, "a cross-tenant SSE subscription should be 404")
        self.assertEqual(calls, [], "a rejected subscription must not open a queue")


class TestAuditScope(_ApiCase):
    def _write_in_victim_app(self) -> None:
        self.client.post("/api/v1/credentials", headers=self._victim_headers(),
                         json={"name": "p3-audit-cred", "type": "basic",
                               "inputs": {"user": "u", "password": "p3-pass-1234"}})

    def test_member_only_sees_own_app(self):
        self._write_in_victim_app()
        page = self.client.get("/api/v1/system/audit?limit=200",
                               headers=self._dev_headers())
        self.assertEqual(page.status_code, 200)
        apps = {it.get("application_id") for it in page.json()["items"]}
        self.assertNotIn(VICTIM_APP, apps, f"an ordinary member saw another application: {apps}")

        # The system administrator still gets everything
        allp = self.client.get("/api/v1/system/audit?limit=200", headers=self.owner)
        apps_all = {it.get("application_id") for it in allp.json()["items"]}
        self.assertIn(VICTIM_APP, apps_all,
                      f"the system administrator should see everything: {apps_all}")

    def test_secret_in_query_is_masked(self):
        rid = self._run_in()
        # One write operation with the tenant secret in the query string (SSE / downloads
        # cannot carry custom headers, this is the official fallback)
        self.client.post(
            f"/api/v1/runs/{rid}/cancel?application_id={VICTIM_APP}"
            f"&application_secret={VICTIM_SECRET}",
            headers=self._victim_headers())

        page = self.client.get("/api/v1/system/audit?limit=200&action=POST%20/api/v1/runs/"
                               f"{rid}/cancel", headers=self.owner)
        items = page.json()["items"]
        self.assertTrue(items, "did not find this audit entry")
        blob = str(items[0].get("details"))
        self.assertNotIn(VICTIM_SECRET, blob,
                         f"the secret went into the audit in plaintext: {blob}")
        self.assertIn("application_secret=***", blob)


class TestCredentialPermissions(_ApiCase):
    def test_developer_cannot_write_credentials(self):
        for method, url, body in (
            ("POST", "/api/v1/credentials",
             {"name": "p3-dev-cred", "type": "basic",
              "inputs": {"user": "u", "password": "p3-pass-1234"}}),
            ("POST", "/api/v1/credentials/whatever", {"description": "x"}),
            ("DELETE", "/api/v1/credentials/whatever", None),
        ):
            r = self.client.request(method, url, headers=self.dev, json=body)
            self.assertEqual(r.status_code, 403,
                             f"{method} {url} should be 403, actual {r.status_code}")

    def test_developer_cannot_write_credential_types(self):
        """The type table is global: if an ordinary member of one application changes it, every
        tenant is affected."""
        for method, url, body in (
            ("POST", "/api/v1/credential-types",
             {"name": "p3-dev-type", "inputs": {"fields": [
                 {"id": "p", "label": "p", "type": "string", "secret": True}]}}),
            ("POST", "/api/v1/credential-types/ssh", {"description": "hijack"}),
            ("DELETE", "/api/v1/credential-types/ssh", None),
        ):
            r = self.client.request(method, url, headers=self.dev, json=body)
            self.assertEqual(r.status_code, 403,
                             f"{method} {url} should be 403, actual {r.status_code}")

    def test_system_admin_can_manage_types_and_read_is_member_level(self):
        r = self.client.post("/api/v1/credential-types", headers=self.owner, json=TYPE_BODY)
        self.assertIn(r.status_code, (201, 409), r.text)
        # Reads stay member-level: the run detail page uses them to render field descriptions
        self.assertEqual(
            self.client.get("/api/v1/credential-types", headers=self.dev).status_code, 200)

    def test_type_update_reports_impact(self):
        """Updating the fields of a global type must leave a trace of "how many credentials
        were affected"."""
        self.client.post("/api/v1/credential-types", headers=self.owner, json=TYPE_BODY)
        self.client.post("/api/v1/credentials", headers=self.owner,
                         json={"name": "p3-impact-cred", "type": TYPE_BODY["name"],
                               "inputs": {"password": "p3-impact-secret"}})
        r = self.client.post(f"/api/v1/credential-types/{TYPE_BODY['name']}",
                             headers=self.owner,
                             json={"injectors": {"env": {"P3_TOKEN": "{{ password }}"}}})
        self.assertEqual(r.status_code, 200, r.text[:200])

        rows = repos().audit.page(action="credential_type.update", limit=5)["items"]
        hit = [x for x in rows if x.get("target_id")]
        self.assertTrue(hit, "no audit entry was left")
        details = hit[0].get("details") or {}
        self.assertGreaterEqual(int(details.get("affected_credentials") or 0), 1,
                                f"the impact was not recorded: {details}")


class TestEventScope(unittest.TestCase):
    """The global event stream is delivered per application (no HTTP; checks the delivery table
    directly)."""

    def test_publish_is_scoped_by_application(self):
        loop = asyncio.new_event_loop()
        prev_loop = events._loop
        events.bind_loop(loop)
        rid_a, rid_b = "aaaa11112222", "bbbb33334444"
        q_a = events.new_queue(None, "app-a")
        q_b = events.new_queue(None, "app-b")
        q_all = events.new_queue(None, None)      # cross-tenant channel
        try:
            events.bind_run(rid_a, "app-a")
            events.bind_run(rid_b, "app-b")
            events.publish({"run_id": rid_a, "type": "run"})
            loop.run_until_complete(asyncio.sleep(0))

            self.assertEqual(q_a.qsize(), 1, "this application received nothing")
            self.assertEqual(q_b.qsize(), 0,
                             "**cross-tenant leak**: application B received A's event")
            self.assertEqual(q_all.qsize(), 1, "the cross-tenant channel should receive everything")

            events.publish({"run_id": rid_b, "type": "run"})
            loop.run_until_complete(asyncio.sleep(0))
            self.assertEqual(q_a.qsize(), 1, "A should not receive B's events")
            self.assertEqual(q_b.qsize(), 1)
            self.assertEqual(q_all.qsize(), 2)
        finally:
            events.drop_queue(q_a, None, "app-a")
            events.drop_queue(q_b, None, "app-b")
            events.drop_queue(q_all, None, None)
            events.unbind_run(rid_a)
            events.unbind_run(rid_b)
            events.bind_loop(prev_loop)
            loop.close()

    def test_unknown_run_fails_closed(self):
        """A run whose tenant cannot be resolved: deliver to no in-application subscriber
        (better to under-deliver than to cross tenants)."""
        loop = asyncio.new_event_loop()
        prev_loop = events._loop
        events.bind_loop(loop)
        q = events.new_queue(None, "app-a")
        try:
            events.publish({"run_id": "ffff00001111", "type": "run"})
            loop.run_until_complete(asyncio.sleep(0))
            self.assertEqual(q.qsize(), 0)
        finally:
            events.drop_queue(q, None, "app-a")
            events.bind_loop(prev_loop)
            loop.close()


if __name__ == "__main__":
    unittest.main()
