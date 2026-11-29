"""Regressions for engine and schema boundary fixes (Phase-1 review issues 3, 6, 7, 10, 11).

3. the workflow total-timeout watchdog thread: it must exit immediately once the run
   finishes normally, must not append a "total timeout reached" error log to a
   finished run, and must not stay alive;
6. when evaluating `stage.when` fails, the run message must not contradict its status
   (failed while claiming "all stages succeeded");
7. rerunning after a workflow revision (steps shifted) must not delete history rows of
   steps that took no part in the rerun;
10. with `-` in step names, `_own_inputs` looking up by suffix picks up someone else's inputs;
11. `step.timeout` / `retries` lacked range validation (a negative value times out
    instantly, 1000 retries tie up a thread).
"""

from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, wait_until, write_workflow  # noqa: E402

from clearflight.engine import Engine  # noqa: E402
from clearflight.logstore import read_all  # noqa: E402
from clearflight.schema import WorkflowError, load_workflow_file  # noqa: E402

TIMEOUT_WF = """
name: edge-timeout
timeout: 3
stages:
  - name: s
    steps:
      - name: fast
        module: shell
        args: {cmd: "echo done"}
"""

STAGE_WHEN_ERROR = """
name: edge-stage-when
stages:
  - name: a
    steps:
      - name: ok
        module: shell
        args: {cmd: "echo a"}
  - name: b
    when: "1/0"
    steps:
      - name: never
        module: shell
        args: {cmd: "echo b"}
"""

# V1 -> V2: insert z before x, so x's index goes 0 -> 1
DRIFT_V1 = """
name: edge-drift
stages:
  - name: a
    steps:
      - name: x
        module: shell
        args: {cmd: "echo x1"}
      - name: y
        module: shell
        args: {cmd: "echo y1"}
"""

DRIFT_V2 = """
name: edge-drift
stages:
  - name: a
    steps:
      - name: z
        module: shell
        args: {cmd: "echo z2"}
      - name: x
        module: shell
        args: {cmd: "echo x2"}
      - name: y
        module: shell
        args: {cmd: "echo y2"}
"""


def _wf(text: str, name: str):
    return load_workflow_file(write_workflow(text, name=name))


def _step(rid: str, name: str) -> dict:
    row = next((r for r in repos().steps.list_by_run(rid) if r["name"] == name), None)
    assert row is not None, f"step {name} not found (deleted?)"
    return row


class _Base(unittest.TestCase):
    def _engine(self) -> Engine:
        eng = Engine(backend="local", settings=SETTINGS, repos=repos())
        self.addCleanup(eng.shutdown, False)
        return eng


class TestTimeoutWatchdogStopsWithRun(_Base):
    def test_no_timeout_noise_after_success(self):
        """Finishes in 0s + timeout: 3: after it ends there must be no watchdog left and no timeout log."""
        eng = self._engine()
        run = eng.run_sync(_wf(TIMEOUT_WF, "edge-timeout"), {})
        rid = run["id"]
        self.addCleanup(lambda: repos().runs.delete(rid))
        self.assertEqual(run["status"], "success", run.get("message"))

        thread_name = f"af-timeout-{rid}"
        # The watchdog wakes every second; 5s is plenty for it to exit
        wait_until(lambda: thread_name not in
                   {t.name for t in threading.enumerate()}, timeout=5)
        # Still no "timeout" log after passing the deadline (3s)
        time.sleep(3.2)
        msgs = [r.get("message") or "" for r in read_all(rid, limit=500)]
        self.assertFalse([m for m in msgs if "total timeout" in m and "reached" in m],
                         f"A finished run must not log a timeout: {msgs}")
        self.assertEqual((repos().runs.get(rid) or {}).get("status"), "success")


class TestFailureMessageMatchesStatus(_Base):
    def test_stage_when_error_message(self):
        """stage.when evaluation fails: the message must state the failure, not "all succeeded"."""
        eng = self._engine()
        run = eng.run_sync(_wf(STAGE_WHEN_ERROR, "edge-stage-when"), {})
        rid = run["id"]
        self.addCleanup(lambda: repos().runs.delete(rid))
        self.assertEqual(run["status"], "failed")
        self.assertNotIn("All stages succeeded", run.get("message") or "")
        self.assertIn("when evaluation failed", run.get("message") or "")

    def test_failed_always_has_a_failure_message(self):
        """Fallback: no failed run may carry the "all succeeded" wording."""
        eng = self._engine()
        run = eng.run_sync(_wf(STAGE_WHEN_ERROR, "edge-stage-when"), {})
        rid = run["id"]
        self.addCleanup(lambda: repos().runs.delete(rid))
        self.assertEqual(run["status"], "failed")
        self.assertTrue(run.get("message"), "A failed run must carry a failure reason")


class TestRerunKeepsOtherStepRows(_Base):
    def test_position_drift_does_not_delete_rows(self):
        """Rerunning x after a workflow revision.

        y's history row must remain, and x reuses its old row instead of creating
        a new one.
        """
        eng = self._engine()
        run = eng.run_sync(_wf(DRIFT_V1, "edge-drift-v1"), {})
        rid = run["id"]
        self.addCleanup(lambda: repos().runs.delete(rid))
        self.assertEqual(run["status"], "success", run.get("message"))
        self.assertEqual(_step(rid, "x").get("stdout"), "x1\n")
        self.assertEqual(_step(rid, "y").get("stdout"), "y1\n")
        before = {r["name"] for r in repos().steps.list_by_run(rid)}
        self.assertEqual(before, {"x", "y"})

        wf2 = _wf(DRIFT_V2, "edge-drift-v2")
        self.assertTrue(eng.submit_rerun(wf2, rid, "a", "x", {}), "Rerun submission failed")
        # A rerun resets the target first (stdout cleared), then wait for the new result
        wait_until(lambda: (_step(rid, "x").get("stdout") or "").strip() == "x2",
                   timeout=25)
        wait_until(lambda: (repos().runs.get(rid) or {}).get("status") == "success",
                   timeout=25)

        rows = repos().steps.list_by_run(rid)
        names = [r["name"] for r in rows]
        self.assertEqual(sorted(names), ["x", "y"],
                         f"Step rows that took no part in the rerun were deleted: {names}")
        self.assertFalse([n for n in names if names.count(n) > 1], "The same step produced two rows")
        # x produced a new result while y kept its previous one (this rerun skipped it)
        self.assertEqual(_step(rid, "x").get("stdout"), "x2\n")
        self.assertEqual(_step(rid, "y").get("stdout"), "y1\n")
        self.assertEqual(_step(rid, "x").get("status"), "success")


class TestOwnInputsMatchesExactStep(_Base):
    """With `-` in step names the lookup must not go by suffix.

        `a-b` and `b` in the same stage would otherwise collide.
        """

    WF = """
name: edge-own-inputs
stages:
  - name: s
    steps:
      - name: a-b
        inputs:
          - key: v
            type: string
            required: true
        module: shell
        args: {cmd: "echo a-b=[{{ inputs['s/a-b'].v }}]"}
      - name: b
        inputs:
          - key: v
            type: string
            required: true
        module: shell
        args: {cmd: "echo b=[{{ inputs['s/b'].v }}]"}
"""

    def test_dashed_step_name_does_not_steal_neighbour_input(self):
        eng = self._engine()
        wf = load_workflow_file(write_workflow(self.WF, name="edge-own-inputs"))
        rid = eng.submit(wf, auto_approve_manual=True)
        self.addCleanup(lambda: repos().runs.delete(rid))

        wait_until(lambda: all(r.get("status") == "manual"
                               for r in repos().steps.list_by_run(rid)
                               if r["name"] in ("a-b", "b"))
                   and len(repos().steps.list_by_run(rid)) >= 2, timeout=20)
        # Submit a-b first: its step_id is '<stage>-0-a-b', which also endswith '-b' --
        # before the fix, looking up b hit it first and used its value as b's input
        eng.submit_inputs(rid, "s", "a-b", {"v": "for-a-b"})
        eng.submit_inputs(rid, "s", "b", {"v": "for-b"})
        wait_until(lambda: not eng.is_active(rid), timeout=30)

        self.assertEqual((repos().runs.get(rid) or {}).get("status"), "success")
        stdout = {r["name"]: (r.get("stdout") or "")
                  for r in repos().steps.list_by_run(rid)}
        self.assertIn("a-b=[for-a-b]", stdout["a-b"])
        self.assertIn("b=[for-b]", stdout["b"], "b picked up someone else's input")


class TestSchemaBounds(unittest.TestCase):
    """Issue 11: range validation for timeout / retries (reject at load time, do not blow up once running)."""

    def _load(self, body: str):
        return load_workflow_file(
            write_workflow(f"name: edge-bounds\nstages:\n  - name: s\n    steps:\n{body}",
                           name="edge-bounds"))

    def test_negative_timeout_rejected(self):
        with self.assertRaises(WorkflowError):
            self._load("      - name: x\n        module: shell\n"
                       "        args: {cmd: 'echo'}\n        timeout: -1\n")
        with self.assertRaises(WorkflowError):
            self._load("      - name: x\n        module: shell\n"
                       "        args: {cmd: 'echo'}\n        timeout: 0\n")

    def test_positive_timeout_still_accepted(self):
        wf = self._load("      - name: x\n        module: shell\n"
                        "        args: {cmd: 'echo'}\n        timeout: 5\n")
        self.assertEqual(wf.stages[0].steps[0].timeout, 5)

    def test_retries_upper_bound(self):
        with self.assertRaises(WorkflowError):
            self._load("      - name: x\n        module: shell\n"
                       "        args: {cmd: 'echo'}\n        retries: 1000\n")
        wf = self._load("      - name: x\n        module: shell\n"
                        "        args: {cmd: 'echo'}\n        retries: 3\n")
        self.assertEqual(wf.stages[0].steps[0].retries, 3)


if __name__ == "__main__":
    unittest.main()
