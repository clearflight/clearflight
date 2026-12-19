"""Data access layer for `run_logs`: one row per JSON log record of a run.

Logs used to be per-run JSONL files on local disk. Storing them in PostgreSQL makes the log
API, downloads and cleanup independent of which instance executed the run. `record_json`
carries the complete record (including extra fields such as `stream`); the scalar columns are
there for filtering and ordering.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from ..core.db import ConnectionPool


class LogRepository:
    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    def append_many(self, run_id: str, records: List[Dict[str, Any]]) -> None:
        if not records:
            return
        rows = [
            (
                run_id,
                str(rec.get("ts") or ""),
                str(rec.get("level") or ""),
                str(rec.get("stage") or ""),
                str(rec.get("step") or ""),
                str(rec.get("message") or ""),
                json.dumps(rec, ensure_ascii=False, default=str),
            )
            for rec in records
        ]
        with self.pool.transaction() as conn:
            conn.executemany(
                "INSERT INTO run_logs(run_id, ts, level, stage, step, message, record_json)"
                " VALUES(%s,%s,%s,%s,%s,%s,%s)",
                rows,
            )

    def read(self, run_id: str, limit: Optional[int] = None,
             stage: Optional[str] = None, step: Optional[str] = None,
             level: Optional[str] = None) -> List[Dict[str, Any]]:
        where = ["run_id=%s"]
        args: List[Any] = [run_id]
        if stage:
            where.append("stage=%s")
            args.append(stage)
        if step:
            where.append("step=%s")
            args.append(step)
        if level:
            where.append("level=%s")
            args.append(level)
        cond = " AND ".join(where)
        with self.pool.acquire() as conn:
            if limit:
                # Take the newest N by time (seq breaks ties in insertion order), then
                # return them oldest-first like the file reader did.
                rows = conn.execute(
                    f"SELECT record_json FROM run_logs WHERE {cond}"
                    " ORDER BY ts DESC, seq DESC LIMIT %s",
                    (*args, max(1, int(limit))),
                ).fetchall()
                rows = list(reversed(rows))
            else:
                rows = conn.execute(
                    f"SELECT record_json FROM run_logs WHERE {cond} ORDER BY ts ASC, seq ASC",
                    tuple(args),
                ).fetchall()
        out: List[Dict[str, Any]] = []
        for row in rows:
            try:
                rec = json.loads(row["record_json"])
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(rec, dict):
                out.append(rec)
        return out

    def has_any(self, run_id: str) -> bool:
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT 1 AS x FROM run_logs WHERE run_id=%s LIMIT 1", (run_id,)).fetchone()
        return row is not None

    def purge(self, run_id: str) -> int:
        with self.pool.transaction() as conn:
            cur = conn.execute("DELETE FROM run_logs WHERE run_id=%s", (run_id,))
            return int(cur.rowcount or 0)
