"""Single-row bootstrap gate for the first registration.

The first account is the system administrator and the `admin` of the default application, and
that decision used to be "count the users, then create one" -- two separate statements that two
concurrent registrations could both see as "zero", producing two system administrators.

The fix is a single-row table enforced by the database: `id` is a primary key and a CHECK
limits it to 1, so exactly one INSERT can ever succeed. Registration does
`INSERT ... ON CONFLICT (id) DO NOTHING`; the caller whose rowcount is 1 is the first user,
everyone after is a developer. This is a schema-level "first init happens once" guarantee, not
a check a later code path can forget.

Additive and idempotent DDL, as required since 2.15.2.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from ..core.config import Settings

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    from ..core.db import Connection

VERSION = 8
NAME = "0008_bootstrap_gate"

_DDL = [
    """CREATE TABLE IF NOT EXISTS system_bootstrap (
        id INTEGER PRIMARY KEY,
        completed_at TEXT NOT NULL DEFAULT '',
        username TEXT NOT NULL DEFAULT '',
        CONSTRAINT system_bootstrap_single_row CHECK (id = 1)
    )""",
]

CHECKSUM_SOURCE = "\n".join(_DDL)


def upgrade(conn: "Connection", settings: Settings) -> None:  # noqa: ARG001
    """Run the DDL in order, inside the migration transaction."""
    for statement in _DDL:
        conn.execute(statement)
