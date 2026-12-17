"""Rerun gate consistency (regression for Phase-1 review issues 1 and 2).

Three guarantees:
1. A declared manual gate is recomputed on rerun — approvals are cleared and the step returns to
   manual waiting for a person, instead of being released by the rerun;
2. A step's roles gate applies to reruns too — both the target and the downstream steps pulled
   along must pass `check_step_roles`, same rule as the trigger endpoint;
3. The Control gate applies to reruns too — under block enforcement a rerun returns 422
   policy_violation, otherwise "have an old run -> rerun" is a fast lane around the rules.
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
from clearflight.logstore import read_all as _read_logs  # noqa: E402

PASSWORD = "CorrectHorse9"

MANUAL = """
name: rerun-gate-manual
stages:
  - name: uat
    steps:
      - name: sign-off
        module: shell
        args: {cmd: "echo approved"}
        trigger: manual
"""

ROLED = """
name: rerun-gate-roled
stages:
  - name: uat
    steps:
      - name: sign-off
        module: shell
        args: {cmd: "echo approved"}
        trigger: manual
        roles: [qa]
"""

PLAIN = """
name: rerun-gate-plain
stages:
  - name: build
    steps:
      - name: compile
        module: shell
        args: {cmd: "echo built"}
"""


def _clear_users() -> None:
    r = repos()
    for u in r.users.list():
        r.users.delete(u["id"])


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _clear_users()
        write_workflow(MANUAL, name="rerun-gate-manual")
        write_workflow(ROLED, name="rerun-gate-roled")
        write_workflow(PLAIN, name="rerun-gate-plain")
        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()
        cls.admin = cls._register("rerun-gate-admin")
        cls.dev = cls._register("rerun-gate-dev")
        cls.qa = cls._register("rerun-gate-qa")

        r = cls.client.post("/api/v1/applications/default/roles", headers=cls.admin,
                            json={"name": "qa", "display": "QA", "description": "acceptance owner"})
        assert r.status_code in (201, 409), r.text
        r = cls.client.put(
            f"/api/v1/applications/default/members/{cls.qa['uid']}/roles",
            headers=cls.admin, json={"roles": ["developer", "qa"]})
        assert r.status_code == 200, r.text

    @classmethod
    def tearDownClass(cls):
        try:
            cls.client.__exit__(None, None, None)
            # The Control template is global: if not deleted it leaks into later cases that run
            # in alphabetical file order
            cls.client = None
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

    def _start(self, who: dict, workflow: str) -> str:
        r = self.client.post("/api/v1/runs", headers=who, json={"workflow": workflow})
        self.assertEqual(r.status_code, 201, r.text)
        rid = r.json()["id"]
        self.addCleanup(lambda: repos().runs.delete(rid))
        return rid

    def _wait_manual(self, rid: str, step: str = "sign-off") -> None:
        wait_until(lambda: any(row["name"] == step and row["status"] == "waiting"
                               for row in repos().steps.list_by_run(rid)), timeout=15)

    def _rerun(self, rid: str, who: dict, stage: str = "uat", step: str = "sign-off"):
        return self.client.post(f"/api/v1/runs/{rid}/rerun", headers=who,
                                json={"stage": stage, "step": step})

    def _wait_rerun_done(self, rid: str, timeout: float = 25) -> None:
        """Wait for **this round** of the rerun to really wrap up.

        Checking `run.status == success` alone is not enough: a rerun first resets the
        target/downstream steps to pending and only then flips the run to running — in between,
        the run still carries the previous round's success, so `wait_until` returns
        immediately and the step rows read right after are still pending (flaky red).
        When the engine wraps up it writes a "Rerun finished" log that only appears at the end
        of this round, so use that as the anchor.
        """
        wait_until(lambda: any("Rerun finished" in (rec.get("message") or "")
                               for rec in _read_logs(rid, limit=500)),
                   timeout=timeout)

    def _cancel(self, rid: str) -> None:
        r = self.client.post(f"/api/v1/runs/{rid}/cancel", headers=self.admin)
        self.assertIn(r.status_code, (200, 202, 409), r.text)
        wait_until(lambda: (repos().runs.get(rid) or {}).get("status")
                   in ("canceled", "success", "failed"), timeout=20)


class TestRerunKeepsManualGate(_Base):
    def test_rerun_does_not_silently_approve(self):
        """Rerun after cancel: the step returns to manual and waits instead of succeeding
        directly."""
        rid = self._start(self.dev, "rerun-gate-manual")
        self._wait_manual(rid)
        self._cancel(rid)

        r = self._rerun(rid, self.dev)
        self.assertEqual(r.status_code, 202, r.text)
        self._wait_manual(rid)          # still needs a human to trigger it

        r = self.client.post(f"/api/v1/runs/{rid}/steps/uat/sign-off/trigger",
                             headers=self.dev)
        self.assertEqual(r.status_code, 200, r.text)
        wait_until(lambda: (repos().runs.get(rid) or {}).get("status") == "success",
                   timeout=20)

    def test_completed_run_re_gates_on_rerun(self):
        """Even a run that already passed its gate must earn the approval again: the rerun
        clears `approved_at` and the declared gate parks once more."""
        rid = self._start(self.dev, "rerun-gate-manual")
        self._wait_manual(rid)
        r = self.client.post(f"/api/v1/runs/{rid}/steps/uat/sign-off/trigger",
                             headers=self.dev)
        self.assertEqual(r.status_code, 200, r.text)
        wait_until(lambda: (repos().runs.get(rid) or {}).get("status") == "success",
                   timeout=20)

        r = self._rerun(rid, self.dev)
        self.assertEqual(r.status_code, 202, r.text)
        self._wait_manual(rid)
        r = self.client.post(f"/api/v1/runs/{rid}/steps/uat/sign-off/trigger",
                             headers=self.dev)
        self.assertEqual(r.status_code, 200, r.text)
        wait_until(lambda: (repos().runs.get(rid) or {}).get("status") == "success",
                   timeout=20)


class TestRerunRespectsStepRoles(_Base):
    def test_developer_cannot_rerun_roled_step(self):
        rid = self._start(self.qa, "rerun-gate-roled")
        self._wait_manual(rid)
        self._cancel(rid)

        r = self._rerun(rid, self.dev)
        self.assertEqual(r.status_code, 403, r.text)
        self.assertEqual(r.json()["error"]["code"], "forbidden")

    def test_qa_can_rerun_roled_step(self):
        rid = self._start(self.qa, "rerun-gate-roled")
        self._wait_manual(rid)
        self._cancel(rid)

        r = self._rerun(rid, self.qa)
        self.assertEqual(r.status_code, 202, r.text)
        self._wait_manual(rid)
        r = self.client.post(f"/api/v1/runs/{rid}/steps/uat/sign-off/trigger",
                             headers=self.qa)
        self.assertEqual(r.status_code, 200, r.text)

    def test_downstream_roles_are_checked_too(self):
        """Downstream steps pulled into the rerun are checked too when they declare roles — the
        upstream must not be a way around the downstream."""
        wf = """
name: rerun-gate-downstream
stages:
  - name: a
    steps:
      - name: first
        module: shell
        args: {cmd: "echo first"}
        trigger: auto
  - name: b
    needs: [a]
    steps:
      - name: sign-off
        module: shell
        args: {cmd: "echo approved"}
        trigger: manual
        roles: [qa]
"""
        write_workflow(wf, name="rerun-gate-downstream")
        rid = self._start(self.qa, "rerun-gate-downstream")
        # `roles: [qa]` holds even when the caller asks for auto-approval (DEF-015), so this run
        # only becomes the finished baseline for a rerun after QA releases its gate.
        self._wait_manual(rid)
        r = self.client.post(f"/api/v1/runs/{rid}/steps/b/sign-off/trigger", headers=self.qa)
        self.assertEqual(r.status_code, 200, r.text)
        wait_until(lambda: (repos().runs.get(rid) or {}).get("status") == "success",
                   timeout=20)

        r = self._rerun(rid, self.dev, stage="a", step="first")
        self.assertEqual(r.status_code, 403, r.text)     # also reruns sign-off (roles: qa)


class TestRerunPassesControlGate(_Base):
    def test_block_template_rejects_rerun(self):
        """Control in block mode rejects reruns too — otherwise a historical run is a fast
        lane."""
        rid = self._start(self.dev, "rerun-gate-plain")
        wait_until(lambda: (repos().runs.get(rid) or {}).get("status") == "success",
                   timeout=20)

        r = self.client.put("/api/v1/control/template", headers=self.admin, json={
            "name": "rerun gate",
            "rules": [{"id": "need-deploy", "type": "require_stage",
                       "name": "deploy", "severity": "error"}],
            "enforcement": "block",
        })
        self.assertEqual(r.status_code, 200, r.text)
        self.addCleanup(lambda: self.client.delete("/api/v1/control/template",
                                                   headers=self.admin))

        r = self._rerun(rid, self.dev, stage="build", step="compile")
        self.assertEqual(r.status_code, 422, r.text)
        err = r.json()["error"]
        self.assertEqual(err["code"], "policy_violation", r.text)

        # After deleting the template the same request should pass (confirm the rejection
        # really came from the gate, not some other 422)
        r = self.client.delete("/api/v1/control/template", headers=self.admin)
        self.assertEqual(r.status_code in (200, 204), True, r.text)
        r = self._rerun(rid, self.dev, stage="build", step="compile")
        self.assertEqual(r.status_code, 202, r.text)
        wait_until(lambda: (repos().runs.get(rid) or {}).get("status") == "success",
                   timeout=20)


if __name__ == "__main__":
    unittest.main()
