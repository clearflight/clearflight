"""Manual trigger gate tests: a **declared** `trigger: manual` blocks on every entry point and
only runs after an explicit release; a step that declares no trigger runs automatically.

Covers three layers:
- Engine layer: a step that writes `trigger: manual` blocks, the run stays running/active, and
  after the trigger the step and its downstream continue and succeed.
- Declaration semantics: a step with no trigger does not wait, and a workflow-level
  `trigger: manual` makes every step that does not override it a gate.
- API layer: POST /runs/{id}/steps/{stage}/{step}/trigger releases the gate, and the removed
  `auto_approve_manual` field is rejected with an explanation instead of being ignored.
"""
from __future__ import annotations

import unittest

from clearflight.api.app import create_app
from clearflight.engine import Engine
from clearflight.schema import load_workflow_file

from _harness import SETTINGS, repos, wait_until, write_workflow  # noqa: E402


# Single-step manual gate: prep -> gate(manual) -> after (needs gate)
MANUAL_WF = """
name: api-manual
trigger: auto
stages:
  - name: build
    steps:
      - name: prep
        module: command
        args: { cmd: "echo prep" }
      - name: gate
        module: command
        args: { cmd: "echo gate" }
        trigger: manual
      - name: after
        module: command
        args: { cmd: "echo after" }
        needs: [gate]
"""

# No trigger anywhere: every step runs. Writing nothing is not an approval.
UNDECLARED_WF = """
name: mt-undeclared
stages:
  - name: build
    steps:
      - name: prep
        module: command
        args: { cmd: "echo prep" }
      - name: gate
        module: command
        args: { cmd: "echo gate" }
      - name: after
        module: command
        args: { cmd: "echo after" }
        needs: [gate]
"""

# Workflow-level gate: the default cascades to every step that does not override it.
WF_LEVEL_WF = """
name: mt-wf-level
trigger: manual
stages:
  - name: build
    steps:
      - name: first
        module: command
        args: { cmd: "echo first" }
      - name: auto-step
        module: command
        args: { cmd: "echo auto" }
        trigger: auto
        needs: [first]
"""


def _steps(run_id: str):
    return repos().steps.list_by_run(run_id)


def _status(run_id: str, name: str):
    for r in _steps(run_id):
        if r["name"] == name:
            return r["status"]
    return None


class TestManualGateEngine(unittest.TestCase):
    def test_manual_step_blocks_then_triggers(self):
        wf = load_workflow_file(write_workflow(MANUAL_WF, name="mt-eng"))
        engine = Engine(settings=SETTINGS, repos=repos())
        run_id = engine.submit(wf)

        # gate goes to manual (blocked), run is still active
        wait_until(lambda: _status(run_id, "gate") == "waiting", timeout=20)
        self.assertTrue(engine.is_active(run_id))
        # after has not run yet (gate not released)
        self.assertNotEqual(_status(run_id, "after"), "success")

        # Explicitly trigger gate
        self.assertTrue(engine.trigger_step(run_id, "build", "gate"))

        # Run finishes, both gate and after succeed
        wait_until(lambda: not engine.is_active(run_id), timeout=30)
        self.assertEqual(_status(run_id, "gate"), "success")
        self.assertEqual(_status(run_id, "after"), "success")
        self.assertEqual(repos().runs.get(run_id)["status"], "success")

    def test_manual_gate_state_cleaned_after_run(self):
        """After the run ends the manual gate state should be cleaned up, otherwise a long-lived
        service leaks memory."""
        wf = load_workflow_file(write_workflow(MANUAL_WF, name="mt-cleanup"))
        engine = Engine(settings=SETTINGS, repos=repos())
        run_id = engine.submit(wf)
        wait_until(lambda: _status(run_id, "gate") == "waiting", timeout=20)
        engine.trigger_step(run_id, "build", "gate")
        wait_until(lambda: not engine.is_active(run_id), timeout=30)
        # The gate state itself now lives in `step_runs` (approved_at / gate_deadline), so what
        # must not outlive the run is the in-process bookkeeping -- which is the leak this test
        # was written for. The gate Event dict it used to assert on does not exist any more.
        wait_until(lambda: engine._cancels == {} and engine._ctx_views == {}, timeout=5)
        self.assertEqual(engine._cancels, {})
        self.assertEqual(engine._ctx_views, {})
        self.assertEqual(engine._active_layers, {})

    def test_undeclared_trigger_runs_automatically(self):
        """Nothing written means auto: the step must not wait for a person."""
        wf = load_workflow_file(write_workflow(UNDECLARED_WF, name="mt-undeclared"))
        engine = Engine(settings=SETTINGS, repos=repos())
        run_id = engine.submit(wf)

        wait_until(lambda: not engine.is_active(run_id), timeout=30)
        self.assertEqual(_status(run_id, "gate"), "success")
        self.assertEqual(_status(run_id, "after"), "success")
        self.assertEqual(repos().runs.get(run_id)["status"], "success")

    def test_workflow_level_manual_gates_every_step_that_does_not_override(self):
        wf = load_workflow_file(write_workflow(WF_LEVEL_WF, name="mt-wf-level"))
        engine = Engine(settings=SETTINGS, repos=repos())
        run_id = engine.submit(wf)

        wait_until(lambda: _status(run_id, "first") == "waiting", timeout=20)
        self.assertNotEqual(_status(run_id, "auto-step"), "success")
        engine.trigger_step(run_id, "build", "first")
        # auto-step overrides the workflow trigger: after `first` is released the run finishes
        # without a second gate.
        wait_until(lambda: not engine.is_active(run_id), timeout=30)
        self.assertEqual(_status(run_id, "auto-step"), "success")
        self.assertEqual(repos().runs.get(run_id)["status"], "success")


class TestManualGateApi(unittest.TestCase):
    def test_trigger_endpoint(self):
        write_workflow(MANUAL_WF, name="api-manual")
        app = create_app(SETTINGS)
        from fastapi.testclient import TestClient
        with TestClient(app) as client:
            r = client.post("/api/v1/runs", json={"workflow": "api-manual"})
            self.assertEqual(r.status_code, 201, r.text)
            run_id = r.json()["id"]

            wait_until(lambda: _status(run_id, "gate") == "waiting", timeout=20)

            # Triggering a step that does not exist -> 404
            r404 = client.post(f"/api/v1/runs/{run_id}/steps/build/nope/trigger")
            self.assertEqual(r404.status_code, 404)

            # Triggering the real manual step -> 200
            r2 = client.post(f"/api/v1/runs/{run_id}/steps/build/gate/trigger")
            self.assertEqual(r2.status_code, 200, r2.text)
            self.assertTrue(r2.json()["triggered"])

            wait_until(lambda: repos().runs.get(run_id)["status"]
                       not in ("pending", "running", "waiting"), timeout=30)
            self.assertEqual(_status(run_id, "gate"), "success")
            self.assertEqual(_status(run_id, "after"), "success")

    def test_removed_auto_approve_field_is_rejected_with_a_reason(self):
        """A client that still sends the old switch must be told why, not silently obeyed."""
        write_workflow(MANUAL_WF, name="api-manual")
        app = create_app(SETTINGS)
        from fastapi.testclient import TestClient
        with TestClient(app) as client:
            r = client.post("/api/v1/runs",
                            json={"workflow": "api-manual", "auto_approve_manual": True})
            self.assertEqual(r.status_code, 422, r.text)
            self.assertIn("removed", r.text)
            self.assertIn("trigger: manual", r.text)


if __name__ == "__main__":
    unittest.main()
