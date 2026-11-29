"""Labels on the release ledger.

A component's `tags:` answers "what is this thing"; a release has no such thing, so "the
hot-fixes we tagged for the postmortem" could only live in the run's params or in somebody's
memory. This adds `releases.tags_json` — same shape and same rules as `components.tags_json`
(see `services/labels.py`), so one chip vocabulary covers both pages.

Additive and idempotent: existing ledger rows get `[]` (untagged), which is exactly what they
are. The CHECK constraint is added `NOT VALID` so the migration does not scan (and lock) a
large ledger; new writes are still validated, and every writer goes through `json.dumps`.

No index on the labels themselves: the search runs after `application_id` narrows the ledger
to a few thousand rows, and an expression index would have to match the case-insensitive
comparison exactly. If a deployment ever has a six-figure ledger, the fix is a `release_tags`
side table, not a GIN index on this column.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from ..core.config import Settings

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    from ..core.db import Connection

VERSION = 4
NAME = "0004_release_tags"

_DDL = [
    "ALTER TABLE releases ADD COLUMN IF NOT EXISTS tags_json TEXT NOT NULL DEFAULT '[]'",
    """DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'releases_tags_json_array') THEN
    ALTER TABLE releases ADD CONSTRAINT releases_tags_json_array
      CHECK (jsonb_typeof(tags_json::jsonb) = 'array') NOT VALID;
  END IF;
END $$""",
]

CHECKSUM_SOURCE = "\n".join(_DDL)


def upgrade(conn: "Connection", settings: Settings) -> None:  # noqa: ARG001
    """Run the DDL in order, inside the migration transaction."""
    for statement in _DDL:
        conn.execute(statement)
