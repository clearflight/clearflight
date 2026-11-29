"""Manual trigger gate tests: a step with trigger=manual blocks by default and only runs after
an explicit trigger.

Covers three layers:
- Engine layer: with auto_approve_manual=False a manual step blocks waiting for the trigger
  (the run stays running); after the trigger the step and its downstream continue and succeed.
- Default compatibility: with auto_approve_manual=True (the API/CLI/test default) a manual step
  still runs to completion automatically.
- API layer: POST /runs/{id}/steps/{stage}/{step}/trigger releases the gate.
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

# No trigger field at all: the step defaults to manual
# prep/after are explicitly auto; only gate has no trigger -> cascade defaults to manual, so it
# must block waiting for the trigger
DEFAULT_WF = """
name: mt-default
stages:
  - name: build
    steps:
      - name: prep
        module: command
        args: { cmd: "echo prep" }
        trigger: auto
      - name: gate
        module: command
        args: { cmd: "echo gate" }
      - name: after
        module: command
        args: { cmd: "echo after" }
        needs: [gate]
        trigger: auto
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
        run_id = engine.submit(wf, auto_approve_manual=False)

        # gate goes to manual (blocked), run is still active
        wait_until(lambda: _status(run_id, "gate") == "manual", timeout=20)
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
        run_id = engine.submit(wf, auto_approve_manual=False)
        wait_until(lambda: _status(run_id, "gate") == "manual", timeout=20)
        engine.trigger_step(run_id, "build", "gate")
        wait_until(lambda: not engine.is_active(run_id), timeout=30)
        # The gate state itself now lives in `step_runs` (approved_at / gate_deadline), so what
        # must not outlive the run is the in-process bookkeeping -- which is the leak this test
        # was written for. The gate Event dict it used to assert on does not exist any more.
        wait_until(lambda: engine._cancels == {} and engine._ctx_views == {}, timeout=5)
        self.assertEqual(engine._cancels, {})
        self.assertEqual(engine._ctx_views, {})
        self.assertEqual(engine._active_layers, {})

    def test_auto_approve_runs_manual_step(self):
        """With auto_approve_manual=True (the default) a manual step runs through as auto."""
        wf = load_workflow_file(write_workflow(MANUAL_WF, name="mt-auto"))
        engine = Engine(settings=SETTINGS, repos=repos())
        run_id = engine.submit(wf)  # auto_approve_manual defaults to True

        wait_until(lambda: not engine.is_active(run_id), timeout=30)
        self.assertEqual(_status(run_id, "gate"), "success")
        self.assertEqual(_status(run_id, "after"), "success")
        self.assertEqual(repos().runs.get(run_id)["status"], "success")

    def test_default_trigger_is_manual_without_approval(self):
        """No trigger field at all: the step defaults to manual and blocks when
        auto_approve=False; the upstream auto prep finishes first, the field-less gate stays in
        manual, and after the trigger the whole thing runs through."""
        wf = load_workflow_file(write_workflow(DEFAULT_WF, name="mt-default"))
        engine = Engine(settings=SETTINGS, repos=repos())
        run_id = engine.submit(wf, auto_approve_manual=False)
        wait_until(lambda: _status(run_id, "gate") == "manual", timeout=20)
        wait_until(lambda: _status(run_id, "prep") == "success", timeout=20)
        self.assertEqual(_status(run_id, "gate"), "manual")   # field-less step stays manual
        self.assertNotEqual(_status(run_id, "after"), "success")  # downstream not released
        engine.trigger_step(run_id, "build", "gate")
        wait_until(lambda: not engine.is_active(run_id), timeout=30)
        self.assertEqual(_status(run_id, "gate"), "success")
        self.assertEqual(_status(run_id, "after"), "success")
        self.assertEqual(repos().runs.get(run_id)["status"], "success")


class TestManualGateApi(unittest.TestCase):
    def test_trigger_endpoint(self):
        write_workflow(MANUAL_WF, name="api-manual")
        app = create_app(SETTINGS)
        from fastapi.testclient import TestClient
        with TestClient(app) as client:
            r = client.post("/api/v1/runs",
                            json={"workflow": "api-manual", "auto_approve_manual": False})
            self.assertEqual(r.status_code, 201, r.text)
            run_id = r.json()["id"]

            wait_until(lambda: _status(run_id, "gate") == "manual", timeout=20)

            # Triggering a step that does not exist -> 404
            r404 = client.post(f"/api/v1/runs/{run_id}/steps/build/nope/trigger")
            self.assertEqual(r404.status_code, 404)

            # Triggering the real manual step -> 200
            r2 = client.post(f"/api/v1/runs/{run_id}/steps/build/gate/trigger")
            self.assertEqual(r2.status_code, 200, r2.text)
            self.assertTrue(r2.json()["triggered"])

            wait_until(lambda: repos().runs.get(run_id)["status"]
                       not in ("pending", "running"), timeout=30)
            self.assertEqual(_status(run_id, "gate"), "success")
            self.assertEqual(_status(run_id, "after"), "success")


if __name__ == "__main__":
    unittest.main()
