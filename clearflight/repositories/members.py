"""Data access layer for application members (user x application x role).

A role is not an attribute of a person but of the "person belongs to an application" relation.
The same person can be admin in application A, developer in application B, and absent in
application C. Every permission check reads the role from here.

SQL only; role validity and the last-admin protection rules live in the service layer.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..core.db import ConnectionPool


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class MemberRepository:
    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    # ---------------------------------------------------------------- queries

    def list_for_app(self, app_id: str, limit: int = 500) -> List[Dict[str, Any]]:
        """Members of one application (joined with the user, so pages need no extra lookups)."""
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT m.application_id, m.user_id, m.role, m.created_at, m.created_by,"
                "       u.username, u.display_name, u.disabled, u.last_login_at"
                "  FROM application_members m"
                "  JOIN users u ON u.id = m.user_id"
                " WHERE m.application_id = %s"
                " ORDER BY CASE m.role WHEN 'admin' THEN 0 ELSE 1 END, u.username ASC"
                " LIMIT %s",
                (app_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def get(self, app_id: str, user_id: str) -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT * FROM application_members WHERE application_id=%s AND user_id=%s",
                (app_id, user_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def role_of(self, app_id: str, user_id: str) -> str:
        """Role of this user in this application; empty string when not a member."""
        if not app_id or not user_id:
            return ""
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT role FROM application_members WHERE application_id=%s AND user_id=%s",
                (app_id, user_id),
            ).fetchone()
        return str(row["role"]) if row else ""

    def list_for_user(self, user_id: str) -> List[Dict[str, Any]]:
        """All applications a user joined (for the top-bar switcher and "what can I see")."""
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT m.application_id, m.role, a.name, a.secret"
                "  FROM application_members m"
                "  JOIN applications a ON a.id = m.application_id"
                " WHERE m.user_id = %s"
                " ORDER BY a.name ASC",
                (user_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def count_admins(self, app_id: str, exclude_user_id: str = "") -> int:
        sql = ("SELECT COUNT(*) AS n FROM application_members"
               " WHERE application_id=%s AND role='admin'")
        args: tuple = (app_id,)
        if exclude_user_id:
            sql += " AND user_id<>%s"
            args = (app_id, exclude_user_id)
        with self.pool.acquire() as conn:
            row = conn.execute(sql, args).fetchone()
        return int(row["n"] if row else 0)

    def count_by_role(self, app_id: str, role: str) -> int:
        """Number of members whose primary role is `role` (only application_members.role)."""
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT COUNT(*) n FROM application_members"
                " WHERE application_id=%s AND role=%s", (app_id, role)).fetchone()
        return int(row["n"]) if row else 0

    def is_admin_anywhere(self, user_id: str) -> bool:
        """Whether the user is admin in any application — decides if they may create new ones."""
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT 1 FROM application_members WHERE user_id=%s AND role='admin' LIMIT 1",
                (user_id,),
            ).fetchone()
        return row is not None

    # ---------------------------------------------------------------- writes

    def add(self, app_id: str, user_id: str, role: str = "developer",
            created_by: str = "") -> None:
        with self.pool.transaction() as conn:
            conn.execute(
                "INSERT INTO application_members(application_id, user_id, role,"
                " created_at, created_by) VALUES(%s,%s,%s,%s,%s)",
                (app_id, user_id, role, _now(), created_by or ""),
            )

    def update_role(self, app_id: str, user_id: str, role: str) -> None:
        with self.pool.transaction() as conn:
            conn.execute(
                "UPDATE application_members SET role=%s WHERE application_id=%s AND user_id=%s",
                (role, app_id, user_id),
            )

    def remove(self, app_id: str, user_id: str) -> None:
        with self.pool.transaction() as conn:
            conn.execute(
                "DELETE FROM application_members WHERE application_id=%s AND user_id=%s",
                (app_id, user_id),
            )
