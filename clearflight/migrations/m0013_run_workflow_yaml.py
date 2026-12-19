"""Persist the run's workflow snapshot in PostgreSQL.

The snapshot used to live only in `run_dir/workflow.yml` on the machine that submitted the
run. With more than one instance that file is node-local: a run claimed by another instance
(restart, failover, load-balanced API) could not read its own workflow definition and failed
with "Workflow snapshot is missing or invalid".

The raw YAML text now lives in `runs.workflow_yaml`. The per-run file is still written as a
best-effort local cache for compatibility, and old rows with an empty column keep falling back
to the file. Additive and idempotent as required by the migration rules.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from ..core.config import Settings

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    from ..core.db import Connection

VERSION = 13
NAME = "0013_run_workflow_yaml"

_DDL = [
    "ALTER TABLE runs ADD COLUMN IF NOT EXISTS workflow_yaml TEXT NOT NULL DEFAULT ''",
]

CHECKSUM_SOURCE = "\n".join(_DDL)


def upgrade(conn: "Connection", settings: Settings) -> None:  # noqa: ARG001
    """Run the DDL in order, inside the migration transaction."""
    for statement in _DDL:
        conn.execute(statement)
