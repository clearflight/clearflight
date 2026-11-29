"""Run ledger templates: an application's own field list for a pipeline run.

A run already holds everything a reader needs -- the run row, the variables it was started
with, the context its steps wrote, its artifacts, and the reports its steps produced. What it
does not hold is **which of those things this team records**, in what order, under what label.
That is a schema, it belongs to the application, and it is one row here.

One template per workflow (`UNIQUE(application_id, workflow)`): the question "which ledger does
this run have" must be answerable from the data, not from a user preference. `workflow` is
therefore NOT NULL and non-empty -- there is no application-wide fallback, because a ledger
that silently applies to pipelines nobody configured reads as "somebody set this up for me".

Nothing here is written at run time. The ledger is resolved from existing rows on every read
(`services/ledger_templates.py`), so this table holds a schema and never a snapshot. Additive
and idempotent DDL, as required since 2.15.2.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from ..core.config import Settings

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    from ..core.db import Connection

VERSION = 6
NAME = "0006_ledger_templates"

_DDL = [
    """CREATE TABLE IF NOT EXISTS ledger_templates (
  id             TEXT PRIMARY KEY,
  application_id TEXT NOT NULL,
  name           TEXT NOT NULL,
  display        TEXT NOT NULL DEFAULT '',
  description    TEXT NOT NULL DEFAULT '',
  workflow       TEXT NOT NULL,
  sections_json  TEXT NOT NULL DEFAULT '[]',
  fields_json    TEXT NOT NULL DEFAULT '[]',
  fields_version INTEGER NOT NULL DEFAULT 1,
  rev            INTEGER NOT NULL DEFAULT 1 CHECK (rev >= 1),
  updated_ns     BIGINT NOT NULL,
  created_at     TEXT NOT NULL,
  created_by     TEXT NOT NULL DEFAULT '',
  updated_at     TEXT NOT NULL,
  updated_by     TEXT NOT NULL DEFAULT '',
  UNIQUE (application_id, name),
  UNIQUE (application_id, workflow)
)""",
    "CREATE INDEX IF NOT EXISTS idx_ledger_templates_app"
    " ON ledger_templates(application_id, workflow)",
    """DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ledger_templates_workflow_set') THEN
    ALTER TABLE ledger_templates ADD CONSTRAINT ledger_templates_workflow_set
      CHECK (workflow <> '');
  END IF;
END $$""",
    """DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint
                 WHERE conname = 'ledger_templates_sections_array') THEN
    ALTER TABLE ledger_templates ADD CONSTRAINT ledger_templates_sections_array
      CHECK (jsonb_typeof(sections_json::jsonb) = 'array') NOT VALID;
  END IF;
END $$""",
    """DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint
                 WHERE conname = 'ledger_templates_fields_array') THEN
    ALTER TABLE ledger_templates ADD CONSTRAINT ledger_templates_fields_array
      CHECK (jsonb_typeof(fields_json::jsonb) = 'array') NOT VALID;
  END IF;
END $$""",
]

CHECKSUM_SOURCE = "\n".join(_DDL)


def upgrade(conn: "Connection", settings: Settings) -> None:  # noqa: ARG001
    """Run the DDL in order, inside the migration transaction."""
    for statement in _DDL:
        conn.execute(statement)
