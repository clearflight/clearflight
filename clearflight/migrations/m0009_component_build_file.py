"""Component build-file path for version probing.

Releasing a component reads the build file (pom.xml / package.json / …) on the chosen branch
to suggest the version. The path is per-component metadata: one TEXT column on `components`,
empty by default (the release dialog then falls back to tags and the suggested version).

The path is a repository-relative path (`pom.xml`, `server/package.json`); an absolute path or
one containing `..` is never valid and is rejected by the service layer.

Additive and idempotent DDL, as required since 2.15.2.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from ..core.config import Settings

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    from ..core.db import Connection

VERSION = 9
NAME = "0009_component_build_file"

_DDL = [
    """ALTER TABLE components ADD COLUMN IF NOT EXISTS build_file TEXT NOT NULL DEFAULT ''""",
]

CHECKSUM_SOURCE = "\n".join(_DDL)


def upgrade(conn: "Connection", settings: Settings) -> None:  # noqa: ARG001
    """Run the DDL in order, inside the migration transaction."""
    for statement in _DDL:
        conn.execute(statement)
