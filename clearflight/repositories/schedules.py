"""Data access layer for schedules (`schedules`).

The key idea is **claiming**: `claim_due` does a CAS with `WHERE next_run_at = <value read>`,
so only the update that successfully advances next_run_at counts as "I got this task".

That way, even if the scheduler thread collides with a manual "run now", or another process is
added later, a single due time still produces only one release. PostgreSQL's row lock makes the
UPDATE atomic, so the CAS holds across processes, not just across threads.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..core.db import ConnectionPool

SCHEDULE_FIELDS = {
    "name", "enabled", "kind", "component", "pipeline", "pipeline_id",
    "version_mode", "version", "workflow", "workflow_path", "params_json",
    "cron", "next_run_at", "last_run_at", "last_run_id", "last_status",
    "last_error", "owner_user_id",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_dt(text: str) -> Optional[datetime]:
    """Parse `next_run_at`; return None when unparsable (treat as "not a candidate").

    Legacy values without a time zone are read as local time — comparing aware and naive
    datetimes raises `TypeError`, which would stall the whole scheduler thread.
    """
    try:
        dt = datetime.fromisoformat((text or "").strip())
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt


def _map(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    return dict(row) if row is not None else None


class ScheduleRepository:
    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    def create(self, schedule_id: str, application_id: str, created_by: str = "",
               **fields: Any) -> None:
        bad = set(fields) - SCHEDULE_FIELDS
        if bad:
            raise ValueError(f"Disallowed fields: {sorted(bad)}")
        now = _now()
        cols = ["id", "application_id", "created_by", "created_at", "updated_at", *fields]
        marks = ",".join(["%s"] * len(cols))
        with self.pool.transaction() as conn:
            conn.execute(
                f"INSERT INTO schedules({','.join(cols)}) VALUES({marks})",
                (schedule_id, application_id, created_by,
                 now, now, *fields.values()))

    def get(self, schedule_id: str) -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute("SELECT * FROM schedules WHERE id=%s",
                               (schedule_id,)).fetchone()
        return _map(row)

    def list_by_app(self, application_id: str) -> List[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT * FROM schedules WHERE application_id=%s"
                " ORDER BY enabled DESC, next_run_at, created_at",
                (application_id,)).fetchall()
        return [dict(r) for r in rows]

    def update(self, schedule_id: str, **fields: Any) -> None:
        bad = set(fields) - SCHEDULE_FIELDS
        if bad:
            raise ValueError(f"Disallowed fields: {sorted(bad)}")
        if not fields:
            return
        fields["updated_at"] = _now()
        sets = ", ".join(f"{k}=%s" for k in fields)
        with self.pool.transaction() as conn:
            conn.execute(f"UPDATE schedules SET {sets} WHERE id=%s",
                         (*fields.values(), schedule_id))

    def update_cas(self, schedule_id: str, expected_cron: str, **fields: Any) -> bool:
        """CAS update: write only while `cron` is still `expected_cron`.

        Partial writes of ordinary fields (name, params) do not overwrite each other, but
        `next_run_at` is "computed from the cron that was read" — when two requests change cron
        concurrently, the later writer's `next_run_at` may be based on the old expression, giving
        "expression is A, next trigger follows B" (Phase-5 review issue 8).
        """
        bad = set(fields) - SCHEDULE_FIELDS
        if bad:
            raise ValueError(f"Disallowed fields: {sorted(bad)}")
        if not fields:
            return False
        fields["updated_at"] = _now()
        sets = ", ".join(f"{k}=%s" for k in fields)
        with self.pool.transaction() as conn:
            cur = conn.execute(
                f"UPDATE schedules SET {sets} WHERE id=%s AND cron=%s",
                (*fields.values(), schedule_id, expected_cron))
            return cur.rowcount == 1

    def delete(self, schedule_id: str) -> None:
        with self.pool.transaction() as conn:
            conn.execute("DELETE FROM schedules WHERE id=%s", (schedule_id,))

    # ---------------------------------------------------------------- scheduling

    def due(self, now_iso: str, limit: int = 50) -> List[Dict[str, Any]]:
        """Due and enabled tasks (across applications: the scheduler is process-wide and not
        filtered by tenant).

        Compare using `datetime`, not strings: `next_run_at` is an ISO value with an offset
        (`2026-10-26T02:00:00+08:00`), and once the offset changes (server time zone change,
        container moving from UTC to CST) lexicographic order no longer matches time order.
        At most `limit` rows (default 50) come back in total, across all applications, so
        comparing them in memory is negligible.
        """
        now = _parse_dt(now_iso)
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT * FROM schedules WHERE enabled=1 AND next_run_at != ''"
            ).fetchall()

        picked: List[tuple] = []
        for row in rows:
            dt = _parse_dt(row["next_run_at"])
            if dt is None:
                continue
            if now is None or dt <= now:
                picked.append((dt, dict(row)))
        picked.sort(key=lambda item: item[0])
        return [item for _, item in picked[:max(1, int(limit))]]

    def claim(self, schedule_id: str, expected_next: str, next_run_at: str,
              last_run_at: Optional[str] = None) -> bool:
        """Advance next_run_at from `expected_next` to `next_run_at`.

        Returns True when "this trigger is mine", False when someone already advanced it, so
        skip.

        `last_run_at=None` means "a reschedule, not a real run" (used by resync) — in that case
        `last_run_at` is left untouched, otherwise every restart would blank out "last run at".
        """
        now = _now()
        with self.pool.transaction() as conn:
            if last_run_at is None:
                cur = conn.execute(
                    "UPDATE schedules SET next_run_at=%s, updated_at=%s"
                    " WHERE id=%s AND next_run_at=%s",
                    (next_run_at, now, schedule_id, expected_next))
            else:
                cur = conn.execute(
                    "UPDATE schedules SET next_run_at=%s, last_run_at=%s, updated_at=%s"
                    " WHERE id=%s AND next_run_at=%s",
                    (next_run_at, last_run_at, now, schedule_id, expected_next))
            return cur.rowcount == 1

    def record_result(self, schedule_id: str, run_id: Optional[str] = None,
                      status: str = "", error: str = "") -> None:
        """Record the result of one trigger.

        `run_id=None` means "this trigger produced no new run" (skipped because the previous one
        is still running, or the trigger failed) — in that case the existing `last_run_id` is
        **kept**. Otherwise the next check could not tell "the previous one is still running",
        the overlap protection would only work once, and a long task would release twice
        concurrently (Phase-4 review issue 2).
        """
        now = _now()
        with self.pool.transaction() as conn:
            if run_id is None:
                conn.execute(
                    "UPDATE schedules SET last_status=%s, last_error=%s, updated_at=%s"
                    " WHERE id=%s",
                    (status, error, now, schedule_id))
            else:
                conn.execute(
                    "UPDATE schedules SET last_run_id=%s, last_status=%s, last_error=%s,"
                    " updated_at=%s WHERE id=%s",
                    (run_id, status, error, now, schedule_id))
