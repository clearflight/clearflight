"""Verdict rules as pure functions: when a stage may run, how it closes, what fails a run.

These rules used to be spelled out in five places in `engine.py` (`_advance_stages`,
`_advance_stage`, `_settle_stage`, `_finish`, `_rerun`), and the copies had begun to disagree:
the rerun's step -> stage aggregation had no branch for a `timed_out` step (an expired approval
gate) and no guard for an empty list, where the first execution treats a timed-out gate as a
failed stage. The rerun path normally parks before it aggregates, so that divergence was latent
rather than a live bug -- which is exactly the kind that is cheap to remove now and expensive to
find later.

Everything here is a function of stage objects and already-decided statuses: no database, no
clock, no engine state. That is what makes the rule testable as a table instead of through
five integration cases.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, List, Mapping, Sequence, Set

from .schema import Stage, Workflow

#: Shown on a stage that only exists for the failure path.
ON_FAILURE_MESSAGE = "on_failure stage: only runs on failure"
#: Shown on a stage nobody reached (cancel landed before it started, or the run finished).
NOT_EXECUTED_MESSAGE = "Not executed"
CANCELED_MESSAGE = "Canceled"
DEPENDENCY_PREFIX = "Dependency stage did not succeed: "

#: A dependency in one of these states must not be followed. `skipped` blocks exactly like
#: `failed`: the stage never produced its outputs, so running downstream would render its
#: templates against empty variables and call that success.
BLOCKING_DEPENDENCIES = frozenset({"failed", "canceled", "skipped"})


@dataclass(frozen=True)
class Outcome:
    """A stage that is closed without running: its final status and the UI message."""

    status: str
    message: str


def on_failure_stages(wf: Workflow) -> Set[str]:
    """The stages declared in `on_failure`, as a set (membership is all anyone needs)."""
    return set(wf.on_failure or [])


def bad_dependencies(stage: Stage, results: Mapping[str, str]) -> List[str]:
    """`needs` entries whose final state means this stage must not run, in declared order."""
    return [d for d in stage.needs if results.get(d) in BLOCKING_DEPENDENCIES]


def dependency_message(names: Sequence[str]) -> str:
    """One sentence naming every blocking dependency, so the log answers "which one"."""
    return DEPENDENCY_PREFIX + ", ".join(names)


def close_outcome(stage: Stage, results: Mapping[str, str], *,
                  on_failure: Iterable[str] = (), canceled: bool = False,
                  timed_out: bool = False) -> Outcome:
    """Why this stage is being closed without running. The order is the contract:

    1. an `on_failure` stage never runs in the main flow -- it waits for a verdict
    2. a stage behind a bad dependency is `skipped`, not `canceled`: it never got the chance,
       and calling it canceled would fire the rollback path on a plain cancel
    3. a cancel / workflow timeout cancels whatever is left
    4. anything else was simply never reached
    """
    if stage.name in on_failure:
        return Outcome("skipped", ON_FAILURE_MESSAGE)
    bad = bad_dependencies(stage, results)
    if bad:
        return Outcome("skipped", dependency_message(bad))
    if canceled or timed_out:
        return Outcome("canceled", CANCELED_MESSAGE)
    return Outcome("skipped", NOT_EXECUTED_MESSAGE)


def stage_status(statuses: Iterable[str]) -> str:
    """Aggregate the step verdicts of one stage into the stage's verdict.

    Order: `canceled` > `failed` > all `skipped` > `success`. An expired approval gate is a
    `timed_out` step and counts as failed -- nobody said yes, so the work behind it did not
    happen, and calling that `success` is how an abandoned gate used to end a run green.
    An empty list is not a success either: no step reached the aggregation.
    """
    seen = list(statuses)
    if any(s == "canceled" for s in seen):
        return "canceled"
    if any(s in ("failed", "timed_out") for s in seen):
        return "failed"
    if not seen or all(s == "skipped" for s in seen):
        return "skipped"
    return "success"


def failed_stages(stages: Sequence[Stage], results: Mapping[str, str],
                  on_failure: Iterable[str]) -> List[str]:
    """Stages that make the run `failed`, in declaration order.

    A failed `on_failure` stage is not a second cause: the main flow already failed, and the
    rollback's own breakage is reported on that stage's row.
    """
    return [s.name for s in stages
            if s.name not in on_failure and results.get(s.name) == "failed"]
