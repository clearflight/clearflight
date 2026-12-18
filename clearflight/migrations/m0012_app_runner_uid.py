"""Per-application execution identity: one numeric UID per tenant.

Every step used to run as the single `clearflight-runner` account, so a step in application A
could read application B's workspace, artifacts and plaintext credential files whenever the
path was guessable. The engine now drops each step to a per-application UID; the mapping lives
in the database so every instance (and every restart) resolves the same identity.

The column stays nullable for rolling upgrades and for rows inserted by old code; the service
allocates one on application creation and backfills a missing value before a run needs it. The
sequence starts at 2,000,000 to stay clear of system accounts and ends at 2,999,999 (well
inside signed 32-bit UID/PostgreSQL limits). It never wraps: a UID is not reused after an
application is deleted, so a stray process can never inherit a later tenant's files.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from ..core.config import Settings

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    from ..core.db import Connection

VERSION = 12
NAME = "0012_app_runner_uid"

APP_UID_MIN = 2_000_000
APP_UID_MAX = 2_999_999

_DDL = [
    "CREATE SEQUENCE IF NOT EXISTS applications_runner_uid_seq"
    f" START WITH {APP_UID_MIN} MINVALUE {APP_UID_MIN} MAXVALUE {APP_UID_MAX}",
    "ALTER TABLE applications ADD COLUMN IF NOT EXISTS runner_uid BIGINT",
    "UPDATE applications SET runner_uid = nextval('applications_runner_uid_seq')"
    " WHERE runner_uid IS NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_applications_runner_uid"
    " ON applications(runner_uid)",
]

CHECKSUM_SOURCE = "\n".join(_DDL)


def upgrade(conn: "Connection", settings: Settings) -> None:
    """Run the DDL in order, inside the migration transaction.

    The sequence bounds come from `execution.app_uid_min/max` on a fresh database (defaults
    match the constants above). Narrowing the range later does not move existing rows.
    """
    lo = int(getattr(settings, "app_uid_min", APP_UID_MIN))
    hi = int(getattr(settings, "app_uid_max", APP_UID_MAX))
    if not (1 <= lo <= hi <= 2_147_483_647):
        raise ValueError(f"invalid application UID range {lo}-{hi}")
    statements = [
        "CREATE SEQUENCE IF NOT EXISTS applications_runner_uid_seq"
        f" START WITH {lo} MINVALUE {lo} MAXVALUE {hi}",
        *_DDL[1:],
    ]
    for statement in statements:
        conn.execute(statement)
