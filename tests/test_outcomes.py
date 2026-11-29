"""The verdict rules, as a table: no database, no engine, no clock.

These five rules used to live in five places inside `engine.py`. The copies had already started
to disagree (`timed_out` and the empty list only existed in one of the two aggregations), so
the tests below are the contract: each case is a line the engine no longer has to get right on
its own.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from clearflight.outcomes import (CANCELED_MESSAGE, NOT_EXECUTED_MESSAGE,  # noqa: E402
                                  ON_FAILURE_MESSAGE, bad_dependencies, close_outcome,
                                  dependency_message, failed_stages, on_failure_stages,
                                  stage_status)
from clearflight.schema import Stage, Workflow  # noqa: E402


def _stage(name: str, needs: tuple = (), when: str | None = None) -> Stage:
    return Stage.model_validate({
        "name": name,
        "needs": list(needs),
        "when": when,
        "steps": [{"name": f"{name}-step", "module": "shell", "args": {"cmd": "true"}}],
    })


def _wf(on_failure: tuple = (), stages: tuple | None = None) -> Workflow:
    stages = stages or (("build", ()), ("ship", ("build",)), ("notify", ()))
    return Workflow.model_validate({
        "name": "outcomes",
        "on_failure": list(on_failure),
        "stages": [{"name": n, "needs": list(needs),
                    "steps": [{"name": f"{n}-step", "module": "shell",
                               "args": {"cmd": "true"}}]}
                   for n, needs in stages],
    })


class TestOnFailureSet(unittest.TestCase):
    def test_reads_the_declaration(self):
        self.assertEqual(on_failure_stages(_wf(on_failure=("notify",))), {"notify"})

    def test_empty_when_nothing_declared(self):
        self.assertEqual(on_failure_stages(_wf()), set())


class TestBadDependencies(unittest.TestCase):
    STAGE = _stage("ship", needs=("build", "test"))

    def test_states_that_block(self):
        for state in ("failed", "canceled", "skipped"):
            with self.subTest(state=state):
                self.assertEqual(bad_dependencies(self.STAGE, {"build": state, "test": "success"}),
                                 ["build"])

    def test_states_that_do_not_block(self):
        for state in ("success", "pending", "running", "timed_out"):
            with self.subTest(state=state):
                self.assertEqual(bad_dependencies(self.STAGE, {"build": state, "test": "success"}),
                                 [])

    def test_keeps_declaration_order_and_names_every_blocker(self):
        self.assertEqual(
            bad_dependencies(self.STAGE, {"build": "failed", "test": "skipped"}),
            ["build", "test"],
        )

    def test_unknown_dependency_is_not_a_blocker(self):
        # a stage that has no row yet is "not started", not "failed"
        self.assertEqual(bad_dependencies(self.STAGE, {}), [])

    def test_message_names_the_blockers(self):
        self.assertEqual(dependency_message(["build", "test"]),
                         "Dependency stage did not succeed: build, test")


class TestCloseOutcome(unittest.TestCase):
    def test_no_reason_means_never_reached(self):
        outcome = close_outcome(_stage("a"), {})
        self.assertEqual((outcome.status, outcome.message), ("skipped", NOT_EXECUTED_MESSAGE))

    def test_on_failure_wins_over_a_bad_dependency(self):
        stage = _stage("notify", needs=("build",))
        outcome = close_outcome(stage, {"build": "failed"}, on_failure={"notify"}, canceled=True)
        self.assertEqual((outcome.status, outcome.message), ("skipped", ON_FAILURE_MESSAGE))

    def test_bad_dependency_is_skipped_not_canceled(self):
        # a stage that never got the chance must not look canceled: that fires the rollback
        stage = _stage("ship", needs=("build",))
        outcome = close_outcome(stage, {"build": "failed"}, canceled=True)
        self.assertEqual(outcome.status, "skipped")
        self.assertEqual(outcome.message, "Dependency stage did not succeed: build")

    def test_cancel(self):
        outcome = close_outcome(_stage("ship"), {}, canceled=True)
        self.assertEqual((outcome.status, outcome.message), ("canceled", CANCELED_MESSAGE))

    def test_workflow_timeout_closes_like_cancel(self):
        outcome = close_outcome(_stage("ship"), {}, timed_out=True)
        self.assertEqual(outcome.status, "canceled")

    def test_order_is_on_failure_then_dependency_then_cancel_then_unreached(self):
        stage = _stage("notify", needs=("build",))
        seen = [
            close_outcome(stage, {"build": "failed"}, on_failure={"notify"}).status,
            close_outcome(stage, {"build": "failed"}).message,
            close_outcome(stage, {}, canceled=True).status,
            close_outcome(stage, {}).message,
        ]
        self.assertEqual(seen, ["skipped", "Dependency stage did not succeed: build",
                                "canceled", NOT_EXECUTED_MESSAGE])


class TestStageStatus(unittest.TestCase):
    CASES = (
        (["success", "success"], "success"),
        (["success", "skipped"], "success"),
        (["success", "failed"], "failed"),
        # an expired approval gate fails the stage: nobody said yes, so the work did not happen
        (["success", "timed_out"], "failed"),
        (["timed_out"], "failed"),
        (["skipped", "skipped"], "skipped"),
        # cancel wins over a failure in the same stage: the user pulled the plug
        (["canceled", "failed"], "canceled"),
        (["failed", "canceled"], "canceled"),
        # no step reached the aggregation is not a success (only the first execution guarded
        # this before; now both callers get it)
        ([], "skipped"),
    )

    def test_table(self):
        for statuses, expected in self.CASES:
            with self.subTest(statuses=statuses):
                self.assertEqual(stage_status(statuses), expected)


class TestFailedStages(unittest.TestCase):
    WF = _wf(on_failure=("notify",))

    def test_names_in_declaration_order(self):
        results = {"build": "failed", "ship": "success", "notify": "success"}
        self.assertEqual(failed_stages(self.WF.stages, results, {"notify"}), ["build"])

    def test_a_failed_rollback_is_not_a_second_cause(self):
        results = {"build": "failed", "ship": "skipped", "notify": "failed"}
        self.assertEqual(failed_stages(self.WF.stages, results, {"notify"}), ["build"])

    def test_nothing_failed(self):
        results = {"build": "success", "ship": "success", "notify": "skipped"}
        self.assertEqual(failed_stages(self.WF.stages, results, {"notify"}), [])


if __name__ == "__main__":
    unittest.main()
