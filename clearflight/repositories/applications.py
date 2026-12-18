"""Data access layer for Application (application/tenant).

Application is the root dimension of multi-tenant isolation: id is the access credential
(exposed externally), name is unique. All top-level resources (runs / releases / credentials /
audit_logs) carry application_id and belong to it.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..core.db import ConnectionPool

APPLICATION_FIELDS = {"name", "secret"}

# git source configuration of the workflow (provided by the user on register/edit).
# `scm_credential` is the application's one SCM credential (name): it serves both workflow
# sync and the component refs / build-file reader, so it lives beside -- not under -- the
# workflow-source fields.
WORKFLOW_SOURCE_FIELDS = {
    "workflow_repo", "workflow_branch", "workflow_subdir", "scm_credential",
}
# sync result (written only by the sync flow, never accepts user input)
WORKFLOW_SYNC_FIELDS = {"workflow_rev", "workflow_synced_at", "workflow_sync_error"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _map(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    return dict(row)


class ApplicationRepository:
    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    def create(self, app_id: str, name: str, secret: str = "",
               created_by: str = "", runner_uid: Optional[int] = None,
               **fields: Any) -> None:
        bad = set(fields) - APPLICATION_FIELDS - WORKFLOW_SOURCE_FIELDS - WORKFLOW_SYNC_FIELDS
        if bad:
            raise ValueError(f"Disallowed fields: {sorted(bad)}")
        cols = ["id", "name", "secret", "created_at", "created_by", "runner_uid", *fields]
        marks = ",".join(["%s"] * len(cols))
        now = _now()
        with self.pool.transaction() as conn:
            if runner_uid is None:
                row = conn.execute(
                    "SELECT nextval('applications_runner_uid_seq') AS n").fetchone()
                runner_uid = int(row["n"])
            conn.execute(
                f"INSERT INTO applications({','.join(cols)}) VALUES({marks})",
                (app_id, name, secret or "", now, created_by or "", int(runner_uid),
                 *[fields[k] for k in fields]),
            )

    def ensure_runner_uid(self, app_id: str) -> int:
        """Return this application's execution UID, allocating one if a legacy row has none.

        Allocation happens inside the UPDATE ... WHERE runner_uid IS NULL so two instances
        racing on the same row still end up with one UID; the sequence value of the loser is
        simply skipped (UIDs are never reused anyway).
        """
        with self.pool.transaction() as conn:
            row = conn.execute(
                "SELECT runner_uid FROM applications WHERE id=%s", (app_id,)).fetchone()
            if row is None:
                raise KeyError(app_id)
            if row["runner_uid"] is not None:
                return int(row["runner_uid"])
            row = conn.execute(
                "UPDATE applications SET runner_uid = nextval('applications_runner_uid_seq')"
                " WHERE id=%s AND runner_uid IS NULL RETURNING runner_uid", (app_id,)).fetchone()
            if row is not None:
                return int(row["runner_uid"])
            row = conn.execute(
                "SELECT runner_uid FROM applications WHERE id=%s", (app_id,)).fetchone()
            return int(row["runner_uid"])

    def get(self, app_id: str) -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT * FROM applications WHERE id=%s", (app_id,)).fetchone()
        return _map(row)

    def get_by_name(self, name: str) -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT * FROM applications WHERE name=%s", (name,)).fetchone()
        return _map(row)

    def list(self, limit: int = 200) -> List[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT * FROM applications ORDER BY name ASC LIMIT %s", (limit,)
            ).fetchall()
        return [_map(r) for r in rows]

    def delete(self, app_id: str) -> None:
        with self.pool.transaction() as conn:
            conn.execute("DELETE FROM applications WHERE id=%s", (app_id,))

    #: Tables that carry `application_id` but no foreign key to `applications`, so the database
    #: cannot cascade for us. Ordered children-first: releases reference runs, and runs
    #: reference their stage/step rows (those two do cascade).
    APP_SCOPED_TABLES = ("credentials", "schedules", "application_clients", "releases", "runs",
                         "components")

    def usage(self, app_id: str) -> Dict[str, int]:
        """How much data this application holds, per table (used for the delete guard)."""
        out: Dict[str, int] = {}
        with self.pool.acquire() as conn:
            for table in self.APP_SCOPED_TABLES:
                out[table] = int(conn.execute(
                    f"SELECT COUNT(*) AS n FROM {table} WHERE application_id=%s",
                    (app_id,)).fetchone()["n"])
            out["members"] = int(conn.execute(
                "SELECT COUNT(*) AS n FROM application_members WHERE application_id=%s",
                (app_id,)).fetchone()["n"])
        return out

    def purge(self, app_id: str) -> Dict[str, int]:
        """Delete the application and everything scoped to it, in one transaction.

        Members, roles and their grants go through the foreign keys. Runs take their stage /
        step / artifact rows with them. Audit rows are **kept**: the trail of what happened
        to a deleted tenant is exactly what an audit log is for.
        """
        removed: Dict[str, int] = {}
        with self.pool.transaction() as conn:
            for table in self.APP_SCOPED_TABLES:
                cur = conn.execute(f"DELETE FROM {table} WHERE application_id=%s", (app_id,))
                removed[table] = int(cur.rowcount or 0)
            conn.execute("DELETE FROM application_roles WHERE application_id=%s", (app_id,))
            conn.execute("DELETE FROM application_members WHERE application_id=%s", (app_id,))
            conn.execute("DELETE FROM applications WHERE id=%s", (app_id,))
        return removed

    def update_secret(self, app_id: str, secret: str) -> None:
        with self.pool.transaction() as conn:
            conn.execute("UPDATE applications SET secret=%s WHERE id=%s",
                         (secret or "", app_id))

    def update(self, app_id: str, **fields: Any) -> None:
        """Allowlisted update (column names from the allowlist constants, values via placeholders)."""
        bad = set(fields) - APPLICATION_FIELDS - WORKFLOW_SOURCE_FIELDS - WORKFLOW_SYNC_FIELDS
        if bad:
            raise ValueError(f"Disallowed fields for update: {sorted(bad)}")
        if not fields:
            return
        clause = ", ".join(f"{k}=%s" for k in fields)
        with self.pool.transaction() as conn:
            conn.execute(f"UPDATE applications SET {clause} WHERE id=%s",
                         (*[fields[k] for k in fields], app_id))

    def update_workflow_source(self, app_id: str, *, repo: str = "", branch: str = "",
                               subdir: str = "", credential: str = "") -> None:
        """Configure the workflow's git source. Changing it invalidates the synced rev."""
        self.update(app_id, workflow_repo=repo or "", workflow_branch=branch or "main",
                    workflow_subdir=subdir or "", scm_credential=credential or "",
                    workflow_rev="", workflow_synced_at="", workflow_sync_error="")

    def update_sync_state(self, app_id: str, *, rev: str = "", error: str = "") -> None:
        """Record the result of one sync: on success write rev + time and clear the error,
        on failure write the error and clear the rev."""
        if error:
            self.update(app_id, workflow_rev="", workflow_sync_error=error)
        else:
            self.update(app_id, workflow_rev=rev, workflow_synced_at=_now(),
                        workflow_sync_error="")
