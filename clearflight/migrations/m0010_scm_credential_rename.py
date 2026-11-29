"""Rename `applications.workflow_credential` to `scm_credential`.

The SCM credential used to belong to the workflow source (the `workflow_` prefix), but it now
serves two readers: workflow sync *and* the component refs / build-file reader, both of which
shell out to `git` with this application's token. The column is renamed so the name says what
it is, and a single value per application is the model.

A column rename is not expressible as additive `ADD COLUMN` DDL, so this uses an idempotent
guard: run the rename only while the old column still exists. Fresh databases run m0001 (which
still creates `workflow_credential` as the frozen baseline) and then this migration renames it,
so every database ends up with `scm_credential` regardless of how old it is.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from ..core.config import Settings

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    from ..core.db import Connection

VERSION = 10
NAME = "0010_scm_credential_rename"

_DDL = [
    """DO $$
    BEGIN
        IF EXISTS (
            SELECT 1 FROM information_schema.columns
             WHERE table_name = 'applications' AND column_name = 'workflow_credential'
        ) THEN
            ALTER TABLE applications RENAME COLUMN workflow_credential TO scm_credential;
        END IF;
    END $$""",
]

CHECKSUM_SOURCE = "\n".join(_DDL)


def upgrade(conn: "Connection", settings: Settings) -> None:  # noqa: ARG001
    """Run the DDL in order, inside the migration transaction."""
    for statement in _DDL:
        conn.execute(statement)
