"""Add the `waiting` status for gates parked on a person.

A step waiting at a manual trigger / input gate used to be stored as `manual`, while the run
and its release stayed `running`. The UI therefore showed an active release as running for as
long as somebody took to approve it. `waiting` is now a first-class status on steps, stages,
runs and releases: a parked step is `waiting`, and the run/release it blocks reports `waiting`
too instead of `running`.

The existing CHECK constraints are widened rather than replaced with a rebuild, and old
`manual` step rows are moved to `waiting` so behaviour does not depend on when the row was
written. `manual` stays allowed in the constraints for rolling upgrades.

A CHECK constraint change cannot be expressed as `ADD COLUMN`, so this migration drops and
recreates the four named constraints; every statement is idempotent and runs in the migration
transaction like the others.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from ..core.config import Settings

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    from ..core.db import Connection

VERSION = 11
NAME = "0011_waiting_status"

_DDL = [
    "UPDATE step_runs SET status='waiting' WHERE status='manual'",
    "UPDATE stage_runs SET status='waiting' WHERE status='manual'",
    "ALTER TABLE runs DROP CONSTRAINT IF EXISTS runs_status_check",
    "ALTER TABLE runs ADD CONSTRAINT runs_status_check CHECK("
    "status IN ('pending','running','waiting','success','failed','skipped','canceled','timed_out'))",
    "ALTER TABLE stage_runs DROP CONSTRAINT IF EXISTS stage_runs_status_check",
    "ALTER TABLE stage_runs ADD CONSTRAINT stage_runs_status_check CHECK("
    "status IN ('pending','running','waiting','success','failed','skipped','canceled',"
    "'timed_out','manual'))",
    "ALTER TABLE step_runs DROP CONSTRAINT IF EXISTS step_runs_status_check",
    "ALTER TABLE step_runs ADD CONSTRAINT step_runs_status_check CHECK("
    "status IN ('pending','running','waiting','success','failed','skipped','canceled',"
    "'timed_out','manual'))",
    "ALTER TABLE releases DROP CONSTRAINT IF EXISTS releases_status_check",
    "ALTER TABLE releases ADD CONSTRAINT releases_status_check CHECK("
    "status IN ('pending','running','waiting','success','failed','skipped','canceled',"
    "'timed_out'))",
]

CHECKSUM_SOURCE = "\n".join(_DDL)


def upgrade(conn: "Connection", settings: Settings) -> None:  # noqa: ARG001
    """Run the DDL in order, inside the migration transaction."""
    for statement in _DDL:
        conn.execute(statement)
