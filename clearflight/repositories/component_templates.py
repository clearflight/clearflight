"""Component template repository: one row per (application, template name).

`fields_json` is the whole schema, read and written as one list. That is deliberate: an
editor always submits the complete field list, and nothing asks for a single field on its
own, so a child table would only add ordering, cascading and N round-trips.

`updated_ns` is the optimistic-lock token (surfaced as `mtime_ns`, like components). A no-op
update does not bump it, otherwise a page that only re-saved unchanged content would make
every other tab's next save look like a conflict.
"""
from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..core.db import ConnectionPool

_META_FIELDS = ("display", "description", "fields_json")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _next_ns(previous: int = 0) -> int:
    return max(time.time_ns(), int(previous or 0) + 1)


class ComponentTemplateRepository:
    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    # ------------------------------------------------------------ reads

    def list(self, app_id: str) -> List[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT * FROM component_templates WHERE application_id=%s"
                " ORDER BY CASE WHEN display='' THEN name ELSE display END ASC", (app_id,)
            ).fetchall()
        return [_out(r) for r in rows]

    def get(self, app_id: str, template_id: str) -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT * FROM component_templates WHERE application_id=%s AND id=%s",
                (app_id, template_id)).fetchone()
        return _out(row) if row else None

    def get_by_name(self, app_id: str, name: str) -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT * FROM component_templates WHERE application_id=%s AND name=%s",
                (app_id, name)).fetchone()
        return _out(row) if row else None

    def count(self, app_id: str) -> int:
        with self.pool.acquire() as conn:
            return int(conn.execute(
                "SELECT COUNT(*) AS n FROM component_templates WHERE application_id=%s",
                (app_id,)).fetchone()["n"])

    def usage_counts(self, app_id: str) -> Dict[str, int]:
        """template id -> number of components using it (one query, not one per card)."""
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT template_id, COUNT(*) AS n FROM components"
                " WHERE application_id=%s AND template_id IS NOT NULL"
                " GROUP BY template_id", (app_id,)).fetchall()
        return {r["template_id"]: int(r["n"]) for r in rows}

    def components_using(self, app_id: str, template_id: str) -> List[Dict[str, Any]]:
        """Components bound to a template, with the raw value object (impact analysis)."""
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT name, display, custom_json FROM components"
                " WHERE application_id=%s AND template_id=%s ORDER BY name",
                (app_id, template_id)).fetchall()
        return [{"name": r["name"], "display": r["display"],
                 "custom": _loads_obj(r["custom_json"])} for r in rows]

    # ------------------------------------------------------------ writes

    def insert(self, app_id: str, meta: Dict[str, Any], fields: List[Dict[str, Any]], *,
               actor: str = "") -> Dict[str, Any]:
        now = _now()
        ns = _next_ns()
        tid = uuid.uuid4().hex[:12]
        with self.pool.transaction() as conn:
            conn.execute(
                "INSERT INTO component_templates(id, application_id, name, display, description,"
                " fields_json, fields_version, rev, updated_ns, created_at, created_by,"
                " updated_at, updated_by)"
                " VALUES(%s,%s,%s,%s,%s,%s,%s,1,%s,%s,%s,%s,%s)",
                (tid, app_id, meta["name"], meta.get("display", ""),
                 meta.get("description", ""), _dump(fields), 1, ns, now, actor or "",
                 now, actor or ""),
            )
        return self.get(app_id, tid) or {}

    def update(self, app_id: str, template_id: str, fields: Dict[str, Any], *,
               actor: str = "", expected_ns: Optional[int] = None) -> int:
        """Update metadata / schema. Returns rows changed (0 = missing row or stale token)."""
        updates = {k: v for k, v in fields.items() if k in _META_FIELDS}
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
                f"UPDATE component_templates SET {clause}, updated_ns=%s, updated_at=%s,"
                f" updated_by=%s, rev=rev+1"
                f" WHERE application_id=%s AND id=%s AND updated_ns=%s",
                (*updates.values(), ns, _now(), actor or "", app_id, template_id,
                 int(current["mtime_ns"])),
            )
            return int(cur.rowcount or 0)

    def delete(self, app_id: str, template_id: str) -> bool:
        with self.pool.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM component_templates WHERE application_id=%s AND id=%s",
                (app_id, template_id))
        return bool(cur.rowcount)

    def clear_template(self, app_id: str, template_id: str) -> int:
        """Detach every component from a template, keeping their values."""
        with self.pool.transaction() as conn:
            cur = conn.execute(
                "UPDATE components SET template_id=NULL, updated_ns=%s, updated_at=%s,"
                " rev=rev+1 WHERE application_id=%s AND template_id=%s",
                (_next_ns(), _now(), app_id, template_id))
        return int(cur.rowcount or 0)

    def set_custom(self, app_id: str, name: str, custom: Dict[str, Any]) -> int:
        """Replace one component's values (used when a `force` retype has to drop them)."""
        with self.pool.transaction() as conn:
            cur = conn.execute(
                "UPDATE components SET custom_json=%s, updated_ns=%s, updated_at=%s, rev=rev+1"
                " WHERE application_id=%s AND name=%s",
                (_dump(custom), _next_ns(), _now(), app_id, name))
        return int(cur.rowcount or 0)


def _out(row: Dict[str, Any]) -> Dict[str, Any]:
    item = dict(row)
    item["fields"] = _loads_list(item.pop("fields_json", "[]"))
    item["mtime_ns"] = str(item.get("updated_ns") or 0)
    item["usage"] = 0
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


def _loads_obj(text: str) -> Dict[str, Any]:
    try:
        value = json.loads(text or "")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}
