"""Data access layer for application API clients (`application_clients`).

The plaintext secret is never stored: only its sha256 and a 6-character hint. Rotation = swap the
hash; revocation = write `revoked_at` (keeping the row so audit still says "who this was").
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..core.db import ConnectionPool


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _map(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    return dict(row) if row is not None else None


class ClientRepository:
    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    def create(self, client_id: str, application_id: str, name: str,
               secret_hash: str, secret_hint: str, created_by: str = "") -> None:
        now = _now()
        with self.pool.transaction() as conn:
            conn.execute(
                "INSERT INTO application_clients"
                "(id, application_id, name, secret_hash, secret_hint,"
                " created_at, created_by, last_used_at, revoked_at)"
                " VALUES(%s,%s,%s,%s,%s,%s,%s, '', '')",
                (client_id, application_id, name or "", secret_hash,
                 secret_hint, now, created_by or ""),
            )

    def get(self, client_id: str) -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT * FROM application_clients WHERE id=%s", (client_id,)).fetchone()
        return _map(row)

    def list_by_app(self, application_id: str,
                    include_revoked: bool = False) -> List[Dict[str, Any]]:
        sql = ("SELECT * FROM application_clients WHERE application_id=%s"
               + ("" if include_revoked else " AND revoked_at=''")
               + " ORDER BY created_at, id")
        with self.pool.acquire() as conn:
            rows = conn.execute(sql, (application_id,)).fetchall()
        return [dict(r) for r in rows]

    def touch(self, client_id: str) -> None:
        """Record one successful use (ops troubleshooting: "is this key still used lately?")."""
        with self.pool.transaction() as conn:
            conn.execute("UPDATE application_clients SET last_used_at=%s WHERE id=%s",
                         (_now(), client_id))

    def set_secret(self, client_id: str, secret_hash: str, secret_hint: str) -> None:
        with self.pool.transaction() as conn:
            conn.execute(
                "UPDATE application_clients SET secret_hash=%s, secret_hint=%s, revoked_at=''"
                " WHERE id=%s", (secret_hash, secret_hint, client_id))

    def revoke(self, client_id: str) -> None:
        with self.pool.transaction() as conn:
            conn.execute("UPDATE application_clients SET revoked_at=%s WHERE id=%s AND revoked_at=''",
                         (_now(), client_id))
