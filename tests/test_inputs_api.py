"""inputs HTTP API tests: form spec, submit release, validation error envelope, trigger rejection.

Runs against the real FastAPI app (TestClient + lifespan), the same path the frontend uses:
- GET  /runs/{id}/input-forms                     pull every step that needs a form at once
- GET  /runs/{id}/steps/{stage}/{step}/inputs     field spec + submitted values for one step
- POST /runs/{id}/steps/{stage}/{step}/inputs     submit inputs (release the gate)
- POST /runs/{id}/steps/{stage}/{step}/trigger    must be rejected for a step with inputs
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, wait_until, write_workflow  # noqa: E402

from clearflight.api.app import create_app  # noqa: E402
from clearflight.repositories import bootstrap  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

# Three steps: two form gates with a fully automatic step in between, to prove downstream still runs
GATED = r"""
name: inputs-api
stages:
  - name: deploy
    steps:
      - name: confirm-release
        inputs:
          - key: version
            label: release version
            type: string
            required: true
            pattern: '^\d+\.\d+\.\d+$'
          - key: env
            type: choice
            choices: [staging, prod]
            default: staging
        module: command
        args:
          cmd: >-
            echo release={{ inputs['deploy/confirm-release'].version }}
            env={{ inputs['deploy/confirm-release'].env }}
      - name: record
        needs: [confirm-release]
        module: command
        args: { cmd: "echo recorded={{ inputs['deploy/confirm-release'].version }}" }
      - name: confirm-hotfix
        needs: [record]
        inputs:
          - key: version
            type: string
            required: true
        module: command
        args: { cmd: "echo hotfix={{ inputs['deploy/confirm-hotfix'].version }}" }
"""

write_workflow(GATED, name="inputs-api")

# A gate whose defaults are templates: they must be rendered against the run context (vars
# here), so the approval form comes pre-filled. The third field references an undefined step
# output and must degrade to an empty default rather than fail the form.
PRERENDER = r"""
name: inputs-prerender
vars:
  base_version: "2.1.0"
stages:
  - name: deploy
    steps:
      - name: confirm
        module: command
        inputs:
          - key: version
            type: string
            default: "{{ ctx.vars.base_version }}"
          - key: app
            type: string
            default: "{{ base_version }}"
          - key: missing
            type: string
            default: "{{ ctx.steps.nope.next_version }}"
        args: { cmd: "echo v={{ inputs.confirm.version }}" }
"""

write_workflow(PRERENDER, name="inputs-prerender")


class InputsApiCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.client.__exit__(None, None, None)
        finally:
            bootstrap(SETTINGS)

    def setUp(self):
        self._runs: list = []

    def tearDown(self):
        """Cleanup: cancel every run started by this case and wait until the engine really stops.

        Otherwise a worker blocked on a gate wakes up only after class-level teardown has
        closed the connection pool and hits "connection pool is closed" while writing
        (which shows up as a flaky failure).
        """
        from clearflight.engine import get_engine
        engine = get_engine()
        for rid in self._runs:
            try:
                self.client.post(f"/api/v1/runs/{rid}/cancel")
            except Exception:
                pass
        for rid in self._runs:
            try:
                wait_until(lambda r=rid: not engine.is_active(r), timeout=20)
            except Exception:
                pass

    # ------------------------------------------------------------ helpers

    def _start(self, workflow: str = "inputs-api") -> str:
        """Start a run and return its run_id.

        A step with inputs always gates; the other steps in this fixture declare nothing and
        therefore run without a manual trigger.
        """
        r = self.client.post("/api/v1/runs", json={
            "workflow": workflow,
            "params": {},
        })
        self.assertIn(r.status_code, (200, 201), r.text)
        rid = r.json()["id"]
        self._runs.append(rid)
        return rid

    def _await_status(self, run_id: str, step: str, status: str, timeout: float = 20):
        def _chk():
            for row in repos().steps.list_by_run(run_id):
                if row["name"] == step:
                    return row["status"] if row["status"] == status else None
            return None
        return wait_until(_chk, timeout=timeout)


class TestInputForms(InputsApiCase):
    def test_input_forms_lists_gated_steps(self):
        run_id = self._start()
        self._await_status(run_id, "confirm-release", "waiting")

        r = self.client.get(f"/api/v1/runs/{run_id}/input-forms")
        self.assertEqual(r.status_code, 200, r.text)
        forms = r.json()
        self.assertIsInstance(forms, list)
        keys = {(f["stage"], f["step"]) for f in forms}
        self.assertIn(("deploy", "confirm-release"), keys)
        self.assertIn(("deploy", "confirm-hotfix"), keys)
        # record has no inputs, so it must not show up in the form list
        self.assertNotIn(("deploy", "record"), keys)

        first = next(f for f in forms if f["step"] == "confirm-release")
        self.assertEqual([s["key"] for s in first["spec"]], ["version", "env"])
        self.assertEqual(first["spec"][1]["value"], "staging")  # default value delivered

    def test_input_defaults_rendered_from_context(self):
        run_id = self._start(workflow="inputs-prerender")
        self._await_status(run_id, "confirm", "waiting")

        r = self.client.get(f"/api/v1/runs/{run_id}/input-forms")
        self.assertEqual(r.status_code, 200, r.text)
        form = next(f for f in r.json() if f["step"] == "confirm")
        by_key = {s["key"]: s for s in form["spec"]}
        # ctx.vars.* and the flat var name both pre-fill from the run context
        self.assertEqual(by_key["version"]["value"], "2.1.0")
        self.assertEqual(by_key["app"]["value"], "2.1.0")
        # an undefined step output degrades to "no default", never a template error
        self.assertEqual(by_key["missing"]["value"], "")
        self.assertIsNone(by_key["missing"]["default"])

    def test_step_inputs_spec_and_values(self):
        run_id = self._start()
        self._await_status(run_id, "confirm-release", "waiting")

        r = self.client.get(f"/api/v1/runs/{run_id}/steps/deploy/confirm-release/inputs")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["stage"], "deploy")
        self.assertEqual(body["step"], "confirm-release")
        self.assertEqual([s["key"] for s in body["spec"]], ["version", "env"])
        self.assertEqual(body["values"], {})

        # After submitting, a re-read should return the values
        r = self.client.post(
            f"/api/v1/runs/{run_id}/steps/deploy/confirm-release/inputs",
            json={"values": {"version": "1.2.3", "env": "prod"}})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["values"], {"version": "1.2.3", "env": "prod"})

        r = self.client.get(f"/api/v1/runs/{run_id}/steps/deploy/confirm-release/inputs")
        self.assertEqual(r.json()["values"], {"version": "1.2.3", "env": "prod"})

    def test_unknown_step_404(self):
        run_id = self._start()
        self._await_status(run_id, "confirm-release", "waiting")
        r = self.client.get(f"/api/v1/runs/{run_id}/steps/deploy/nope/inputs")
        self.assertEqual(r.status_code, 404, r.text)


class TestSubmitInputs(InputsApiCase):
    def test_submit_releases_and_downstream_runs(self):
        run_id = self._start()
        self._await_status(run_id, "confirm-release", "waiting")

        r = self.client.post(
            f"/api/v1/runs/{run_id}/steps/deploy/confirm-release/inputs",
            json={"values": {"version": "2.0.0"}})
        self.assertEqual(r.status_code, 200, r.text)
        # The normalized result should fill in the missing env with its default
        self.assertEqual(r.json()["values"], {"version": "2.0.0", "env": "staging"})

        self._await_status(run_id, "record", "success", timeout=25)
        self._await_status(run_id, "confirm-hotfix", "waiting", timeout=25)

        # Each step stores its values in isolation
        ctx = repos().contexts
        self.assertEqual(ctx.inputs_by_step(run_id, "deploy", "confirm-release"),
                         {"version": "2.0.0", "env": "staging"})

        # Once the second gate is submitted the whole run succeeds
        r = self.client.post(
            f"/api/v1/runs/{run_id}/steps/deploy/confirm-hotfix/inputs",
            json={"values": {"version": "9.9.9"}})
        self.assertEqual(r.status_code, 200, r.text)
        wait_until(lambda: repos().runs.get(run_id)["status"] == "success", timeout=30)
        self.assertEqual(ctx.inputs_by_step(run_id, "deploy", "confirm-hotfix"),
                         {"version": "9.9.9"})
        self.assertEqual(ctx.inputs_by_step(run_id, "deploy", "confirm-release"),
                         {"version": "2.0.0", "env": "staging"})

    def test_validation_error_envelope(self):
        run_id = self._start()
        self._await_status(run_id, "confirm-release", "waiting")

        # version does not match the pattern
        r = self.client.post(
            f"/api/v1/runs/{run_id}/steps/deploy/confirm-release/inputs",
            json={"values": {"version": "not-a-version"}})
        self.assertEqual(r.status_code, 400, r.text)
        body = r.json()
        self.assertIn("error", body)
        self.assertIn("version", body["error"].get("details", {}).get("errors", {}))
        # The gate was not released
        for row in repos().steps.list_by_run(run_id):
            if row["name"] == "confirm-release":
                self.assertEqual(row["status"], "waiting")

    def test_missing_required_rejected(self):
        run_id = self._start()
        self._await_status(run_id, "confirm-release", "waiting")
        r = self.client.post(
            f"/api/v1/runs/{run_id}/steps/deploy/confirm-release/inputs",
            json={"values": {}})
        self.assertEqual(r.status_code, 400, r.text)

    def test_trigger_rejected_for_input_step(self):
        run_id = self._start()
        self._await_status(run_id, "confirm-release", "waiting")
        r = self.client.post(
            f"/api/v1/runs/{run_id}/steps/deploy/confirm-release/trigger")
        # A step with inputs must go through the submit API; trigger should be rejected (4xx)
        self.assertGreaterEqual(r.status_code, 400, r.text)


if __name__ == "__main__":
    unittest.main()
