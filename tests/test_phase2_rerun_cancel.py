"""Phase-2 review regression: rerun / approval / cancel under concurrency.

These 8 cases are all intermediate states that show up when "the same run record is touched by
several people through several entry points at once". Each case guards one of them; breaking it
turns red.

| # | Case | What it guards against |
| --- | --- | --- |
| 1 | `test_trigger_on_finished_run_*` | Triggering a dead run -> the gate is released (bypass) |
| 2 | `test_rerun_cancelled_steps_are_terminal` | Rerun canceled -> step stuck in pending |
| 3 | `test_reap_stale_covers_manual_step` | Restart reap misses manual -> stuck "waiting" |
| 4 | `test_quota_enforced_under_concurrency` | Concurrent submissions break through max_active_runs |
| 5 | `test_cancel_rejects_all_terminal_statuses` | cancel rewrites the finished_at of timed_out |
| 6 | `test_cancel_before_step_rows_exist` | stage canceled but 0 step rows |
| 7 | `test_rerun_backfill_is_logged` | The prefill cannot be told from old values |
| 8 | `test_submit_inputs_rejects_non_waiting_step` | Submitting inputs to a finished step |
"""

from __future__ import annotations

import sys
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, wait_until, write_workflow  # noqa: E402

from clearflight.core.security import SecurityError  # noqa: E402
from clearflight.engine import TERMINAL, Engine, InputError  # noqa: E402
from clearflight.logstore import read_all  # noqa: E402
from clearflight.schema import load_workflow_file  # noqa: E402
from clearflight.services.errors import Conflict  # noqa: E402
from clearflight.services.runs import RunService  # noqa: E402

# Gate: manual trigger
GATE_WF = """
name: p2-gate
stages:
  - name: s
    steps:
      - name: gate
        module: shell
        args: {cmd: "echo approved"}
        trigger: manual
"""

# Rerun + cancel: one slow step with one downstream
SLOW_WF = """
name: p2-rerun-cancel
stages:
  - name: build
    steps:
      - name: slow
        module: shell
        args: {cmd: "sleep 5"}
      - name: after
        module: shell
        args: {cmd: "echo done"}
        needs: [slow]
"""

# Gate with inputs: uses "fill in the form and submit" semantics, still waits under
# auto_approve
INPUT_WF = """
name: p2-inputs
stages:
  - name: s
    steps:
      - name: approve
        inputs:
          - key: reason
            type: string
            required: true
        module: shell
        args: {cmd: "echo reason={{ inputs['s/approve'].reason }}"}
      - name: nap
        needs: [approve]
        module: shell
        args: {cmd: "sleep 5"}
"""

QUOTA_WF = """
name: p2-quota
stages:
  - name: s
    steps:
      - name: nap
        module: shell
        args: {cmd: "sleep 10"}
"""


class _Case(unittest.TestCase):
    def setUp(self):
        self.engine = Engine(settings=SETTINGS, repos=repos())
        self._runs = []

    def tearDown(self):
        for rid in self._runs:
            try:
                if self.engine.is_active(rid):
                    self.engine.cancel(rid)
                    wait_until(lambda: not self.engine.is_active(rid), timeout=15)
            except Exception:
                pass
            try:
                repos().runs.delete(rid)
            except Exception:
                pass

    # ---------------------------------------------------------------- helpers

    def _submit(self, wf, params=None, **kw):
        rid = self.engine.submit(wf, params or {}, **kw)
        self._runs.append(rid)
        return rid

    def _finish(self, rid, timeout=20):
        """Wait until the run is really over.

        `is_active()` is in-memory and is cleared in the driver's `finally`, which runs *after*
        the closing writes but *before* another thread that asked for a cancel is guaranteed to
        have observed them. Waiting on it alone therefore returns while a gate can still be
        `manual` in the database -- on a busy runner that produced one red CI leg out of eight.
        Wait for the row the assertions actually read.
        """
        wait_until(lambda: (repos().runs.get(rid) or {}).get("status") in TERMINAL,
                   timeout=timeout)

    def _step(self, rid, name):
        rows = [r for r in repos().steps.list_by_run(rid) if r["name"] == name]
        return rows[0] if rows else None

    def _wait_step(self, rid, name, status, timeout=20):
        return wait_until(
            lambda: (self._step(rid, name) or {}).get("status") == status,
            timeout=timeout)

    def _logs(self, rid):
        return " ".join(r.get("message", "") for r in read_all(rid))


# ------------------------------------------------------------------ 1. gate


class TestGateNotPolluted(_Case):
    """Calling trigger on a finished run: it must neither release nor leave residual state."""

    def test_trigger_on_finished_run_rejected(self):
        wf = load_workflow_file(write_workflow(GATE_WF, name="p2-gate"))
        rid = self._submit(wf, {}, auto_approve_manual=False)
        self._wait_step(rid, "gate", "manual")

        self.engine.cancel(rid)
        self._finish(rid)
        self.assertEqual(self.engine._cancels, {},
                         "the run's in-process state should already be cleared when it ends")
        # `is_active` reads memory, `trigger_step` reads the row. They are written in that
        # order, so waiting only on `is_active` leaves a window in which the case fails for
        # reasons that have nothing to do with what it guards. Wait for the row; if the row
        # never gets there, that is the finding.
        wait_until(lambda: (repos().runs.get(rid) or {}).get("status") in TERMINAL,
                   timeout=10)

        # Core: a dead run must not accept this trigger anymore
        approved_before = (self._step(rid, "gate") or {}).get("approved_at")
        self.assertFalse(self.engine.trigger_step(rid, "s", "gate"),
                         "trigger on a finished run must be rejected")
        self.assertEqual((self._step(rid, "gate") or {}).get("approved_at"), approved_before,
                         "a rejected trigger must not record an approval either")

    def test_rerun_still_requires_approval(self):
        """Even if a trigger was rejected before, a rerun must wait for the gate again
        (defence in depth)."""
        wf = load_workflow_file(write_workflow(GATE_WF, name="p2-gate"))
        rid = self._submit(wf, {}, auto_approve_manual=False)
        self._wait_step(rid, "gate", "manual")

        self.engine.cancel(rid)
        self._finish(rid)
        self.assertFalse(self.engine.trigger_step(rid, "s", "gate"))

        # Clear the residue before rerunning: no historical release record counts
        self.engine.submit_rerun(wf, rid, "s", "gate")
        self._wait_step(rid, "gate", "manual")
        self.assertEqual((repos().runs.get(rid) or {}).get("status"), "running")

        self.engine.cancel(rid)
        self._finish(rid)
        self.assertTrue(
            wait_until(lambda: (self._step(rid, "gate") or {}).get("status") == "canceled",
                       timeout=10),
            f"cancel must settle a waiting gate to canceled, got "
            f"{(self._step(rid, 'gate') or {}).get('status')!r}")


# ------------------------------------------------------------------ 2. rerun cancel


class TestRerunCancel(_Case):
    def test_rerun_cancelled_steps_are_terminal(self):
        """A rerun washes success into pending; cancel must settle them back to a terminal
        state."""
        wf = load_workflow_file(write_workflow(SLOW_WF, name="p2-rerun-cancel"))
        rid = self._submit(wf, {})
        self._finish(rid, timeout=30)
        self.assertEqual(repos().runs.get(rid)["status"], "success")

        self.engine.submit_rerun(wf, rid, "build", "slow")
        time.sleep(0.3)                 # rerun has started (step was reset to pending)
        self.engine.cancel(rid)
        self._finish(rid, timeout=30)

        self.assertEqual(repos().runs.get(rid)["status"], "canceled")
        statuses = {s["name"]: s["status"] for s in repos().steps.list_by_run(rid)}
        self.assertEqual(statuses["slow"], "canceled")
        # Treating the downstream as skipped ("upstream did not succeed") is also terminal; it
        # must **not** stay pending
        self.assertNotIn(statuses.get("after"), ("pending", "running", "manual"),
                         f"after a canceled rerun a step must be terminal, actual: {statuses}")
        # Progress accounting: it must not read "0/2 to run"
        prog = repos().steps.progress_by_runs([rid]).get(rid) or {}
        self.assertNotEqual(prog.get("pending"), 2, f"progress still shows pending: {prog}")

    def test_rerun_cancelled_immediately_has_no_pending(self):
        """Race version: cancel right after the rerun is submitted, when steps were already
        washed to pending; a terminal fallback is required."""
        wf = load_workflow_file(write_workflow(SLOW_WF, name="p2-rerun-cancel2"))
        rid = self._submit(wf, {})
        self._finish(rid, timeout=30)

        self.engine.submit_rerun(wf, rid, "build", "slow")
        self.engine.cancel(rid)         # no waiting, beat the stage loop
        self._finish(rid, timeout=30)

        statuses = {s["name"]: s["status"] for s in repos().steps.list_by_run(rid)}
        for name, st in statuses.items():
            self.assertNotIn(st, ("pending", "running", "manual"),
                             f"step {name} is stuck in {st} (should have settled), "
                             f"actual: {statuses}")


# ------------------------------------------------------------------ 3. restart reap


class TestReapStale(_Case):
    def test_reap_stale_covers_manual_step(self):
        """`manual` is also a "non-terminal" state and must be reaped along with everything
        else."""
        wf = load_workflow_file(write_workflow(GATE_WF, name="p2-manual"))
        rid = self._submit(wf, {}, auto_approve_manual=False)
        self._wait_step(rid, "gate", "manual")

        cutoff = datetime.now().astimezone().isoformat()
        repos().runs.reap_stale(cutoff)

        self.assertEqual((repos().runs.get(rid) or {}).get("status"), "canceled")
        row = self._step(rid, "gate")
        self.assertEqual(row["status"], "canceled",
                         f"the manual step must be reaped, actual: {row['status']}")
        prog = repos().steps.progress_by_runs([rid]).get(rid) or {}
        self.assertEqual(prog.get("manual"), 0,
                         f"progress must not still show 'waiting for manual trigger': {prog}")

        # Cleanup: let the worker back off the gate
        self.engine.cancel(rid)
        self._finish(rid)


# ------------------------------------------------------------------ 4. concurrency quota


class TestQuotaRace(_Case):
    def test_quota_enforced_under_concurrency(self):
        """When N requests read the same active value at the same time, only one may pass.

        Swapping `count_active` for a slow version turns the microsecond window between
        "read -> write" into guaranteed overlap: with the check outside the lock, all 4 threads
        read 0 and all write through.
        """
        wf = load_workflow_file(write_workflow(QUOTA_WF, name="p2-quota"))
        app_id = "quota-probe"
        old = SETTINGS.max_active_runs
        SETTINGS.max_active_runs = 1
        runs_repo = repos().runs
        real_count = runs_repo.count_active

        def slow_count(application_id="default"):
            time.sleep(0.15)            # widen the window
            return real_count(application_id)

        runs_repo.count_active = slow_count
        ok: list = []
        errs: list = []

        def fire():
            try:
                ok.append(self.engine.submit(wf, {}, application_id=app_id))
            except Exception as exc:    # noqa: BLE001
                errs.append(exc)

        try:
            threads = [threading.Thread(target=fire) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        finally:
            runs_repo.count_active = real_count
            self._runs.extend(ok)
            SETTINGS.max_active_runs = old

        self.assertEqual(len(ok), 1,
                         f"with quota=1 exactly 1 should pass, actual {len(ok)} ({errs})")
        self.assertEqual(len(errs), 3)
        for exc in errs:
            self.assertIsInstance(exc, SecurityError)
            self.assertEqual(exc.code, "quota_exceeded")
            self.assertEqual(exc.status, 429)
        self.assertLessEqual(runs_repo.count_active(app_id), 1)


# ------------------------------------------------------------------ 5/6. cancel


class TestCancelTerminal(_Case):
    def test_cancel_rejects_all_terminal_statuses(self):
        """No terminal state may be touched — especially timed_out (missing it rewrites the
        timeout reason)."""
        wf = load_workflow_file(write_workflow(GATE_WF, name="p2-terminal"))
        rid = self._submit(wf, {}, auto_approve_manual=False)
        self.engine.cancel(rid)
        self._finish(rid)

        repos().runs.update(rid, status="timed_out", message="workflow total timeout")
        before = repos().runs.get(rid)
        svc = RunService(repos(), SETTINGS)
        with self.assertRaises(Conflict):
            svc.cancel(rid, actor="probe")

        after = repos().runs.get(rid)
        self.assertEqual(after["status"], "timed_out", "a terminal state must not be rewritten")
        self.assertEqual(after["finished_at"], before["finished_at"],
                         "finished_at must not be overwritten by a cancel")
        self.assertEqual(after["message"], "workflow total timeout")

    def test_cancel_before_step_rows_exist(self):
        """Cancel happens before the step rows exist: the detail view must not show "stage
        present, step missing" either."""
        wf = load_workflow_file(write_workflow(SLOW_WF, name="p2-cancel-early"))
        rid = self.engine.submit(wf, {})
        self._runs.append(rid)
        self.engine.cancel(rid)         # beat the worker into the stage loop
        self._finish(rid, timeout=30)

        self.assertEqual(repos().runs.get(rid)["status"], "canceled")
        statuses = {s["name"]: s["status"] for s in repos().steps.list_by_run(rid)}
        self.assertEqual(statuses, {"slow": "canceled", "after": "canceled"},
                         f"an early cancel still needs terminal step states, actual: {statuses}")


# ------------------------------------------------------------------ 7/8. inputs


class TestInputs(_Case):
    def test_rerun_backfill_is_logged(self):
        """Keep the prefill, but "this is the value from last time" must be visible in the
        log."""
        wf = load_workflow_file(write_workflow(INPUT_WF, name="p2-inputs"))
        rid = self._submit(wf, {})
        self._wait_step(rid, "approve", "manual")
        self.engine.submit_inputs(rid, "s", "approve", {"reason": "first"})
        self._finish(rid, timeout=30)
        self.assertEqual(repos().contexts.inputs_by_step(rid, "s", "approve"),
                         {"reason": "first"})

        self.engine.submit_rerun(wf, rid, "s", "approve")
        self._wait_step(rid, "approve", "manual")
        logs = self._logs(rid)
        self.assertIn("prefilled values from the last submission", logs,
                      f"the prefill left no trace, logs: {logs}")
        self.assertIn("reason=first", logs)

        self.engine.submit_inputs(rid, "s", "approve", {"reason": "second"})
        self._finish(rid, timeout=30)
        self.assertEqual(repos().runs.get(rid)["status"], "success")

    def test_submit_inputs_rejects_non_waiting_step(self):
        """Once a step has finished, stop accepting values: nothing would use them and they
        would pollute the prefill of the next rerun."""
        wf = load_workflow_file(write_workflow(INPUT_WF, name="p2-inputs"))
        rid = self._submit(wf, {})
        self._wait_step(rid, "approve", "manual")
        self.engine.submit_inputs(rid, "s", "approve", {"reason": "first"})
        self._wait_step(rid, "approve", "success")
        self.assertTrue(self.engine.is_active(rid),
                        "nap is still running, the run should still be active")

        with self.assertRaises(InputError) as ctx:
            self.engine.submit_inputs(rid, "s", "approve", {"reason": "late"})
        self.assertEqual(ctx.exception.code, "not_waiting")
        # A late value must not overwrite the submitted one
        self.assertEqual(repos().contexts.inputs_by_step(rid, "s", "approve"),
                         {"reason": "first"})

        self.engine.cancel(rid)
        self._finish(rid, timeout=30)
        self.assertEqual(self._step(rid, "approve")["status"], "success",
                         "a succeeded step must not be rewritten by a cancel")


if __name__ == "__main__":
    unittest.main()
