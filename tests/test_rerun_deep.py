"""Deep rerun scenarios: state consistency, cross-level propagation, snapshot, concurrency,
artifacts.

`test_rerun.py` verifies the **value chain** (downstream reads the new output); this file adds
the **state machine and edge cases**:

    When a whole stage never ran, do its steps have a terminal state? (They used to not, and
    the UI showed a blank area)
    When `when` evaluation fails, does the stage fail while its steps stay pending?
    After a rerun, is `when` re-evaluated? (skipped -> actually executed)
    Can a skipped downstream stage get its step rows created on rerun?
    Does the transitive closure across two stage levels really reset s3 as well?
    Clicking again while a rerun is running -> 409?
    The workflow on disk changed: does the rerun still execute from the snapshot?
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, wait_until, write_workflow  # noqa: E402

from clearflight.engine import Engine, dependent_steps  # noqa: E402
from clearflight.schema import load_workflow_file  # noqa: E402
from clearflight.services.errors import Conflict  # noqa: E402
from clearflight.services.runs import RunService  # noqa: E402

DEEP = """
name: rr-deep
stages:
  - name: s1
    steps:
      - {name: a, module: shell, args: {cmd: "echo a >> {log}"}}
      - {name: b, needs: [a], module: shell, args: {cmd: "echo b >> {log}"}}
      - {name: c, needs: [b], module: shell, args: {cmd: "echo c >> {log}"}}
  - name: s2
    needs: [s1]
    steps:
      - {name: d, module: shell, args: {cmd: "echo d >> {log}"}}
      - {name: e, needs: [d], module: shell, args: {cmd: "echo e >> {log}"}}
  - name: s3
    needs: [s2]
    steps:
      - {name: f, module: shell, args: {cmd: "echo f >> {log}"}}
"""

STAGE_SKIP = """
name: rr-stage-skip
stages:
  - name: a
    steps:
      - {name: gate, module: shell, args: {cmd: "test -f {flag} || exit 1"}}
  - name: b
    needs: [a]
    steps:
      - {name: x, module: shell, args: {cmd: "echo x"}}
      - {name: y, needs: [x], module: shell, args: {cmd: "echo y"}}
"""

WHEN_BAD = """
name: rr-when-bad
stages:
  - name: s
    when: "1/0"
    steps:
      - {name: a, module: shell, args: {cmd: "echo a"}}
      - {name: b, module: shell, args: {cmd: "echo b"}}
"""

WHEN_RERUN = """
name: rr-when-rerun
stages:
  - name: s1
    steps:
      - name: bump
        module: shell
        args: {cmd: "n=$(cat {nfile} 2>/dev/null || echo 0); n=$((n+1)); echo $n > {nfile}; echo $n"}
        register: n
  - name: s2
    needs: [s1]
    when: "n.stdout | trim == '2'"
    steps:
      - {name: x, module: shell, args: {cmd: "echo x >> {xlog}"}}
"""

PARALLEL = """
name: rr-parallel
stages:
  - name: p
    parallel: true
    steps:
      - {name: a, module: shell, args: {cmd: "echo a >> {log}"}}
      - {name: b, needs: [a], module: shell, args: {cmd: "echo b >> {log}"}}
      - {name: side, module: shell, args: {cmd: "echo side >> {log}"}}
"""

INPUT_WF = """
name: rr-inputs
stages:
  - name: s
    steps:
      - name: approve
        module: debug
        trigger: manual
        inputs:
          - key: reason
            type: string
            required: true
      - name: after
        needs: [approve]
        module: shell
        args: {cmd: "echo after"}
"""

CONCURRENT = """
name: rr-concurrent
stages:
  - name: s
    steps:
      - {name: slow, module: shell, args: {cmd: "sleep 1.0; echo ok"}}
"""

ARTIFACT = """
name: rr-artifact
stages:
  - name: s
    steps:
      - name: maker
        module: shell
        args: {cmd: "cat {counter} 2>/dev/null | wc -l | tr -d ' ' > v.txt; echo x >> {counter}"}
        artifacts: ["v.txt"]
"""


def _fill(text: str, **kw) -> str:
    """Replace placeholders such as `{log}`.

    Do not use `str.format`: the braces of flow-style YAML inside the workflow
    (`- {name: a, module: shell}`) would be treated as format fields and raise KeyError.
    """
    for k, v in kw.items():
        text = text.replace("{" + k + "}", str(v))
    return text


def _drop_release(release_id: str) -> None:
    with repos().pool.transaction() as conn:
        conn.execute("DELETE FROM releases WHERE id=%s", (release_id,))


def _tmp(name: str) -> Path:
    p = Path(SETTINGS.data_dir) / "tmp-tests" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists():
        p.unlink()
    return p


class _Case(unittest.TestCase):
    def setUp(self):
        from clearflight import engine as engine_mod

        self.engine = Engine(settings=SETTINGS, repos=repos())
        # RunService.rerun goes through the global singleton; point it at this case's engine,
        # otherwise is_active() misses reruns submitted through the service layer and tearDown
        # deletes the run too early
        self._prev_engine = engine_mod._ENGINE
        engine_mod._ENGINE = self.engine
        self.svc = RunService(settings=SETTINGS, repos=repos())
        self._runs = []

    def tearDown(self):
        # A rerun is async: wait for it to finish first, otherwise the background thread is
        # still writing context after the run is deleted and hits the foreign key (seen in
        # practice)
        for rid in self._runs:
            for _ in range(400):
                if not self.engine.is_active(rid):
                    break
                time.sleep(0.02)
            try:
                repos().runs.delete(rid)
            except Exception:
                pass
        from clearflight import engine as engine_mod

        engine_mod._ENGINE = self._prev_engine

    def _run(self, text: str, name: str):
        wf = load_workflow_file(write_workflow(text, name=name))
        run = self.engine.run_sync(wf)
        self._runs.append(run["id"])
        return run["id"], wf

    def _wait(self, rid: str) -> None:
        for _ in range(400):
            if not self.engine.is_active(rid):
                return
            time.sleep(0.03)
        self.fail("rerun did not finish before the timeout")

    def _rerun(self, wf, rid: str, stage: str, step: str) -> None:
        self.assertTrue(self.engine.submit_rerun(wf, rid, stage, step))
        self._wait(rid)

    @staticmethod
    def _step_status(rid: str, name: str) -> str:
        for row in repos().steps.list_by_run(rid):
            if row["name"] == name:
                return row["status"]
        return "-"

    @staticmethod
    def _status(rid: str):
        run = repos().runs.get(rid)
        stages = {s["name"]: s["status"] for s in repos().stages.list_by_run(rid)}
        steps = {s["name"]: s["status"] for s in repos().steps.list_by_run(rid)}
        return run, stages, steps


# ---------------------------------------------------------------- pure function: transitive closure


class TestDependentStepsDeep(unittest.TestCase):
    def setUp(self):
        self.wf = load_workflow_file(
            write_workflow(_fill(DEEP, log="/tmp/_x.log"), name="rr-deep-dep"))

    def test_middle_node_only_affects_downstream(self):
        # Rerun s1/b: upstream a stays untouched, c plus s2 and s3 are all reset
        out = dependent_steps(self.wf, "s1", "b")
        self.assertNotIn(("s1", "a"), out)
        self.assertEqual(out, {("s1", "c"), ("s2", "d"), ("s2", "e"), ("s3", "f")})

    def test_cross_two_stage_levels(self):
        # s1 -> s2 -> s3: s3 does not depend on s1 directly but must reset along with it
        # (transitive closure)
        out = dependent_steps(self.wf, "s1", "a")
        self.assertTrue({("s2", "d"), ("s2", "e"), ("s3", "f")} <= out)

    def test_tail_stage_has_no_downstream(self):
        self.assertEqual(dependent_steps(self.wf, "s3", "f"), set())

    def test_unknown_step_name_is_harmless(self):
        # The stage exists but the step name does not: just compute the subgraph, no exception
        # (the real 404 lives in the service layer)
        self.assertEqual(dependent_steps(self.wf, "s1", "nope"), set())


# ---------------------------------------------------------------- state consistency


class TestStageStepConsistency(_Case):
    def test_skipped_stage_seeds_step_rows(self):
        """When a stage is skipped because a dependency failed, its steps need skipped rows
        too.

        Without rows the stage shows nothing in the run detail and the user cannot tell
        "skipped" from "the record is lost".
        """
        flag = _tmp("gate.flag")
        rid, _wf = self._run(STAGE_SKIP.replace("{flag}", str(flag)), "rr-stage-skip")
        run, stages, steps = self._status(rid)
        self.assertEqual(run["status"], "failed")
        self.assertEqual(stages["b"], "skipped")
        self.assertEqual(steps.get("x"), "skipped")
        self.assertEqual(steps.get("y"), "skipped")

    def test_skipped_downstream_stage_is_revived(self):
        """After fixing the upstream, rerun: the skipped stage must get its step rows created
        and actually execute."""
        flag = _tmp("gate2.flag")
        rid, wf = self._run(STAGE_SKIP.replace("{flag}", str(flag)), "rr-stage-revive")
        self.assertEqual(self._status(rid)[1]["b"], "skipped")

        flag.write_text("ok", encoding="utf-8")
        self._rerun(wf, rid, "a", "gate")
        run, stages, steps = self._status(rid)
        self.assertEqual(run["status"], "success")
        self.assertEqual(stages["b"], "success")
        self.assertEqual(steps["x"], "success")
        self.assertEqual(steps["y"], "success")

    def test_when_eval_failure_marks_steps(self):
        rid, _wf = self._run(WHEN_BAD, "rr-when-bad")
        run, stages, steps = self._status(rid)
        self.assertEqual(run["status"], "failed")
        self.assertEqual(stages["s"], "failed")
        # Key: steps must not stay "missing / pending"
        self.assertEqual(steps.get("a"), "failed")
        self.assertEqual(steps.get("b"), "failed")

    def test_input_step_requires_approval_again(self):
        """Rerunning an approval step must wait for approval again — auto-releasing on the old
        value would bypass the gate."""
        wf = load_workflow_file(write_workflow(INPUT_WF, name="rr-inputs"))
        rid = self.engine.submit(wf, auto_approve_manual=True)
        self._runs.append(rid)
        wait_until(lambda: self._step_status(rid, "approve") == "manual", timeout=15)

        self.engine.submit_inputs(rid, "s", "approve", {"reason": "first"})
        wait_until(lambda: not self.engine.is_active(rid), timeout=25)
        self.assertEqual(repos().contexts.inputs_by_step(rid, "s", "approve"),
                         {"reason": "first"})

        self.engine.submit_rerun(wf, rid, "s", "approve")
        wait_until(lambda: self._step_status(rid, "approve") == "manual", timeout=20)
        self.assertEqual(self._step_status(rid, "after"), "pending",
                         "the downstream should be reset and wait for the upstream approval")

        self.engine.submit_inputs(rid, "s", "approve", {"reason": "second"})
        wait_until(lambda: not self.engine.is_active(rid), timeout=25)
        self.assertEqual(repos().contexts.inputs_by_step(rid, "s", "approve"),
                         {"reason": "second"})
        self.assertEqual(repos().runs.get(rid)["status"], "success")

    def test_when_is_reevaluated_on_rerun(self):
        """The first run has a false condition -> skipped; after the rerun it becomes true ->
        the downstream must really execute."""
        nfile, xlog = _tmp("n.txt"), _tmp("x.log")
        rid, wf = self._run(_fill(WHEN_RERUN, nfile=nfile, xlog=xlog), "rr-when-rerun")
        self.assertEqual(self._status(rid)[1]["s2"], "skipped")

        self._rerun(wf, rid, "s1", "bump")
        run, stages, steps = self._status(rid)
        self.assertEqual(stages["s2"], "success")
        self.assertEqual(steps["x"], "success")
        self.assertEqual(xlog.read_text(encoding="utf-8").split(), ["x"])


# ---------------------------------------------------------------- execution semantics


class TestRerunSemantics(_Case):
    def test_two_level_cascade_actually_reruns(self):
        log = _tmp("count.log")
        rid, wf = self._run(_fill(DEEP, log=log), "rr-deep")
        self.assertEqual(log.read_text(encoding="utf-8").split(),
                         ["a", "b", "c", "d", "e", "f"])

        self._rerun(wf, rid, "s1", "b")
        # Only rerun b and its downstream: a must not run again, c/d/e/f each run once more
        self.assertEqual(log.read_text(encoding="utf-8").split(),
                         ["a", "b", "c", "d", "e", "f", "b", "c", "d", "e", "f"])

    def test_started_at_is_stable(self):
        log = _tmp("count2.log")
        rid, wf = self._run(_fill(DEEP, log=log), "rr-deep-started")
        before = repos().runs.get(rid)["started_at"]
        self._rerun(wf, rid, "s3", "f")
        self.assertEqual(repos().runs.get(rid)["started_at"], before,
                         "a rerun reproduces the same execution, started_at must not be refreshed")

    def test_rerun_uses_snapshot_not_disk(self):
        """The workflow on disk changed, but the rerun still executes from that snapshot."""
        log = _tmp("snap.log")
        rid, _wf = self._run(_fill(DEEP, log=log), "rr-snapshot")
        path = Path(SETTINGS.workflow_dirs[0]) / "rr-snapshot-1.yml"
        # If it is missing the naming rule changed: use the path recorded on the run
        if not path.exists():
            path = Path(repos().runs.get(rid)["workflow_path"])
        original = path.read_text(encoding="utf-8")
        hacked = _tmp("hacked.log")
        try:
            path.write_text(original.replace(
                f'echo f >> {log}', f'echo HACKED >> {hacked}'), encoding="utf-8")
            # Go through the service layer: it reads the snapshot, not the new disk content
            _run, snap_wf, params, _down = self.svc._rerun_context(rid, "s3", "f")
            self.assertTrue(self.engine.submit_rerun(snap_wf, rid, "s3", "f", params))
            self._wait(rid)
            self.assertEqual(log.read_text(encoding="utf-8").split().count("f"), 2,
                             "should execute the old command from the snapshot")
            self.assertFalse(hacked.exists(), "must not execute the new command from disk")
        finally:
            path.write_text(original, encoding="utf-8")

    def test_concurrent_rerun_is_rejected(self):
        rid, _wf = self._run(CONCURRENT, "rr-concurrent")
        self.svc.rerun(rid, "s", "slow")
        try:
            with self.assertRaises(Conflict):
                self.svc.rerun(rid, "s", "slow")
        finally:
            for _ in range(400):
                if not self.engine.is_active(rid):
                    break
                time.sleep(0.03)

    def test_artifacts_rebuilt_after_rerun(self):
        counter = _tmp("counter.txt")
        rid, wf = self._run(_fill(ARTIFACT, counter=counter), "rr-artifact")
        first = repos().artifacts.list_by_run(rid)
        self.assertEqual(len(first), 1)

        self._rerun(wf, rid, "s", "maker")
        after = repos().artifacts.list_by_run(rid)
        self.assertEqual(len(after), 1,
                         "the old artifact should be cleared; two same-named rows must not remain")
        self.assertEqual(after[0]["rel_path"], first[0]["rel_path"])


class TestParallelStage(_Case):
    def test_parallel_downstream_reset_but_sibling_untouched(self):
        """Inside a parallel stage: steps on the dependency chain reset, unrelated siblings stay
        untouched."""
        log = _tmp("par.log")
        rid, wf = self._run(_fill(PARALLEL, log=log), "rr-parallel")
        first = log.read_text(encoding="utf-8").split()
        self.assertEqual(sorted(first), ["a", "b", "side"])

        self._rerun(wf, rid, "p", "a")
        after = log.read_text(encoding="utf-8").split()
        self.assertEqual(sorted(after), ["a", "a", "b", "b", "side"],
                         "only a and b should rerun; side must not run again")


class TestReleaseLedger(_Case):
    """The release ledger is a snapshot table and must follow the run's terminal state after a
    rerun — otherwise the list page keeps showing the old state."""

    def test_ledger_follows_rerun(self):
        from clearflight.services.releases import ReleaseService

        flag = _tmp("rel.flag")
        rid, wf = self._run(STAGE_SKIP.replace("{flag}", str(flag)), "rr-release")
        rel = "rel-" + rid[:8]
        repos().releases.create(
            release_id=rel, component="demo", version="1.0.0", env="default",
            workflow="rr-release", workflow_path="", run_id=rid, params={},
            created_by="tester",
        )
        # The ledger has no delete method (the delete API was removed); wipe the table directly
        # to avoid polluting later cases
        self.addCleanup(lambda: _drop_release(rel))

        svc = ReleaseService(settings=SETTINGS, repos=repos(), application_id="default")
        self.assertEqual(svc.detail(rel)["status"], "failed")

        flag.write_text("ok", encoding="utf-8")
        self._rerun(wf, rid, "a", "gate")
        self.assertEqual(svc.detail(rel)["status"], "success",
                         "after a successful rerun the ledger status must follow")


if __name__ == "__main__":
    unittest.main()
