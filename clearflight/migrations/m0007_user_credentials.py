"""Personal (user-level) credentials: an owner on `credentials`, and a schedule owner.

The credential store was application-level only: `UNIQUE(application_id, name)` and every
query keyed on `application_id`. That is the right shape for a team service account (a Jira
bot, a deploy key), and the wrong shape for "the token that belongs to Alice": a Jenkins or
Jira token is issued to a person, expires with that person's access, and must never be shared
with the application's other members.

Two additive changes, in place rather than in a second table:

* `credentials.owner_type` / `owner_id`. Every existing row stays `application` with a NULL
  owner, so the old queries keep their meaning; a personal row carries `owner_type='user'`
  and `owner_id = users.id` (ON DELETE CASCADE: deleting the account removes the tokens it
  held). `application_id` is ignored for personal rows -- a token is the person's, not the
  tenant's, and the partial unique index says so.
* `schedules.owner_user_id`. A cron job that needs a personal token runs **as its creator**;
  without storing who that is, a 2am release would have no identity to resolve. Backfilled
  from `created_by` (a username) so existing rows keep a chance of working; rows whose
  creator no longer exists keep an empty owner and fail preflight with a named error rather
  than silently falling back to the service account.

The unique constraint `(application_id, name)` is replaced by two **partial** unique indexes:
one per application, one per user. That is what makes "Alice's jira" and "the team's jira"
different credentials rather than a collision -- and it is enforced by the database, not by
a check in the service that a later code path can forget.

Additive and idempotent DDL, as required since 2.15.2.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from ..core.config import Settings

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    from ..core.db import Connection

VERSION = 7
NAME = "0007_user_credentials"

_DDL = [
    "ALTER TABLE credentials ADD COLUMN IF NOT EXISTS owner_type TEXT NOT NULL"
    " DEFAULT 'application'",
    "ALTER TABLE credentials ADD COLUMN IF NOT EXISTS owner_id TEXT",
    "ALTER TABLE credentials ADD COLUMN IF NOT EXISTS expires_at TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE credentials ADD COLUMN IF NOT EXISTS last_used_at TEXT NOT NULL DEFAULT ''",
    """DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint
                 WHERE conname = 'credentials_owner_type_check') THEN
    ALTER TABLE credentials ADD CONSTRAINT credentials_owner_type_check
      CHECK (owner_type IN ('application', 'user'));
  END IF;
END $$""",
    """DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint
                 WHERE conname = 'credentials_owner_present') THEN
    ALTER TABLE credentials ADD CONSTRAINT credentials_owner_present
      CHECK (owner_type <> 'user' OR (owner_id IS NOT NULL AND owner_id <> ''));
  END IF;
END $$""",
    """DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint
                 WHERE conname = 'credentials_owner_id_fkey') THEN
    ALTER TABLE credentials ADD CONSTRAINT credentials_owner_id_fkey
      FOREIGN KEY (owner_id) REFERENCES users(id) ON DELETE CASCADE;
  END IF;
END $$""",
    # One name per application (unchanged meaning), one name per person.
    "ALTER TABLE credentials DROP CONSTRAINT IF EXISTS credentials_application_id_name_key",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_credentials_app_name"
    " ON credentials(application_id, name) WHERE owner_type = 'application'",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_credentials_user_name"
    " ON credentials(owner_id, name) WHERE owner_type = 'user'",
    "CREATE INDEX IF NOT EXISTS idx_credentials_owner"
    " ON credentials(owner_id) WHERE owner_type = 'user'",
    "ALTER TABLE schedules ADD COLUMN IF NOT EXISTS owner_user_id TEXT NOT NULL DEFAULT ''",
    """UPDATE schedules SET owner_user_id = u.id
  FROM users u
 WHERE schedules.owner_user_id = ''
   AND schedules.created_by <> ''
   AND u.username = schedules.created_by""",
]

CHECKSUM_SOURCE = "\n".join(_DDL)


def upgrade(conn: "Connection", settings: Settings) -> None:  # noqa: ARG001
    """Run the DDL in order, inside the migration transaction."""
    for statement in _DDL:
        conn.execute(statement)
