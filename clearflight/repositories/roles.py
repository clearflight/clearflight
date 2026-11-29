"""Application role repository: role definitions (`application_roles`) and member role grants
(`application_member_roles`).

Two things are stored separately:
- The **primary role** stays in `application_members.role` (admin / developer) and decides
  administrative rights
- **Custom roles** (qa / release-manager ...) live here and only answer "who can approve this step"

`roles_of()` merges both — callers (step approval gates) do not care whether a role is built-in
or custom.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from ..core.db import ConnectionPool


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class RoleRepository:
    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    # ------------------------------------------------------------ role definitions

    def list(self, app_id: str) -> List[Dict[str, Any]]:
        """All roles of the application: built-ins first, then by name."""
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT * FROM application_roles WHERE application_id=%s"
                " ORDER BY builtin DESC, name ASC", (app_id,)).fetchall()
        return [dict(r) for r in rows]

    def get(self, app_id: str, name: str) -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT * FROM application_roles WHERE application_id=%s AND name=%s",
                (app_id, name)).fetchone()
        return dict(row) if row else None

    def names(self, app_id: str) -> List[str]:
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT name FROM application_roles WHERE application_id=%s",
                (app_id,)).fetchall()
        return [r["name"] for r in rows]

    def create(self, app_id: str, name: str, display: str = "",
               description: str = "", builtin: bool = False,
               created_by: str = "") -> None:
        with self.pool.transaction() as conn:
            conn.execute(
                "INSERT INTO application_roles"
                "(application_id, name, display, description, builtin, created_at, created_by)"
                " VALUES(%s,%s,%s,%s,%s,%s,%s)",
                (app_id, name, display or name, description or "",
                 1 if builtin else 0, _now(), created_by or ""),
            )

    def delete(self, app_id: str, name: str) -> bool:
        with self.pool.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM application_roles WHERE application_id=%s AND name=%s",
                (app_id, name))
        return bool(cur.rowcount)

    def ensure_builtin(self, app_id: str) -> None:
        """Seed the built-in roles. Called when a new application is created — migrations only
        cover existing applications."""
        with self.pool.transaction() as conn:
            for name, display, desc in (
                ("admin", "Administrator",
                 "Manage application members and clean up data; can approve any approval gate"),
                ("developer", "Developer",
                 "Day-to-day work: release, run, edit components and credentials"),
            ):
                conn.execute(
                    "INSERT INTO application_roles"
                    "(application_id, name, display, description, builtin, created_at, created_by)"
                    " VALUES(%s,%s,%s,%s,1,%s,'bootstrap')"
                    " ON CONFLICT (application_id, name) DO NOTHING",
                    (app_id, name, display, desc, _now()))

    # ------------------------------------------------------------ member roles

    def roles_of(self, app_id: str, user_id: str) -> List[str]:
        """Roles of a member in this application: primary role + custom roles.

        The primary role is read from `application_members` (admin / developer),
        custom roles from `application_member_roles`.
        """
        out: List[str] = []
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT role FROM application_members WHERE application_id=%s AND user_id=%s",
                (app_id, user_id)).fetchone()
            if row and row["role"]:
                out.append(str(row["role"]))
            rows = conn.execute(
                "SELECT role FROM application_member_roles"
                " WHERE application_id=%s AND user_id=%s ORDER BY role", (app_id, user_id)).fetchall()
        out.extend(r["role"] for r in rows if r["role"] not in out)
        return out

    def roles_by_user(self, app_id: str) -> Dict[str, List[str]]:
        """{user_id: [custom roles...]}, for batch display in the member list (no primary role)."""
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT user_id, role FROM application_member_roles"
                " WHERE application_id=%s ORDER BY role", (app_id,)).fetchall()
        out: Dict[str, List[str]] = {}
        for r in rows:
            out.setdefault(r["user_id"], []).append(r["role"])
        return out

    def set_roles(self, app_id: str, user_id: str, roles: Iterable[str],
                  granted_by: str = "") -> None:
        """Replace all custom roles of a member (idempotent).

        The primary role is not changed here — `MemberRepository.update_role()` owns it, so one
        method never writes two places and the transaction cannot miss the other's result.
        """
        wanted = sorted({r for r in roles if r})
        now = _now()
        with self.pool.transaction() as conn:
            conn.execute(
                "DELETE FROM application_member_roles WHERE application_id=%s AND user_id=%s",
                (app_id, user_id))
            conn.executemany(
                "INSERT INTO application_member_roles"
                "(application_id, user_id, role, granted_at, granted_by) VALUES(%s,%s,%s,%s,%s)",
                [(app_id, user_id, r, now, granted_by or "") for r in wanted])

    def delete_member(self, app_id: str, user_id: str) -> None:
        with self.pool.transaction() as conn:
            conn.execute(
                "DELETE FROM application_member_roles WHERE application_id=%s AND user_id=%s",
                (app_id, user_id))

    def count_holders(self, app_id: str, role: str) -> int:
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT COUNT(*) n FROM application_member_roles"
                " WHERE application_id=%s AND role=%s", (app_id, role)).fetchone()
        return int(row["n"]) if row else 0
