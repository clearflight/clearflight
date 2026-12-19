"""Scheduling: the properties that make "restart the service" a supported operation.

The release this file covers replaced "a run is a thread walking the workflow" with "a run is a
row, and something decides what to do with it". Four claims are worth testing, because each of
them was false before:

* a parked approval does not occupy a worker -- eight pending approvals used to exhaust
  `max_active_runs`, which is why they now release it;
* `kill -9` is not fatal -- a restarted process resumes from the row state, does not redo the
  steps that already succeeded, and does not leave the run `running` forever;
* a lease has one winner -- two processes must not both drive the same run (simulated here at
  the repository level; since 2.15 the two writers are real PostgreSQL sessions, so the
  conditional UPDATE is doing exactly the work it does in production);
* a gate deadline is enforced by a scan, not by a thread per gate.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
import unittest
import uuid
from pathlib import Path

from _harness import SETTINGS, repos, wait_until, write_workflow  # noqa: E402

from clearflight.engine import Engine  # noqa: E402
from clearflight.schema import load_workflow_file  # noqa: E402

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

GATE_WF = """
name: sched-gate
trigger: auto
stages:
  - name: build
    steps:
      - name: gate
        module: shell
        args: { cmd: "echo gate" }
        trigger: manual
      - name: after
        module: shell
        args: { cmd: "echo after" }
        needs: [gate]
"""

BUSY_WF = """
name: sched-busy
stages:
  - name: work
    steps:
      - {name: only, module: shell, args: {cmd: "echo busy"}}
"""

RESUME_WF = """
name: sched-resume
stages:
  - name: first
    steps:
      - name: s1
        module: shell
        args: { cmd: "echo s1 >> {{ workspace }}/exec.log" }
  - name: second
    needs: [first]
    steps:
      - name: s2
        module: shell
        args: { cmd: "echo s2 >> {{ workspace }}/exec.log; sleep 6" }
"""


def _steps(run_id: str):
    return {r["name"]: r for r in repos().steps.list_by_run(run_id)}


def _step_status(run_id: str, name: str) -> str:
    return (_steps(run_id).get(name) or {}).get("status") or ""


class TestGateDoesNotHoldAWorker(unittest.TestCase):
    """A run waiting for a person must not block a run waiting for a CPU."""

    def test_parked_gate_releases_the_only_worker(self):
        engine = Engine(settings=SETTINGS, repos=repos(), max_workers=1)
        gated = engine.submit(load_workflow_file(write_workflow(GATE_WF, name="sched-gate")))
        self.addCleanup(lambda: repos().runs.delete(gated))
        wait_until(lambda: _step_status(gated, "gate") == "waiting", timeout=20)

        # One worker, and the parked run is holding none of it: a second run must get through.
        other = engine.submit(load_workflow_file(write_workflow(BUSY_WF, name="sched-busy")))
        self.addCleanup(lambda: repos().runs.delete(other))
        wait_until(lambda: repos().runs.get(other)["status"] == "success", timeout=20)

        # ...and the parked run is still parked, not failed by the competition for the worker.
        self.assertEqual(_step_status(gated, "gate"), "waiting")
        self.assertEqual(repos().runs.get(gated)["status"], "waiting")

        self.assertTrue(engine.trigger_step(gated, "build", "gate"))
        wait_until(lambda: repos().runs.get(gated)["status"] == "success", timeout=20)


class TestGateDeadlineIsAScan(unittest.TestCase):
    """`manual_gate_timeout` must fire without a polling thread per gate."""

    def test_unanswered_gate_expires_while_the_scheduler_runs(self):
        old = SETTINGS.manual_gate_timeout
        SETTINGS.manual_gate_timeout = 1
        self.addCleanup(setattr, SETTINGS, "manual_gate_timeout", old)

        engine = Engine(settings=SETTINGS, repos=repos())
        engine.start_scheduler(tick_seconds=0.2)
        self.addCleanup(lambda: engine.scheduler.stop())

        rid = engine.submit(load_workflow_file(write_workflow(GATE_WF, name="sched-expiry")))
        self.addCleanup(lambda: repos().runs.delete(rid))

        # Nothing drives this run except the scheduler's tick, so an expiry that happens at all
        # proves it was the scan and not a thread sitting on the gate.
        def gate_row():
            return _steps(rid).get("gate") or {}

        wait_until(lambda: "timed out" in (gate_row().get("message") or ""), timeout=20)
        row = repos().runs.get(rid)
        self.assertEqual(row["status"], "waiting",
                         f"a timed-out gate must keep the run waiting, got {row['status']}")
        step = gate_row()
        self.assertEqual(step["status"], "waiting")
        self.assertEqual(step["gate_deadline"], "")
        self.assertEqual(engine._active_layers, {})

        # A late approval still releases the timed-out gate.
        self.assertTrue(engine.trigger_step(rid, "build", "gate"))
        wait_until(lambda: repos().runs.get(rid)["status"] == "success", timeout=20)


class TestLease(unittest.TestCase):
    """One winner per run. The rest is bookkeeping."""

    def _run(self) -> str:
        rid = f"lease-{uuid.uuid4().hex[:10]}"
        repos().runs.create(rid, "lease-probe", "/nonexistent.yml", {}, "local")
        self.addCleanup(lambda: repos().runs.delete(rid))
        return rid

    def test_only_one_owner_wins(self):
        rid = self._run()
        self.assertTrue(repos().runs.claim(rid, "host:1:aaa", 60))
        # A live holder is not to be stolen: this is what stops two instances both driving.
        self.assertFalse(repos().runs.claim(rid, "host:2:bbb", 60,
                                            can_steal=lambda o: False))
        self.assertEqual(repos().runs.get(rid)["owner"], "host:1:aaa")

    def test_renew_and_release_ignore_a_foreign_owner(self):
        rid = self._run()
        self.assertTrue(repos().runs.claim(rid, "host:1:aaa", 60))
        self.assertFalse(repos().runs.renew(rid, "host:2:bbb", 60),
                         "a process that does not hold the lease must not extend it")
        self.assertTrue(repos().runs.renew(rid, "host:1:aaa", 60))

        repos().runs.release(rid, "host:2:bbb")
        self.assertEqual(repos().runs.get(rid)["owner"], "host:1:aaa",
                         "release must only clear our own lease")
        repos().runs.release(rid, "host:1:aaa")
        self.assertEqual(repos().runs.get(rid)["owner"], "")

    def test_expired_lease_is_free(self):
        rid = self._run()
        self.assertTrue(repos().runs.claim(rid, "host:1:aaa", 60))
        repos().runs.update(rid, lease_until="2000-01-01T00:00:00+00:00")
        self.assertTrue(repos().runs.claim(rid, "host:2:bbb", 60),
                        "a lapsed lease means the holder is gone; it must be takeable")
        self.assertEqual(repos().runs.get(rid)["owner"], "host:2:bbb")

    def test_dead_holder_can_be_stolen_before_the_ttl(self):
        rid = self._run()
        self.assertTrue(repos().runs.claim(rid, "host:1:dead", 3600))
        # can_steal is "I can prove that process is gone": without it a restart would wait an
        # hour for a lease nobody is renewing.
        self.assertTrue(repos().runs.claim(rid, "host:2:live", 60,
                                           can_steal=lambda o: o.endswith(":dead")))
        self.assertEqual(repos().runs.get(rid)["owner"], "host:2:live")

    def test_yield_hands_the_run_back_without_cancelling_it(self):
        rid = self._run()
        repos().runs.update(rid, status="running", phase="prepared")
        self.assertTrue(repos().runs.claim(rid, "host:1:aaa", 60))
        repos().runs.yield_run(rid, "host:1:aaa")
        row = repos().runs.get(rid)
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["owner"], "")
        self.assertEqual(row["phase"], "prepared", "resuming must not restart the run")
        self.assertEqual(row["cancel_requested"], 0, "a deploy is not a user cancel")


class TestRecoverDoesNotClobberClaim(unittest.TestCase):
    """A recovery scan must never clear a lease another process just won.

    `recover_orphans` reads candidate rows and then resets them; the read and the reset used
    to be two transactions, so a peer could claim the run in between and have its fresh lease
    wiped. The fix locks the candidates with `SELECT ... FOR UPDATE`, so a racing claim blocks
    until the recovery commits and then re-evaluates against the committed state.
    """

    def test_a_claim_that_won_keeps_its_lease(self):
        import threading

        for _ in range(10):
            rid = f"rc-{uuid.uuid4().hex[:10]}"
            repos().runs.create(rid, "recover-race", "/nonexistent.yml", {}, "local")
            repos().runs.update(rid, status="running")
            self.addCleanup(lambda r=rid: repos().runs.delete(r))

            barrier = threading.Barrier(2)
            result: dict = {}

            def claim():
                barrier.wait()
                result["claimed"] = repos().runs.claim(rid, "host:2:live", 60)

            thread = threading.Thread(target=claim)
            thread.start()
            barrier.wait()
            repos().runs.recover_orphans(lambda _owner: False)
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive(), "the claim must finish, not deadlock")

            row = repos().runs.get(rid)
            if result.get("claimed"):
                self.assertEqual(row["owner"], "host:2:live",
                                 "a claim that won must not be wiped by recovery")
            else:
                self.assertEqual(row["owner"], "", "an unclaimed run is the only one recovery resets")


class TestRecoveryPreservesWaitingRuns(unittest.TestCase):
    def test_waiting_run_is_not_requeued_by_a_recovery_scan(self):
        """A parked run holds no lease on purpose; recovery must not flip it to pending."""
        rid = f"rc-wait-{uuid.uuid4().hex[:10]}"
        repos().runs.create(rid, "recover-wait", "/nonexistent.yml", {}, "local")
        repos().runs.update(rid, status="waiting", phase="prepared", owner="", lease_until="")
        self.addCleanup(lambda: repos().runs.delete(rid))
        repos().runs.recover_orphans(lambda _owner: False)
        row = repos().runs.get(rid)
        self.assertEqual(row["status"], "waiting")


class TestRestartResumes(unittest.TestCase):
    """`kill -9` in the middle of a step, then a fresh process picks the run up."""

    def test_killed_process_is_resumed_without_repeating_finished_steps(self):
        path = write_workflow(RESUME_WF, name="sched-resume")
        scratch = Path(SETTINGS.data_dir) / "tmp-tests" / f"crash-{uuid.uuid4().hex[:8]}"
        scratch.mkdir(parents=True, exist_ok=True)
        out, err = scratch / "run_id", scratch / "child.log"
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT)
        with open(err, "w", encoding="utf-8") as errlog:
            child = subprocess.Popen(
                [sys.executable, str(HERE / "_crash_child.py"), path, str(out)],
                stdout=subprocess.DEVNULL, stderr=errlog, text=True, env=env)
        try:
            # File-based handshake, not `readline()`: a child that dies before printing must
            # fail this test, not hang it.
            try:
                wait_until(out.exists, timeout=60)
            except AssertionError:
                self.fail(f"child never submitted its run:\n{err.read_text()[-1500:]}")
            run_id = out.read_text(encoding="utf-8").strip()
            self.assertTrue(run_id, f"child wrote no run id:\n{err.read_text()[-1500:]}")
            self.addCleanup(lambda: repos().runs.delete(run_id))

            wait_until(lambda: _step_status(run_id, "s2") == "running", timeout=40)
            # `running` is recorded before the command runs, so a kill landing right after
            # this wait can arrive before the step's first line is written. The assertion
            # below counts two lines -- the interrupted attempt and the resumed one -- and
            # only one exists if the kill wins that race. Wait for the line itself.
            log = Path(SETTINGS.workspace_dir(run_id)) / "exec.log"
            wait_until(lambda: log.exists() and "s2" in log.read_text(encoding="utf-8").split(),
                       timeout=40)
            child.send_signal(signal.SIGKILL)
            child.wait(timeout=10)

            abandoned = repos().runs.get(run_id)
            self.assertEqual(abandoned["status"], "running",
                             "the killed process must leave the run looking unfinished")
            self.assertTrue(abandoned["owner"], "the lease is what makes the takeover safe")

            # A new instance: different owner, cold memory, nothing but the rows.
            engine = Engine(settings=SETTINGS, repos=repos())
            engine.start_scheduler(tick_seconds=0.2)
            self.addCleanup(lambda: engine.scheduler.stop())
            wait_until(lambda: repos().runs.get(run_id)["status"] == "success", timeout=60)

            lines = log.read_text(encoding="utf-8").split()
            self.assertEqual(lines.count("s1"), 1,
                             f"a finished step must not be re-executed after a restart: {lines}")
            self.assertEqual(lines.count("s2"), 2,
                             f"the interrupted step must be re-executed: {lines}")
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)


class TestLayerMergeOrder(unittest.TestCase):
    """Steps of one layer run concurrently, so "who wins" cannot be "who finished last".

    The merge is the barrier between layers: it must walk the layer in declaration order, or the
    same workflow would produce different variables depending on how fast the machine is.
    """

    _WF = {
        "name": "merge-order",
        "stages": [{"name": "s", "steps": [
            {"name": "a", "module": "set_fact", "args": {"x": "a"}},
            {"name": "b", "module": "set_fact", "args": {"x": "b"}},
            {"name": "c", "module": "set_fact", "args": {"x": "c"}},
        ]}],
    }

    def _merge(self, order, deltas):
        from clearflight.engine import StepResult
        from clearflight.schema import load_workflow_dict

        engine = Engine(settings=SETTINGS, repos=repos())
        steps = {s.name: s for s in load_workflow_dict(self._WF).stages[0].steps}
        layer = [steps[n] for n in order]
        results = {n: StepResult("success", vars_delta=dict(deltas[n])) for n in order}
        variables = {}
        engine._merge_layer(layer, results, variables)
        return variables

    def test_last_declared_step_wins(self):
        # Deliberately inserted in the "wrong" order: completion order is not declaration order.
        merged = self._merge(["a", "b", "c"], {"c": {"x": "c"}, "b": {"x": "b"}, "a": {"x": "a"}})
        self.assertEqual(merged["x"], "c")

    def test_order_comes_from_the_layer_not_from_the_results(self):
        merged = self._merge(["c", "b", "a"], {"a": {"x": "a"}, "b": {"x": "b"}, "c": {"x": "c"}})
        self.assertEqual(merged["x"], "a",
                         "the merge must follow the layer list, not the dict insertion order")


class TestRerunUnderScheduler(unittest.TestCase):
    """A rerun owns its run from the moment it is accepted, not from the moment it starts.

    The gap is real: `submit_rerun` marks the run `running` and hands the work to the pool,
    while the scheduler keeps ticking. A tick landing in that gap sees "not terminal, all stages
    terminal", writes a verdict and retires the run -- which sets its cancel Event, so the rerun
    that finally starts finds itself cancelled. Hence the `_rerunning` guard.
    """

    _WF = """
name: sched-rerun
stages:
  - name: s
    steps:
      - name: one
        module: shell
        args: { cmd: "echo one >> %s" }
"""

    def test_scheduler_leaves_a_pending_rerun_alone(self):
        import threading

        log = Path(SETTINGS.data_dir) / "tmp-tests" / f"rerun-{uuid.uuid4().hex[:8]}.log"
        log.write_text("", encoding="utf-8")
        wf = load_workflow_file(write_workflow(self._WF % log, name="sched-rerun"))

        # One worker: the rerun sits in the queue while the scheduler ticks, which is exactly
        # the window that used to lose the run.
        engine = Engine(settings=SETTINGS, repos=repos(), max_workers=1)
        run = engine.run_sync(wf)
        rid = run["id"]
        self.addCleanup(lambda: repos().runs.delete(rid))
        self.assertEqual(log.read_text(encoding="utf-8").split(), ["one"])

        engine.start_scheduler(tick_seconds=0.1)
        self.addCleanup(lambda: engine.scheduler.stop())
        blocker = threading.Event()
        engine.pool.submit(blocker.wait, 10)
        try:
            self.assertTrue(engine.submit_rerun(wf, rid, "s", "one"))
            time.sleep(1.0)      # ~10 scheduler ticks with the rerun still queued
        finally:
            blocker.set()

        wait_until(lambda: log.read_text(encoding="utf-8").split() == ["one", "one"], timeout=30)
        # The step ran, but the rerun worker is still finishing (context writes, verdict):
        # let it go before the cleanup deletes the run under it.
        wait_until(lambda: not engine.is_active(rid), timeout=30)
        self.assertEqual(repos().runs.get(rid)["status"], "success")


if __name__ == "__main__":
    unittest.main()
