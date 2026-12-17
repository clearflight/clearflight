"""Role control for step approval gates: who may approve once `roles: [qa]` is set.

Background: by default every member can approve a manual step. But a gate like "UAT sign
off" cares about **who** approves, not whether somebody clicked. So:
- the step declares `roles` -> one of them must match (application admin and system
  administrator always pass)
- not declared -> any member (behaviour unchanged)

Roles themselves are defined per application (`application_roles`); a member can be both
developer and qa.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, wait_until, write_workflow  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from clearflight.api import deps as api_deps  # noqa: E402
from clearflight.api.app import create_app  # noqa: E402

PASSWORD = "CorrectHorse9"

GATED = """
name: role-gate
stages:
  - name: uat
    steps:
      - name: sign-off
        module: shell
        args: {cmd: "echo approved"}
        trigger: manual
        roles: [qa]
"""

OPEN = """
name: role-open
stages:
  - name: uat
    steps:
      - name: sign-off
        module: shell
        args: {cmd: "echo approved"}
        trigger: manual
"""

MIXED = """
name: role-mixed
stages:
  - name: uat
    steps:
      - name: sign-off
        module: shell
        args: {cmd: "echo approved"}
        trigger: manual
        roles: [qa]
      - name: confirm
        module: shell
        args: {cmd: "echo confirmed"}
        trigger: manual
        needs: [sign-off]
"""


def _clear_users() -> None:
    r = repos()
    for u in r.users.list():
        r.users.delete(u["id"])


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _clear_users()
        write_workflow(GATED, name="role-gate")
        write_workflow(OPEN, name="role-open")
        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()
        cls.admin = cls._register("role-admin")      # the first one -> default admin
        cls.dev = cls._register("role-dev")
        cls.qa = cls._register("role-qa")

        # admin creates the qa role and grants it to the qa user (developer stays the primary
        # role)
        # Roles belong to the application and the two test classes share the same database --
        # the second class sees the role created by the first
        r = cls.client.post("/api/v1/applications/default/roles", headers=cls.admin,
                            json={"name": "qa", "display": "QA", "description": "acceptance owner"})
        assert r.status_code in (201, 409), r.text
        r = cls.client.put(f"/api/v1/applications/default/members/{cls.qa['uid']}/roles",
                           headers=cls.admin, json={"roles": ["developer", "qa"]})
        assert r.status_code == 200, r.text

    @classmethod
    def tearDownClass(cls):
        try:
            cls.client.__exit__(None, None, None)
        finally:
            for limiter in (api_deps._RUN_LIMITER, api_deps._WRITE_LIMITER):
                limiter.reset()
            _clear_users()

    @classmethod
    def _register(cls, username: str) -> dict:
        r = cls.client.post("/api/v1/auth/register",
                            headers={"X-ClearFlight-Return-Token": "1"},
                            json={"username": username, "password": PASSWORD})
        assert r.status_code == 201, r.text
        body = r.json()
        return {"Authorization": f"Bearer {body['token']}", "uid": body["user"]["id"]}

    def _start_run(self, who: dict, workflow: str) -> str:
        r = self.client.post("/api/v1/runs", headers=who, json={"workflow": workflow})
        self.assertEqual(r.status_code, 201, r.text)
        rid = r.json()["id"]
        self.addCleanup(lambda: repos().runs.delete(rid))
        return rid

    def _wait_manual(self, rid: str, stage: str = "uat", step: str = "sign-off") -> None:
        def ready():
            for row in repos().steps.list_by_run(rid):
                if row["name"] == step and row["status"] == "waiting":
                    return True
            return False
        wait_until(ready, timeout=15)

    def _trigger(self, rid: str, who: dict, step: str = "sign-off"):
        return self.client.post(f"/api/v1/runs/{rid}/steps/uat/{step}/trigger",
                                headers=who)


class TestStepRoleGate(_Base):
    def test_developer_is_rejected_then_qa_can_approve(self):
        """A rejected attempt does not consume the gate -- QA can still approve in the same run."""
        rid = self._start_run(self.dev, "role-gate")
        self._wait_manual(rid)

        r = self._trigger(rid, self.dev)
        self.assertEqual(r.status_code, 403, r.text)
        err = r.json()["error"]
        self.assertIn("qa", err["message"])
        self.assertEqual(err["details"]["required"], ["qa"])
        self.assertIn("developer", err["details"]["yours"])

        r = self._trigger(rid, self.qa)
        self.assertEqual(r.status_code, 200, r.text)
        wait_until(lambda: (repos().runs.get(rid) or {}).get("status") == "success",
                   timeout=20)

    def test_admin_bypasses_role_check(self):
        rid = self._start_run(self.admin, "role-gate")
        self._wait_manual(rid)
        r = self._trigger(rid, self.admin)
        self.assertEqual(r.status_code, 200, r.text)

    def test_step_without_roles_stays_open(self):
        """A step without `roles`: any member can approve (regression guard)."""
        rid = self._start_run(self.dev, "role-open")
        self._wait_manual(rid)
        r = self._trigger(rid, self.dev)
        self.assertEqual(r.status_code, 200, r.text)

    def test_role_gate_holds_on_a_plain_submission(self):
        """DEF-015: a `roles: [qa]` step waits for an API submission with no extra field.

        There is no per-run switch that turns the gate into an automatic step, so the wait and
        the role check always happen.
        """
        r = self.client.post("/api/v1/runs", headers=self.dev, json={"workflow": "role-gate"})
        self.assertEqual(r.status_code, 201, r.text)
        rid = r.json()["id"]
        self.addCleanup(lambda: repos().runs.delete(rid))

        self._wait_manual(rid)
        self.assertEqual(self._trigger(rid, self.dev).status_code, 403)

    def test_plain_manual_step_waits_too(self):
        """A plain `trigger: manual` (no roles) is still a gate on an API submission: the
        absence of roles only means any member may release it."""
        r = self.client.post("/api/v1/runs", headers=self.dev, json={"workflow": "role-open"})
        self.assertEqual(r.status_code, 201, r.text)
        rid = r.json()["id"]
        self.addCleanup(lambda: repos().runs.delete(rid))

        self._wait_manual(rid)
        self.assertEqual(self._trigger(rid, self.dev).status_code, 200)
        wait_until(lambda: (repos().runs.get(rid) or {}).get("status") == "success",
                   timeout=20)

    def test_each_gate_in_the_same_run_is_released_on_its_own(self):
        """DEF-026: the two gates stay independent -- `roles` narrows *who* may release the
        first one, but it neither drags the plain sibling into the same gate nor waves the
        sibling through. Each parks in declaration order and is released by its own click."""
        write_workflow(MIXED, name="role-mixed")
        r = self.client.post("/api/v1/runs", headers=self.dev, json={"workflow": "role-mixed"})
        self.assertEqual(r.status_code, 201, r.text)
        rid = r.json()["id"]
        self.addCleanup(lambda: repos().runs.delete(rid))

        self._wait_manual(rid, step="sign-off")
        # While sign-off waits for QA, the plain gate has not been reached yet.
        for row in repos().steps.list_by_run(rid):
            if row["name"] == "confirm":
                self.assertNotEqual(row["status"], "waiting", row)

        self.assertEqual(self._trigger(rid, self.qa).status_code, 200)
        # The plain gate is a gate too: it waits for a member instead of running through.
        self._wait_manual(rid, step="confirm")
        self.assertEqual(self._trigger(rid, self.dev, step="confirm").status_code, 200)
        wait_until(lambda: (repos().runs.get(rid) or {}).get("status") == "success",
                   timeout=20)

    def test_inputs_endpoint_is_guarded_too(self):
        """A gate with inputs must be checked too -- otherwise "switch endpoints to bypass"."""
        wf = """
name: role-gate-inputs
stages:
  - name: uat
    steps:
      - name: sign-off
        module: debug
        trigger: manual
        roles: [qa]
        inputs:
          - key: reason
            type: string
            required: true
"""
        write_workflow(wf, name="role-gate-inputs")
        rid = self._start_run(self.dev, "role-gate-inputs")
        self._wait_manual(rid)

        r = self.client.post(f"/api/v1/runs/{rid}/steps/uat/sign-off/inputs",
                             headers=self.dev, json={"values": {"reason": "x"}})
        self.assertEqual(r.status_code, 403, r.text)

        r = self.client.post(f"/api/v1/runs/{rid}/steps/uat/sign-off/inputs",
                             headers=self.qa, json={"values": {"reason": "QA approved"}})
        self.assertEqual(r.status_code, 200, r.text)

    def test_validate_rejects_uppercase_role(self):
        """DEF-017: `[QA]` can never match a role (names are lowercase), so reject at load."""
        body = """
name: bad-role
stages:
  - name: uat
    steps:
      - name: sign-off
        module: debug
        trigger: manual
        roles: [QA]
"""
        r = self.client.post("/api/v1/workflows/validate", headers=self.dev,
                             json={"content": body})
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertFalse(data["valid"])
        self.assertTrue(any("QA" in e for e in data["errors"]), data)

    def test_validate_warns_undefined_role_and_exposes_fields(self):
        """DEF-017: a syntactically valid role that this app does not define is a warning,
        and the echoed step now carries roles/trigger."""
        body = """
name: role-auditor
stages:
  - name: uat
    steps:
      - name: sign-off
        module: debug
        trigger: manual
        roles: [auditor]
"""
        r = self.client.post("/api/v1/workflows/validate", headers=self.dev,
                             json={"content": body})
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertTrue(data["valid"], data)
        self.assertTrue(any("auditor" in w for w in data["warnings"]), data)
        step = data["workflow"]["stages"][0]["steps"][0]
        self.assertEqual(step["roles"], ["auditor"])
        self.assertEqual(step["trigger"], "manual")


class TestRoleManagement(_Base):
    def test_list_includes_builtin_and_custom(self):
        r = self.client.get("/api/v1/applications/default/roles", headers=self.dev)
        self.assertEqual(r.status_code, 200, r.text)
        by_name = {x["name"]: x for x in r.json()}
        self.assertTrue(by_name["admin"]["builtin"])
        self.assertTrue(by_name["developer"]["builtin"])
        self.assertFalse(by_name["qa"]["builtin"])
        self.assertEqual(by_name["qa"]["display"], "QA")
        self.assertEqual(by_name["qa"]["holders"], 1)

    def test_builtin_cannot_be_deleted(self):
        r = self.client.delete("/api/v1/applications/default/roles/admin", headers=self.admin)
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("built-in role", r.json()["error"]["message"])

    def test_role_in_use_cannot_be_deleted(self):
        r = self.client.delete("/api/v1/applications/default/roles/qa", headers=self.admin)
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("still hold this role", r.json()["error"]["message"])

    def test_duplicate_and_invalid_names(self):
        r = self.client.post("/api/v1/applications/default/roles", headers=self.admin,
                             json={"name": "qa"})
        self.assertEqual(r.status_code, 409, r.text)
        r = self.client.post("/api/v1/applications/default/roles", headers=self.admin,
                             json={"name": "QA Team"})
        self.assertEqual(r.status_code, 400, r.text)

    def test_developer_cannot_manage_roles(self):
        r = self.client.post("/api/v1/applications/default/roles", headers=self.dev,
                             json={"name": "release"})
        self.assertEqual(r.status_code, 403, r.text)

    def test_unknown_role_is_rejected(self):
        r = self.client.put(
            f"/api/v1/applications/default/members/{self.dev['uid']}/roles",
            headers=self.admin, json={"roles": ["developer", "nope"]})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("nope", r.json()["error"]["message"])

    def test_promote_and_demote_via_roles_endpoint(self):
        """Containing admin makes it an administrator; otherwise it falls back to developer and
        custom roles are cleared."""
        uid = self.dev["uid"]
        r = self.client.put(f"/api/v1/applications/default/members/{uid}/roles",
                            headers=self.admin, json={"roles": ["admin"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(sorted(r.json()["roles"]), ["admin"])
        self.assertEqual(repos().members.get("default", uid)["role"], "admin")

        r = self.client.put(f"/api/v1/applications/default/members/{uid}/roles",
                            headers=self.admin, json={"roles": ["developer"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["roles"], ["developer"])
        self.assertEqual(repos().members.get("default", uid)["role"], "developer")

    def test_last_admin_cannot_be_demoted(self):
        me = self.client.get("/api/v1/auth/me", headers=self.admin).json()
        r = self.client.put(f"/api/v1/applications/default/members/{me['id']}/roles",
                            headers=self.admin, json={"roles": ["developer"]})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("last administrator", r.json()["error"]["message"])

    def test_member_list_carries_roles(self):
        r = self.client.get("/api/v1/applications/default/members", headers=self.admin)
        self.assertEqual(r.status_code, 200, r.text)
        mine = next(m for m in r.json() if m["user_id"] == self.qa["uid"])
        self.assertEqual(mine["roles"], ["developer", "qa"])


if __name__ == "__main__":
    unittest.main()
