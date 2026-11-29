"""Audit log repository: write once, append only, queryable, prunable."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..core.db import ConnectionPool
from ..core.logging import current_request_id, mark_semantic_audit

AUDIT_FIELDS = {
    "created_at", "request_id", "actor", "action", "target_type", "target_id",
    "client_ip", "outcome", "details_json",
}


class AuditError(Exception):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class AuditRepository:
    """Audit log. A failed write does not affect the main flow (audit is a side channel)."""

    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    def record(
        self,
        *,
        action: str,
        outcome: str = "success",
        actor: str = "",
        request_id: str = "",
        target_type: str = "",
        target_id: Optional[str] = None,
        client_ip: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
        created_at: Optional[str] = None,
        application_id: str = "default",
    ) -> Optional[int]:
        if outcome not in ("success", "denied", "failure"):
            raise AuditError(f"Invalid outcome: {outcome}")
        row = {
            "created_at": created_at or _now(),
            "request_id": request_id or "",
            "actor": actor or "anonymous",
            "action": action,
            "target_type": target_type,
            "target_id": target_id,
            "client_ip": client_ip,
            "outcome": outcome,
            "application_id": application_id,
            "details_json": json.dumps(details or {}, ensure_ascii=False, default=str),
        }
        try:
            with self.pool.transaction() as conn:
                cur = conn.execute(
                    "INSERT INTO audit_logs(created_at, request_id, actor, action, target_type,"
                    " target_id, client_ip, outcome, application_id, details_json)"
                    " VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                    " RETURNING id",
                    (row["created_at"], row["request_id"], row["actor"], row["action"],
                     row["target_type"], row["target_id"], row["client_ip"], row["outcome"],
                     row["application_id"], row["details_json"]),
                )
                # Tell the middleware that this request is already described, so it does not add
                # the `METHOD /path` row on top. Only for rows belonging to the request being
                # served and only for semantic (non-`http`) actions: engine-side audits run in
                # their own context and must not silence anybody.
                if target_type != "http" and request_id and request_id == current_request_id():
                    mark_semantic_audit()
                # `RETURNING id` instead of SQLite's implicit lastrowid: PostgreSQL has no
                # cursor-level "the row I just inserted".
                inserted = cur.fetchone()
                return int(inserted["id"]) if inserted else 0
        except Exception:
            return None

    def has_action_for_request(self, request_id: str, *, http_target_type: str = "http") -> bool:
        """Whether this request already wrote a **semantic** audit row.

        Every write used to land twice: the middleware recorded `POST /api/v1/schedules`
        (target_type=`http`) and the handler recorded `schedule.create` under the same
        request id. The pair doubles the table and splits the trail in two vocabularies --
        filtering by `schedule.create` never shows the path row and vice versa. The
        middleware asks first and stays quiet when the handler has spoken.
        """
        if not request_id:
            return False
        try:
            with self.pool.acquire() as conn:
                row = conn.execute(
                    "SELECT 1 FROM audit_logs WHERE request_id=%s AND target_type<>%s LIMIT 1",
                    (request_id, http_target_type)).fetchone()
            return row is not None
        except Exception:
            return False

    def page(
        self,
        *,
        limit: int = 50,
        before_id: Optional[int] = None,
        action: Optional[str] = None,
        outcome: Optional[str] = None,
        actor: Optional[str] = None,
        target_id: Optional[str] = None,
        application_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        limit = max(1, min(int(limit), 200))
        where, args = [], []
        if application_id is not None:
            where.append("application_id = %s")
            args.append(application_id)
        if before_id:
            where.append("id < %s")
            args.append(int(before_id))
        if action:
            where.append("action = %s")
            args.append(action)
        if outcome:
            where.append("outcome = %s")
            args.append(outcome)
        if actor:
            where.append("actor = %s")
            args.append(actor)
        if target_id:
            where.append("target_id = %s")
            args.append(target_id)
        sql = "SELECT * FROM audit_logs"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT %s"
        args.append(limit + 1)
        with self.pool.acquire() as conn:
            rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
        has_more = len(rows) > limit
        items = rows[:limit]
        for it in items:
            try:
                it["details"] = json.loads(it.pop("details_json") or "{}")
            except Exception:
                it["details"] = {}
        return {
            "items": items,
            "has_more": has_more,
            "next_cursor": str(items[-1]["id"]) if has_more and items else None,
        }

    def for_run(
        self,
        run_id: str,
        *,
        limit: int = 50,
        before_id: Optional[int] = None,
        application_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Everything a person or the system did **to this run**, newest first.

        Two sources, because the trail was written in two vocabularies at two times:

        * `target_type='run'` — the semantic rows (`run.create`, `run.cancel`,
          `run.rerun`, `run.approve`, `run.input`). This is the real trail.
        * `target_type='http'` rows shaped `POST /api/v1/runs/<id>/...` — written by the
          middleware before the handlers had their own audit calls (the 81 `inputs`
          submissions of an older run are exactly this). They carry no `target_id`, so the
          path is the only join key. New writes never produce both: `record()` marks the
          request as described and the middleware stays quiet.

        Without the second branch, a run's tab would silently lose the approvals that were
        the most interesting human actions on it.
        """
        limit = max(1, min(int(limit), 200))
        where = ["((target_type = 'run' AND target_id = %s)"
                 " OR (target_type = 'http' AND action ILIKE %s))"]
        args: List[Any] = [run_id, f"POST /api/v1/runs/{run_id}/%"]
        if application_id is not None:
            where.append("application_id = %s")
            args.append(application_id)
        if before_id:
            where.append("id < %s")
            args.append(int(before_id))
        sql = "SELECT * FROM audit_logs WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT %s"
        args.append(limit + 1)
        with self.pool.acquire() as conn:
            rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
        has_more = len(rows) > limit
        items = rows[:limit]
        for it in items:
            try:
                it["details"] = json.loads(it.pop("details_json") or "{}")
            except Exception:
                it["details"] = {}
        return {
            "items": items,
            "has_more": has_more,
            "next_cursor": str(items[-1]["id"]) if has_more and items else None,
        }

    def actions(self, application_id: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = "SELECT action, outcome, COUNT(*) c FROM audit_logs"
        args: List[Any] = []
        if application_id is not None:
            sql += " WHERE application_id = %s"
            args.append(application_id)
        sql += " GROUP BY action, outcome ORDER BY c DESC"
        with self.pool.acquire() as conn:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]

    def delete_before(self, cutoff_iso: str, application_id: Optional[str] = None) -> int:
        sql = "DELETE FROM audit_logs WHERE created_at < %s"
        args: List[Any] = [cutoff_iso]
        if application_id is not None:
            sql += " AND application_id = %s"
            args.append(application_id)
        with self.pool.transaction() as conn:
            cur = conn.execute(sql, args)
            return cur.rowcount or 0

    def keep_latest(self, keep: int, application_id: Optional[str] = None) -> int:
        sql = (
            "DELETE FROM audit_logs WHERE id NOT IN"
            " (SELECT id FROM audit_logs"
        )
        args: List[Any] = []
        if application_id is not None:
            sql += " WHERE application_id = %s"
            args.append(application_id)
        sql += " ORDER BY id DESC LIMIT %s)"
        args.append(int(keep))
        with self.pool.transaction() as conn:
            cur = conn.execute(sql, args)
            return cur.rowcount or 0
