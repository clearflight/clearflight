"""A rerun is a new attempt: the workflow `timeout` must give it a fresh budget (2.15.2).

The reported case: an `all-features` run sat at its approval gate longer than `timeout: 1800`,
the run was terminated as `timed_out`, and rerunning the gate step looked accepted -- then the
run was dead again within two seconds. The deadline was still anchored to `runs.started_at`,
which is the *first* attempt's start, so the very first scheduler tick after the rerun found a
deadline hours in the past and killed it. Nothing had run.

What is pinned here:

1. a rerun of a timed-out run parks at its gate again and survives the tick that used to kill it;
2. the user can answer that gate and the pipeline finishes;
3. the new attempt still has a budget -- the timeout did not become a no-op;
4. `started_at` (and therefore `{{ now }}` on a rerun) stays the original value.
"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, wait_until, write_workflow  # noqa: E402

from clearflight.engine import Engine  # noqa: E402
from clearflight.schema import load_workflow_file  # noqa: E402


def _workflow(timeout: int) -> str:
    return f"""
name: rerun-after-timeout-{timeout}
timeout: {timeout}
trigger: auto
stages:
  - name: build
    steps:
      - name: compile
        module: command
        args: {{cmd: "echo build"}}
  - name: approval
    needs: [build]
    steps:
      - name: sign-off
        module: debug
        args: {{msg: "wait for a person"}}
        trigger: manual
        inputs:
          - key: note
            label: Note
            type: string
            required: true
  - name: deploy
    needs: [approval]
    steps:
      - name: ship
        module: command
        args: {{cmd: "echo ship"}}
"""


class RerunAfterTimeoutTestCase(unittest.TestCase):
    def _timed_out_run(self, timeout: int):
        """Run the workflow until the parked gate burns the whole budget."""
        wf = load_workflow_file(write_workflow(_workflow(timeout)))
        eng = Engine(settings=SETTINGS)
        run = eng.run_sync(wf, auto_approve_manual=False)
        self.assertEqual(run["status"], "timed_out", run["message"])
        return eng, wf, run["id"]

    def _parked_step(self, eng: Engine, run_id: str) -> dict:
        return wait_until(
            lambda: next((s for s in eng.repos.steps.list_by_run(run_id)
                          if s["name"] == "sign-off" and s["status"] == "manual"), None),
            timeout=10)

    def test_rerun_after_timeout_parks_and_completes(self):
        eng, wf, rid = self._timed_out_run(3)
        first_started = eng.repos.runs.get(rid)["started_at"]

        self.assertTrue(eng.submit_rerun(wf, rid, "approval", "sign-off", {}))
        step = self._parked_step(eng, rid)
        self.assertTrue(step["status"] == "manual")

        # The exact tick that used to kill the rerun: deadline = original start + 3s, hours in
        # the past by now. With the attempt clock it is the rerun's own start, so this is a
        # no-op instead of "Run timed out ... and was terminated".
        eng._advance(rid)
        run = eng.repos.runs.get(rid)
        self.assertEqual(run["status"], "running", run["message"])
        self.assertEqual(run["timed_out"], 0)

        eng.submit_inputs(rid, "approval", "sign-off", {"note": "CHG-20261105"})
        final = wait_until(lambda: (lambda r: r if r["status"] in
                                    ("success", "failed", "canceled", "timed_out") else None)(
            eng.repos.runs.get(rid)), timeout=30)
        self.assertEqual(final["status"], "success", final["message"])
        self.assertEqual(
            {s["name"]: s["status"] for s in eng.repos.steps.list_by_run(rid)},
            {"compile": "success", "sign-off": "success", "ship": "success"})

        # `started_at` is still the original execution's start: `{{ now }}` must reproduce it.
        after = eng.repos.runs.get(rid)
        self.assertEqual(after["started_at"], first_started)
        self.assertGreater(after["attempt_started_at"], first_started)

    def test_new_attempt_is_still_bounded_by_the_timeout(self):
        eng, wf, rid = self._timed_out_run(3)
        self.assertTrue(eng.submit_rerun(wf, rid, "approval", "sign-off", {}))
        self._parked_step(eng, rid)
        rerun_at = time.time()
        deadline = rerun_at + 12

        # Simulate the scheduler tick (the fallback driver does not keep a thread for a run
        # parked on an untimed gate, so nothing else would enforce the budget here).
        while time.time() < deadline:
            eng._advance(rid)
            if eng.repos.runs.get(rid)["status"] == "timed_out":
                break
            time.sleep(0.2)

        run = eng.repos.runs.get(rid)
        self.assertEqual(run["status"], "timed_out", "the new attempt still owes the budget")
        self.assertIn("timed out", run["message"])
        # Not the old bug: this took a fresh three seconds, it did not die instantly.
        self.assertGreaterEqual(time.time() - rerun_at, 2.0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
