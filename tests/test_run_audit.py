"""The run's own audit trail: who started it, who cancelled, who released a gate.

These are the human actions the run detail page has to show. They are also the ones most
likely to be forgotten: `submit_inputs` wrote an audit row through the HTTP middleware for
a long time (81 of them in one production run), which meant "who typed these values" was
only recoverable by matching a URL path.
"""
from __future__ import annotations

import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from _harness import SETTINGS, repos, wait_until, write_workflow  # noqa: E402

from clearflight.services.errors import NotFound  # noqa: E402
from clearflight.services.runs import RunService  # noqa: E402

PLAIN_WF = """
name: audit-plain
stages:
  - name: deploy
    steps:
      - {name: noop, module: debug, args: {msg: hi}}
"""

# A gate with no inputs: released by `POST .../trigger`
GATE_WF = """
name: audit-gate
trigger: auto
stages:
  - name: deploy
    steps:
      - name: gate
        module: debug
        trigger: manual
"""

# A gate that asks for values: released by `POST .../inputs`
INPUT_WF = """
name: audit-input
trigger: auto
stages:
  - name: deploy
    steps:
      - name: confirm
        module: debug
        trigger: manual
        inputs:
          - {key: version, label: Version, type: string, required: true}
          - {key: env, label: Env, type: choice, choices: [staging, prod], default: staging}
"""


def svc() -> RunService:
    return RunService(repos(), SETTINGS)


def _step_status(run_id: str, stage: str, step: str) -> str:
    for st in repos().stages.list_by_run(run_id):
        if st["name"] != stage:
            continue
        for row in (repos().steps.list_by_stage(st["id"]) or []):
            if row["name"] == step:
                return row["status"]
    return ""


class RunAuditTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        write_workflow(PLAIN_WF, name="audit-plain")
        write_workflow(GATE_WF, name="audit-gate")
        write_workflow(INPUT_WF, name="audit-input")

    def _create(self, workflow="audit-plain", actor="alice", source="user"):
        return svc().create(workflow=workflow, params={}, actor=actor,
                            actor_source=source)["id"]

    def _rows(self, run_id, **kw):
        return svc().audit(run_id, **kw)["items"]

    def _actions(self, run_id):
        return [r["action"] for r in self._rows(run_id)]

    # ------------------------------------------------------------ create

    def test_started_by_records_the_actor_and_its_source(self):
        run_id = self._create(actor="alice", source="user")
        row = next(r for r in self._rows(run_id) if r["action"] == "run.create")
        self.assertEqual(row["actor"], "alice")
        self.assertEqual(row["target_type"], "run")
        self.assertEqual(row["target_id"], run_id)
        self.assertEqual(row["details"]["workflow"], "audit-plain")
        # "clicked by a person" vs "fired by a schedule" — the name alone cannot tell
        self.assertEqual(row["details"]["actor_source"], "user")

    def test_schedule_source_is_visible(self):
        run_id = self._create(actor="nightly-release", source="schedule")
        row = next(r for r in self._rows(run_id) if r["action"] == "run.create")
        self.assertEqual(row["details"]["actor_source"], "schedule")

    # ------------------------------------------------------------ gate actions

    def test_approving_a_gate_writes_a_row(self):
        run_id = self._create("audit-gate")
        wait_until(lambda: _step_status(run_id, "deploy", "gate") == "waiting", timeout=20)
        self.assertTrue(svc().trigger_step(run_id, "deploy", "gate", actor="bob",
                                           request_id="req-1"))
        row = next(r for r in self._rows(run_id) if r["action"] == "run.approve")
        self.assertEqual(row["actor"], "bob")
        self.assertEqual(row["outcome"], "success")
        self.assertEqual(row["details"], {"stage": "deploy", "step": "gate"})

    def test_inputs_record_field_names_not_values(self):
        run_id = self._create("audit-input")
        wait_until(lambda: _step_status(run_id, "deploy", "confirm") == "waiting", timeout=20)
        svc().submit_inputs(run_id, "deploy", "confirm",
                            {"version": "1.2.3", "env": "prod"}, actor="carol",
                            request_id="req-2")
        row = next(r for r in self._rows(run_id) if r["action"] == "run.input")
        self.assertEqual(row["actor"], "carol")
        self.assertEqual(row["details"]["fields"], ["env", "version"])
        # Values stay in the run context; the audit trail must not keep a copy, because an
        # input called "token" is exactly what someone would type into an input box.
        self.assertNotIn("1.2.3", json.dumps(row["details"]))

    # ------------------------------------------------------------ query

    def test_orders_newest_first_and_scopes_to_the_run(self):
        # Park them on a gate: cancel() refuses a run that already reached a terminal status,
        # and a plain two-step workflow often finishes before the assertion (it did on CI).
        a = self._create(workflow="audit-gate")
        b = self._create(workflow="audit-gate")
        svc().cancel(a, actor="dave")
        self.assertEqual(self._actions(a)[0], "run.cancel")   # newest first
        self.assertIn("run.create", self._actions(a))
        self.assertNotIn("run.cancel", self._actions(b))      # the other run's rows stay out

    def test_paging_uses_the_before_cursor(self):
        run_id = self._create()
        for i in range(3):
            repos().audit.record(action="run.approve", actor="eve", target_type="run",
                                 target_id=run_id, details={"stage": "deploy", "step": f"s{i}"})
        first = svc().audit(run_id, limit=2)
        self.assertTrue(first["has_more"])
        second = svc().audit(run_id, limit=2, before_id=int(first["next_cursor"]))
        self.assertFalse({r["id"] for r in first["items"]} & {r["id"] for r in second["items"]})

    def test_unknown_run_is_404(self):
        with self.assertRaises(NotFound):
            svc().audit("ffffffffffff")

    def test_legacy_http_rows_are_matched_by_path(self):
        """Runs from before the handlers had audit calls only have the middleware row."""
        run_id = self._create()
        repos().audit.record(
            action=f"POST /api/v1/runs/{run_id}/steps/deploy/noop/inputs",
            actor="legacy-user", target_type="http", outcome="success")
        legacy = [r for r in self._rows(run_id) if r["target_type"] == "http"]
        self.assertEqual(len(legacy), 1)
        self.assertEqual(legacy[0]["actor"], "legacy-user")

    def test_rows_of_another_run_do_not_match(self):
        a = self._create()
        b = self._create()
        repos().audit.record(action="run.approve", actor="eve", target_type="run",
                             target_id=b, details={})
        self.assertNotIn("run.approve", self._actions(a))


if __name__ == "__main__":
    unittest.main()
