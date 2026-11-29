"""Step-level dependencies and parallel-by-default.

Background: inside a stage there used to be only "all serial" and "all parallel", serial by
default. Now a step can declare `needs`, and scheduling follows the dependency layers
(same layer in parallel, wait between layers), and it is **parallel by default** -- to get
the old behaviour you must say `parallel: false` explicitly
(or set CLEARFLIGHT_STAGE_PARALLEL_DEFAULT=false globally).
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, write_workflow  # noqa: E402

from clearflight.core.config import reload_settings  # noqa: E402
from clearflight.engine import Engine, step_layers  # noqa: E402
from clearflight.schema import (Stage, Step, WorkflowError,  # noqa: E402
                                load_workflow_dict, load_workflow_file)


def _wf_dict(steps, parallel=None):
    stage = {"name": "s", "steps": steps}
    if parallel is not None:
        stage["parallel"] = parallel
    return {"name": "t", "stages": [stage]}


def _step(name, needs=None, module="debug"):
    d = {"name": name, "module": module}
    if needs is not None:
        d["needs"] = needs
    return d


class TestStepLayers(unittest.TestCase):
    """step_layers is a pure function; cover each topological shape separately."""

    def _layers(self, steps):
        wf = load_workflow_dict(_wf_dict(steps))
        return [[s.name for s in ly] for ly in step_layers(wf.stages[0].steps)]

    def test_empty(self):
        self.assertEqual(step_layers([]), [])

    def test_single(self):
        self.assertEqual(self._layers([_step("a")]), [["a"]])

    def test_no_deps_is_one_layer(self):
        """No dependencies at all -> a single layer, equivalent to "the whole stage in parallel"."""
        self.assertEqual(self._layers([_step("a"), _step("b"), _step("c")]),
                         [["a", "b", "c"]])

    def test_chain(self):
        self.assertEqual(
            self._layers([_step("a"), _step("b", ["a"]), _step("c", ["b"])]),
            [["a"], ["b"], ["c"]])

    def test_reverse_declaration(self):
        """Declaration order does not affect layering: b declared first depends on a declared
        later, a stays in layer 0."""
        self.assertEqual(self._layers([_step("b", ["a"]), _step("a")]),
                         [["a"], ["b"]])

    def test_diamond(self):
        self.assertEqual(
            self._layers([_step("a"), _step("b", ["a"]), _step("c", ["a"]),
                          _step("d", ["b", "c"])]),
            [["a"], ["b", "c"], ["d"]])

    def test_duplicate_needs(self):
        """A duplicated dependency must not count as an in-degree of 2, or it never becomes
        ready."""
        self.assertEqual(self._layers([_step("a"), _step("b", ["a", "a"])]),
                         [["a"], ["b"]])

    def test_keeps_declaration_order_within_layer(self):
        self.assertEqual(self._layers([_step("z"), _step("m"), _step("a")]),
                         [["z", "m", "a"]])


class TestStepNeedsSchema(unittest.TestCase):
    def test_needs_unknown_step(self):
        with self.assertRaises(WorkflowError):
            load_workflow_dict(_wf_dict([_step("a", ["nope"])]))

    def test_needs_self(self):
        with self.assertRaises(WorkflowError):
            load_workflow_dict(_wf_dict([_step("a", ["a"])]))

    def test_needs_cycle(self):
        with self.assertRaises(WorkflowError):
            load_workflow_dict(_wf_dict([_step("a", ["b"]), _step("b", ["a"])]))

    def test_needs_scalar_accepted(self):
        """Both `needs: a` and `needs: [a]` are accepted."""
        wf = load_workflow_dict(_wf_dict([_step("a"), _step("b", "a")]))
        self.assertEqual(wf.stages[0].steps[1].needs, ["a"])

    def test_needs_defaults_empty(self):
        wf = load_workflow_dict(_wf_dict([_step("a")]))
        self.assertEqual(wf.stages[0].steps[0].needs, [])

    def test_is_parallel_three_state(self):
        """Not declared -> follow the default; declared -> enforced."""
        for raw, default, expect in ((None, True, True), (None, False, False),
                                     (True, False, True), (False, True, False)):
            wf = load_workflow_dict(_wf_dict([_step("a")], parallel=raw))
            self.assertEqual(wf.stages[0].is_parallel(default), expect,
                             f"parallel={raw} default={default}")


class _RunMixin:
    def _run(self, yml, name="deps"):
        path = write_workflow(yml, name=name)
        engine = Engine(backend="local", settings=SETTINGS, repos=repos())
        run = engine.run_sync(load_workflow_file(path), {})
        engine.shutdown()
        return run

    def _steps_of(self, run_id, stage="s"):
        stages = {s["name"]: s for s in repos().stages.list_by_run(run_id)}
        return {s["name"]: s for s in repos().steps.list_by_stage(stages[stage]["id"])}


class TestParallelByDefault(_RunMixin, unittest.TestCase):
    def test_no_needs_runs_in_parallel(self):
        """Parallel by default: 3 steps each sleeping 1.2s should take about 1.2s, not 3.6s."""
        yml = """
name: deps-parallel
stages:
  - name: s
    steps:
      - {name: a, module: shell, args: {cmd: "sleep 1.2"}, register: ra}
      - {name: b, module: shell, args: {cmd: "sleep 1.2"}, register: rb}
      - {name: c, module: shell, args: {cmd: "sleep 1.2"}, register: rc}
"""
        t0 = time.time()
        run = self._run(yml, "deps-parallel")
        elapsed = time.time() - t0
        self.assertEqual(run["status"], "success", run.get("message"))
        self.assertLess(elapsed, 3.0, f"parallelism not in effect, took {elapsed:.2f}s")
        by_name = self._steps_of(run["id"])
        self.assertEqual([by_name[n]["status"] for n in "abc"], ["success"] * 3)

    def test_needs_orders_execution(self):
        """With dependencies declared, downstream can read the upstream `register` (visible
        across layers)."""
        yml = """
name: deps-order
stages:
  - name: s
    steps:
      - name: first
        module: set_fact
        args: {token: "T-1"}
        register: f
      - name: second
        module: debug
        needs: [first]
        # vars produced by set_fact are flat (ansible semantics), visible across layers
        args: {msg: "got {{ token }}"}
"""
        run = self._run(yml, "deps-order")
        self.assertEqual(run["status"], "success", run.get("message"))
        by_name = self._steps_of(run["id"])
        self.assertEqual(by_name["first"]["status"], "success")
        self.assertEqual(by_name["second"]["status"], "success")
        self.assertEqual(by_name["second"]["result"]["stdout"], "got T-1")

    def test_failure_only_blocks_dependents(self):
        """A failure no longer cascades: only steps that declared the dependency are skipped,
        unrelated ones still run."""
        yml = """
name: deps-fail
stages:
  - name: s
    steps:
      - {name: boom, module: command, args: {cmd: "false"}}
      - {name: child, module: debug, needs: [boom], args: {msg: hi}}
      - {name: bystander, module: debug, args: {msg: hi}}
"""
        run = self._run(yml, "deps-fail")
        self.assertEqual(run["status"], "failed")
        by_name = self._steps_of(run["id"])
        self.assertEqual(by_name["boom"]["status"], "failed")
        self.assertEqual(by_name["child"]["status"], "skipped")
        self.assertIn("Dependency step did not succeed", by_name["child"]["message"])
        self.assertEqual(by_name["bystander"]["status"], "success",
                         "a step without declared dependencies must not be affected by the failure")

    def test_skipped_propagates_to_dependents(self):
        """Upstream skipped -> the downstream depending on it is skipped too."""
        yml = """
name: deps-skip
stages:
  - name: s
    steps:
      - {name: never, module: debug, args: {msg: nope}, when: "false"}
      - {name: child, module: debug, needs: [never], args: {msg: hi}}
"""
        run = self._run(yml, "deps-skip")
        by_name = self._steps_of(run["id"])
        self.assertEqual(by_name["never"]["status"], "skipped")
        self.assertEqual(by_name["child"]["status"], "skipped")

    def test_diamond(self):
        """Diamond DAG: d waits for both b and c and sees both results."""
        yml = """
name: deps-diamond
stages:
  - name: s
    steps:
      - {name: a, module: set_fact, args: {base: "A"}, register: fa}
      - {name: b, module: set_fact, needs: [a], args: {left: "B"}, register: fb}
      - {name: c, module: set_fact, needs: [a], args: {right: "C"}, register: fc}
      - name: d
        module: debug
        needs: [b, c]
        args: {msg: "{{ base }}{{ left }}{{ right }}"}
"""
        run = self._run(yml, "deps-diamond")
        self.assertEqual(run["status"], "success", run.get("message"))
        by_name = self._steps_of(run["id"])
        self.assertEqual([by_name[n]["status"] for n in "abcd"], ["success"] * 4)
        self.assertEqual(by_name["d"]["result"]["stdout"], "ABC")

    def test_context_seq_follows_layer_order(self):
        """seq order = layer order + declaration order within a layer, independent of thread
        scheduling, hence reproducible."""
        yml = """
name: deps-seq
stages:
  - name: s
    steps:
      - {name: b, module: set_fact, needs: [a], args: {vb: 1}, register: rb}
      - {name: a, module: set_fact, args: {va: 1}, register: ra}
"""
        run = self._run(yml, "deps-seq")
        rows = repos().contexts.list_by_run(run["id"])
        seq_of = {}
        for r in rows:
            if r["scope"] == "step" and r["key"] == r["step"]:
                seq_of[r["step"]] = r["seq"]
        self.assertEqual(sorted(seq_of), ["a", "b"])
        self.assertLess(seq_of["a"], seq_of["b"],
                        "layer order must not depend on declaration order")


class TestSerialEscapeHatch(_RunMixin, unittest.TestCase):
    """`parallel: false` keeps the old behaviour: serial in declaration order + upstream
    failure cascades."""

    def test_serial_runs_in_order(self):
        yml = """
name: deps-serial
stages:
  - name: s
    parallel: false
    steps:
      - {name: a, module: set_fact, args: {v: "A"}, register: ra}
      - {name: b, module: debug, args: {msg: "saw {{ v }}"}}
"""
        run = self._run(yml, "deps-serial")
        self.assertEqual(run["status"], "success", run.get("message"))
        by_name = self._steps_of(run["id"])
        self.assertEqual(by_name["b"]["result"]["stdout"], "saw A")

    def test_serial_fail_fast_cascades(self):
        """In serial mode a failure cascades to every following step (even without declared
        dependencies)."""
        yml = """
name: deps-serial-fail
stages:
  - name: s
    parallel: false
    steps:
      - {name: boom, module: command, args: {cmd: "false"}}
      - {name: after, module: debug, args: {msg: hi}}
"""
        run = self._run(yml, "deps-serial-fail")
        self.assertEqual(run["status"], "failed")
        by_name = self._steps_of(run["id"])
        self.assertEqual(by_name["boom"]["status"], "failed")
        self.assertEqual(by_name["after"]["status"], "skipped")
        self.assertIn("Upstream step failed", by_name["after"]["message"])

    def test_serial_skipped_does_not_cascade(self):
        """In serial mode `skipped` does not cascade (keeps the existing semantics)."""
        yml = """
name: deps-serial-skip
stages:
  - name: s
    parallel: false
    steps:
      - {name: never, module: debug, args: {msg: nope}, when: "false"}
      - {name: after, module: debug, args: {msg: hi}}
"""
        run = self._run(yml, "deps-serial-skip")
        by_name = self._steps_of(run["id"])
        self.assertEqual(by_name["never"]["status"], "skipped")
        self.assertEqual(by_name["after"]["status"], "success")

    def test_needs_also_honored_in_serial_mode(self):
        """`needs` is honoured in serial mode too; it is not a dead field."""
        yml = """
name: deps-serial-needs
stages:
  - name: s
    parallel: false
    steps:
      - {name: boom, module: command, args: {cmd: "false"}, ignore_errors: true}
      - {name: child, module: debug, needs: [boom], args: {msg: hi}}
"""
        run = self._run(yml, "deps-serial-needs")
        by_name = self._steps_of(run["id"])
        # ignore_errors -> StepResult success -> downstream is not blocked
        self.assertEqual(by_name["child"]["status"], "success")


class TestGlobalSwitch(unittest.TestCase):
    """CLEARFLIGHT_STAGE_PARALLEL_DEFAULT: go back to serial globally without touching the YAML."""

    def test_env_switch(self):
        import os
        old = os.environ.get("CLEARFLIGHT_STAGE_PARALLEL_DEFAULT")
        try:
            os.environ["CLEARFLIGHT_STAGE_PARALLEL_DEFAULT"] = "false"
            self.assertFalse(reload_settings().stage_parallel_default)
            os.environ["CLEARFLIGHT_STAGE_PARALLEL_DEFAULT"] = "true"
            self.assertTrue(reload_settings().stage_parallel_default)
        finally:
            if old is None:
                os.environ.pop("CLEARFLIGHT_STAGE_PARALLEL_DEFAULT", None)
            else:
                os.environ["CLEARFLIGHT_STAGE_PARALLEL_DEFAULT"] = old
            reload_settings()

    def test_default_is_true(self):
        stage = Stage(name="s", steps=[Step(name="a", module="debug")])
        self.assertIsNone(stage.parallel)
        self.assertTrue(stage.is_parallel(True))


class TestEquivalenceWithLegacyParallel(_RunMixin, unittest.TestCase):
    """Without `needs`, the new layered implementation must equal the old "whole stage in
    parallel"."""

    def test_all_steps_present_and_successful(self):
        yml = """
name: deps-equiv
stages:
  - name: s
    parallel: true
    steps:
      - {name: p1, module: set_fact, args: {v1: "A"}, register: r1}
      - {name: p2, module: set_fact, args: {v2: "B"}, register: r2}
      - {name: p3, module: set_fact, args: {v3: "C"}, register: r3}
      - {name: p4, module: set_fact, args: {v4: "D"}, register: r4}
      - {name: p5, module: set_fact, args: {v5: "E"}, register: r5}
"""
        run = self._run(yml, "deps-equiv")
        self.assertEqual(run["status"], "success", run.get("message"))
        by_name = self._steps_of(run["id"])
        self.assertEqual(sorted(by_name), [f"p{i}" for i in range(1, 6)])
        self.assertEqual([by_name[f"p{i}"]["status"] for i in range(1, 6)],
                         ["success"] * 5)
        # results of parallel steps are all merged into the main variable table when the stage ends
        flat = repos().contexts.flat(run["id"])
        for key in ("v1", "v2", "v3", "v4", "v5"):
            self.assertIn(key, flat)
