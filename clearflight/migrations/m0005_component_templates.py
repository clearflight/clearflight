"""Component templates: an application-defined field schema for its components.

A component has seven fixed attributes (`display` / `description` / `repo` / `branch` /
`owner` / `tags` / `default_version`). What else a team needs to record is the team's
business: `runtime=jdk17`, `replicas=3`, `data_classification=internal`. Until now that
only fit into `description` (one line, unsearchable) or `tags` (strings, untyped).

`component_templates` holds that schema: an ordered list of field definitions in
`fields_json`, scoped to one application. `components.template_id` points at it and
`components.custom_json` holds the values. A component with `template_id IS NULL` -- which
is every component created before 3.2.0 -- keeps behaving exactly as it did.

Additive and idempotent, as required since 2.15.2:

* `template_id` is nullable because a foreign key only accepts NULL, not `''`; NULL is the
  "no template" state and needs no backfill.
* `ON DELETE RESTRICT` is a backstop, not the user-facing answer: the service checks usage
  first and returns 409 with a component count, so nobody sees a constraint violation.
* `custom_json` is TEXT + `CHECK (jsonb_typeof(...) = 'object')`, the same shape as
  `tags_json` and `releases.tags_json`. The CHECK is added `NOT VALID` so the migration
  does not scan a table of components; new writes are still validated.
* Field definitions stay in one JSON column rather than a child table: they are always read
  and written as a whole list, and nothing ever asks for one field alone. A child table
  would add ordering, cascading and N round-trips for no query it can answer today.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from ..core.config import Settings

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    from ..core.db import Connection

VERSION = 5
NAME = "0005_component_templates"

_DDL = [
    """CREATE TABLE IF NOT EXISTS component_templates (
  id             TEXT PRIMARY KEY,
  application_id TEXT NOT NULL,
  name           TEXT NOT NULL,
  display        TEXT NOT NULL DEFAULT '',
  description    TEXT NOT NULL DEFAULT '',
  fields_json    TEXT NOT NULL DEFAULT '[]',
  fields_version INTEGER NOT NULL DEFAULT 1,
  rev            INTEGER NOT NULL DEFAULT 1 CHECK (rev >= 1),
  updated_ns     BIGINT NOT NULL,
  created_at     TEXT NOT NULL,
  created_by     TEXT NOT NULL DEFAULT '',
  updated_at     TEXT NOT NULL,
  updated_by     TEXT NOT NULL DEFAULT '',
  UNIQUE (application_id, name)
)""",
    "CREATE INDEX IF NOT EXISTS idx_component_templates_app"
    " ON component_templates(application_id, name)",
    "ALTER TABLE components ADD COLUMN IF NOT EXISTS template_id TEXT",
    "ALTER TABLE components ADD COLUMN IF NOT EXISTS custom_json TEXT NOT NULL DEFAULT '{}'",
    """DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'components_template_id_fkey') THEN
    ALTER TABLE components ADD CONSTRAINT components_template_id_fkey
      FOREIGN KEY (template_id) REFERENCES component_templates(id) ON DELETE RESTRICT;
  END IF;
END $$""",
    """DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'components_custom_json_object') THEN
    ALTER TABLE components ADD CONSTRAINT components_custom_json_object
      CHECK (jsonb_typeof(custom_json::jsonb) = 'object') NOT VALID;
  END IF;
END $$""",
    "CREATE INDEX IF NOT EXISTS idx_components_template"
    " ON components(application_id, template_id)",
]

CHECKSUM_SOURCE = "\n".join(_DDL)


def upgrade(conn: "Connection", settings: Settings) -> None:  # noqa: ARG001
    """Run the DDL in order, inside the migration transaction."""
    for statement in _DDL:
        conn.execute(statement)
