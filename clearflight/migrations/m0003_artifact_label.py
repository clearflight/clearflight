"""Named artifacts: give a collected file a handle that a template can reference.

Until now `artifacts:` was a list of globs and the result was only visible in the UI. A
later step that needed the path had to re-derive it ("the tar is always dist/app.tar.gz"),
which is exactly the kind of duplicated knowledge that breaks the day the build changes its
output directory.

`artifacts: [{name: package, path: dist/*.tar.gz}]` records `label='package'` on the rows
produced by that entry, and the engine exposes `{{ artifacts.<stage>.package }}`.

Additive and idempotent, like `m0002`: a database in the wild keeps its artifact rows, they
simply get `label=''` (unnamed, not exposed) until something collects again with a name.

`UNIQUE(run_id, rel_path)` from the baseline still holds — a file collected twice is still one
row, so the second collection updates the label rather than inserting a duplicate.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from ..core.config import Settings

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    from ..core.db import Connection

VERSION = 3
NAME = "0003_artifact_label"

_DDL = [
    "ALTER TABLE artifacts ADD COLUMN IF NOT EXISTS label TEXT NOT NULL DEFAULT ''",
    # Lookup is always "all named artifacts of this run", never "by label alone"
    "CREATE INDEX IF NOT EXISTS idx_artifacts_run_label ON artifacts(run_id, label)",
]

CHECKSUM_SOURCE = "\n".join(_DDL)


def upgrade(conn: "Connection", settings: Settings) -> None:  # noqa: ARG001
    """Run the DDL in order, inside the migration transaction."""
    for statement in _DDL:
        conn.execute(statement)
