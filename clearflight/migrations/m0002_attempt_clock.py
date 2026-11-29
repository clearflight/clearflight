"""The first migration after the schema was frozen.

2.15.1 and earlier built every database from `m0001_initial` alone and refused to start
against a database built by different code. That is still true for the *layout* — but
"a rerun is a new attempt" needs one column that the frozen baseline cannot have, and a
database in the wild must keep its rows. So this migration is additive and idempotent:
`ADD COLUMN IF NOT EXISTS` with a default, no rewrite, no data loss.

The column itself:

* `runs.attempt_started_at` -- when the **current** attempt started. `runs.started_at` is
  the run's original start and stays that way: it is what `{{ now }}` reproduces on a
  rerun and what the detail page shows. The workflow `timeout` is a budget for one
  attempt, so it is measured from this column, falling back to `started_at` for rows
  written before this migration (and for runs that never reran).
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from ..core.config import Settings

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    from ..core.db import Connection

VERSION = 2
NAME = "0002_attempt_clock"

#: `IF NOT EXISTS` because a database built after this release runs `m0001_initial` and then
#: this file in the same transaction; the baseline is frozen and must not learn the column.
_DDL = [
    "ALTER TABLE runs ADD COLUMN IF NOT EXISTS attempt_started_at TEXT NOT NULL DEFAULT ''",
]

CHECKSUM_SOURCE = "\n".join(_DDL)


def upgrade(conn: "Connection", settings: Settings) -> None:  # noqa: ARG001
    """Run the DDL in order, inside the migration transaction."""
    for statement in _DDL:
        conn.execute(statement)
