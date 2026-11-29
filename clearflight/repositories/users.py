"""Data access layer for users and sessions.

A user is a global account (one credential per person, may join multiple applications); roles are
not here — see `repositories/members.py`. SQL only; password hashing and session expiry checks
live in the service layer.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..core.db import ConnectionPool

USER_FIELDS = {"display_name", "disabled"}
SESSION_FIELDS = {"last_seen_at", "user_agent"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _map(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    return dict(row) if row is not None else None


def _role_for_new_member(conn, app_id: str) -> str:
    """Role for a non-first registrant: admin only if the application has none yet."""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM application_members"
        " WHERE application_id=%s AND role='admin'", (app_id,)).fetchone()
    return "admin" if (row is None or int(row["n"]) == 0) else "developer"


class UserRepository:
    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    # ---------------------------------------------------------------- users

    def create(self, user_id: str, username: str, password_hash: str,
               display_name: str = "", is_system_admin: bool = False) -> None:
        now = _now()
        with self.pool.transaction() as conn:
            conn.execute(
                "INSERT INTO users(id, username, display_name, password_hash,"
                " disabled, is_system_admin, created_at, updated_at, last_login_at)"
                " VALUES(%s,%s,%s,%s,0,%s,%s,%s, '')",
                (user_id, username, display_name or "", password_hash,
                 1 if is_system_admin else 0, now, now),
            )

    def create_first(self, user_id: str, username: str, password_hash: str,
                     display_name: str, default_app_id: str) -> Dict[str, Any]:
        """Atomically create the account + default-app membership for a self-registration.

        The whole first-user decision runs in one transaction behind the single-row
        `system_bootstrap` gate: the INSERT into that table succeeds for exactly one caller
        (`ON CONFLICT DO NOTHING` returns a zero rowcount for everyone after), so two
        concurrent registrations can no longer both read "no users yet". The winner is the
        system administrator and the `admin` of the default application; later callers read
        the winner's committed membership and become developers.
        """
        now = _now()
        with self.pool.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO system_bootstrap(id, completed_at, username) VALUES(1,%s,%s)"
                " ON CONFLICT (id) DO NOTHING",
                (now, username),
            )
            first_user = cur.rowcount > 0
            role = "admin" if first_user else _role_for_new_member(conn, default_app_id)
            conn.execute(
                "INSERT INTO users(id, username, display_name, password_hash,"
                " disabled, is_system_admin, created_at, updated_at, last_login_at)"
                " VALUES(%s,%s,%s,%s,0,%s,%s,%s, '')",
                (user_id, username, display_name or "", password_hash,
                 1 if first_user else 0, now, now),
            )
            conn.execute(
                "INSERT INTO application_members(application_id, user_id, role,"
                " created_at, created_by) VALUES(%s,%s,%s,%s,'register')",
                (default_app_id, user_id, role, now),
            )
        return {"user_id": user_id, "first_user": first_user}

    def get(self, user_id: str) -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute("SELECT * FROM users WHERE id=%s", (user_id,)).fetchone()
        return _map(row)

    def get_by_username(self, username: str) -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE lower(username)=lower(%s)", (username,)
            ).fetchone()
        return _map(row)

    def list(self, limit: int = 500) -> List[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT * FROM users ORDER BY created_at ASC LIMIT %s", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def count(self) -> int:
        with self.pool.acquire() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()
        return int(row["n"] if row else 0)

    def count_system_admins(self, exclude_user_id: str = "") -> int:
        """Number of enabled system administrators. Checked before a downgrade: last one?"""
        sql = "SELECT COUNT(*) AS n FROM users WHERE is_system_admin=1 AND disabled=0"
        args: tuple = ()
        if exclude_user_id:
            sql += " AND id<>%s"
            args = (exclude_user_id,)
        with self.pool.acquire() as conn:
            row = conn.execute(sql, args).fetchone()
        return int(row["n"] if row else 0)

    def update(self, user_id: str, **fields: Any) -> None:
        bad = set(fields) - USER_FIELDS - {"password_hash", "last_login_at",
                                           "is_system_admin"}
        if bad:
            raise ValueError(f"Disallowed fields: {sorted(bad)}")
        if "is_system_admin" in fields:
            fields["is_system_admin"] = 1 if fields["is_system_admin"] else 0
        if not fields:
            return
        sets = ", ".join(f"{k}=%s" for k in fields)
        args = [*fields.values(), _now(), user_id]
        with self.pool.transaction() as conn:
            conn.execute(f"UPDATE users SET {sets}, updated_at=%s WHERE id=%s", args)

    def delete(self, user_id: str) -> None:
        with self.pool.transaction() as conn:
            conn.execute("DELETE FROM users WHERE id=%s", (user_id,))
            # Deleting the last user returns the system to its pre-bootstrap state, exactly
            # like the old `count() == 0` test: the next registration is the first one again.
            row = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()
            if row is None or int(row["n"]) == 0:
                conn.execute("DELETE FROM system_bootstrap")

    def touch_login(self, user_id: str) -> None:
        now = _now()
        with self.pool.transaction() as conn:
            conn.execute(
                "UPDATE users SET last_login_at=%s, updated_at=%s WHERE id=%s",
                (now, now, user_id))

    # ------------------------------------------------------------- sessions

    def create_session(self, token_hash: str, user_id: str, expires_at: str,
                       user_agent: str = "") -> None:
        now = _now()
        with self.pool.transaction() as conn:
            conn.execute(
                "INSERT INTO user_sessions(token_hash, user_id, created_at, expires_at,"
                " last_seen_at, user_agent) VALUES(%s,%s,%s,%s,%s,%s)",
                (token_hash, user_id, now, expires_at, now, user_agent[:200]),
            )

    def get_session(self, token_hash: str) -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT * FROM user_sessions WHERE token_hash=%s", (token_hash,)
            ).fetchone()
        return _map(row)

    def touch_session(self, token_hash: str) -> None:
        with self.pool.transaction() as conn:
            conn.execute(
                "UPDATE user_sessions SET last_seen_at=%s WHERE token_hash=%s",
                (_now(), token_hash))

    def delete_session(self, token_hash: str) -> None:
        with self.pool.transaction() as conn:
            conn.execute("DELETE FROM user_sessions WHERE token_hash=%s", (token_hash,))

    def delete_user_sessions(self, user_id: str) -> None:
        with self.pool.transaction() as conn:
            conn.execute("DELETE FROM user_sessions WHERE user_id=%s", (user_id,))

    def purge_expired(self, now: Optional[str] = None) -> int:
        with self.pool.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM user_sessions WHERE expires_at < %s", (now or _now(),))
            return int(cur.rowcount or 0)
