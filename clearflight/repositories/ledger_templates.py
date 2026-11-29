"""Run ledger template repository: one row per (application, workflow).

`sections_json` and `fields_json` are read and written as whole lists. An editor always submits
the complete schema, and nothing ever asks for one field on its own, so child tables would add
ordering, cascading and N round-trips without answering a query.

`updated_ns` is the optimistic-lock token (surfaced as `mtime_ns`). A no-op save does not bump
it, otherwise a tab that only re-saved unchanged content would make every other tab's save look
like a conflict.
"""
from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..core.db import ConnectionPool

_META_FIELDS = ("display", "description", "workflow", "sections_json", "fields_json")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _next_ns(previous: int = 0) -> int:
    return max(time.time_ns(), int(previous or 0) + 1)


class LedgerTemplateRepository:
    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    # ------------------------------------------------------------ reads

    def list(self, app_id: str) -> List[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT * FROM ledger_templates WHERE application_id=%s ORDER BY workflow, name",
                (app_id,)).fetchall()
        return [_out(r) for r in rows]

    def get(self, app_id: str, template_id: str) -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT * FROM ledger_templates WHERE application_id=%s AND id=%s",
                (app_id, template_id)).fetchone()
        return _out(row) if row else None

    def get_by_workflow(self, app_id: str, workflow: str) -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT * FROM ledger_templates WHERE application_id=%s AND workflow=%s",
                (app_id, workflow)).fetchone()
        return _out(row) if row else None

    def get_by_name(self, app_id: str, name: str) -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT * FROM ledger_templates WHERE application_id=%s AND name=%s",
                (app_id, name)).fetchone()
        return _out(row) if row else None

    def count(self, app_id: str) -> int:
        with self.pool.acquire() as conn:
            return int(conn.execute(
                "SELECT COUNT(*) AS n FROM ledger_templates WHERE application_id=%s",
                (app_id,)).fetchone()["n"])

    # ------------------------------------------------------------ writes

    def insert(self, app_id: str, meta: Dict[str, Any], sections: List[Dict[str, Any]],
               fields: List[Dict[str, Any]], *, actor: str = "") -> Dict[str, Any]:
        now = _now()
        tid = uuid.uuid4().hex[:12]
        with self.pool.transaction() as conn:
            conn.execute(
                "INSERT INTO ledger_templates(id, application_id, name, display, description,"
                " workflow, sections_json, fields_json, fields_version, rev, updated_ns,"
                " created_at, created_by, updated_at, updated_by)"
                " VALUES(%s,%s,%s,%s,%s,%s,%s,%s,1,1,%s,%s,%s,%s,%s)",
                (tid, app_id, meta["name"], meta.get("display", ""),
                 meta.get("description", ""), meta["workflow"], _dump(sections), _dump(fields),
                 _next_ns(), now, actor or "", now, actor or ""),
            )
        return self.get(app_id, tid) or {}

    def update(self, app_id: str, template_id: str, changes: Dict[str, Any], *,
               actor: str = "", expected_ns: Optional[int] = None) -> int:
        """Update the schema. Returns rows changed (0 = missing row or a stale token)."""
        updates = {k: v for k, v in changes.items() if k in _META_FIELDS}
        if not updates:
            return 0
        current = self.get(app_id, template_id)
        if current is None:
            return 0
        if expected_ns is not None and int(current["mtime_ns"]) != int(expected_ns):
            return 0
        ns = _next_ns(int(current["mtime_ns"]))
        clause = ", ".join(f"{k}=%s" for k in updates)
        with self.pool.transaction() as conn:
            cur = conn.execute(
                f"UPDATE ledger_templates SET {clause}, fields_version=fields_version+1,"
                f" updated_ns=%s, updated_at=%s, updated_by=%s, rev=rev+1"
                f" WHERE application_id=%s AND id=%s AND updated_ns=%s",
                (*updates.values(), ns, _now(), actor or "", app_id, template_id,
                 int(current["mtime_ns"])),
            )
            return int(cur.rowcount or 0)

    def delete(self, app_id: str, template_id: str) -> bool:
        with self.pool.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM ledger_templates WHERE application_id=%s AND id=%s",
                (app_id, template_id))
        return bool(cur.rowcount)


def _out(row: Dict[str, Any]) -> Dict[str, Any]:
    item = dict(row)
    item["sections"] = _loads_list(item.pop("sections_json", "[]"))
    item["fields"] = _loads_list(item.pop("fields_json", "[]"))
    item["mtime_ns"] = str(item.get("updated_ns") or 0)
    item.pop("updated_ns", None)
    return item


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _loads_list(text: str) -> List[Dict[str, Any]]:
    try:
        value = json.loads(text or "")
    except (TypeError, ValueError):
        return []
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []
