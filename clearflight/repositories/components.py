"""Component repository: the component registry as rows (`components` + `component_pipelines`).

Storage notes:

* **One row per (application, name).** `name` is the release-ledger key, so it never changes;
  a rename is a new component.
* **Bindings are rows**, not a JSON blob: the release dialog filters by env, "at most one
  default" is a uniqueness rule the UI relies on, and "which components bind this workflow"
  has to be answerable without scanning every component.
* **`updated_ns` is the optimistic-lock token.** The API surfaces it as `mtime_ns` (the field
  name predates the database and the browser round-trips it unchanged); every write gets a
  bigger value, so a stale token is detectable. A no-op update does not touch it -- pages hold
  this value and an unnecessary bump would make their next save look like a conflict.
* **The `file_*` columns are retired** (3.1.0). They described the yml mirror that used to sit
  beside the row; the columns stay because `m0001_initial.py` is a frozen baseline, but nothing
  reads or writes them any more.
* **`template_id` / `custom_json`** (3.2.0) place the component in its application's optional
  field schema. `template_id IS NULL` is the "no template" state and is what every component
  created before 3.2.0 has; `custom` is returned as a plain object, never as the raw JSON text.

"""
from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from ..core.db import Connection, ConnectionPool

# Columns the API is allowed to change through `update_meta`.
_META_FIELDS = ("display", "description", "repo", "branch", "owner", "tags_json",
                "default_version", "build_file", "template_id", "custom_json")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _next_ns(previous: int = 0) -> int:
    """A monotonically increasing revision stamp (also survives two writes in the same
    nanosecond, which is possible on coarse clocks)."""
    return max(time.time_ns(), int(previous or 0) + 1)


class ComponentRepository:
    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    # ------------------------------------------------------------ reads

    def _rows_with_pipelines(self, conn: Connection,
                             rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
        items = [dict(r) for r in rows]
        if not items:
            return items
        ids = [it["id"] for it in items]
        marks = ",".join(["%s"] * len(ids))
        pipes: Dict[str, List[Dict[str, Any]]] = {i: [] for i in ids}
        for p in conn.execute(
                f"SELECT * FROM component_pipelines WHERE component_id IN ({marks})"
                f" ORDER BY position ASC, ref_id ASC", ids).fetchall():
            pipes[p["component_id"]].append(_pipe_out(p))
        for it in items:
            it["pipelines"] = pipes.get(it["id"], [])
            it["tags"] = _loads_list(it.pop("tags_json", "[]"))
            # template_id is NULL for "no template"; expose it as an empty string so the
            # API shape does not have to distinguish null from absent
            it["template_id"] = it.get("template_id") or ""
            it["custom"] = _loads_obj(it.pop("custom_json", "{}"))
        return items

    def list(self, app_id: str) -> List[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT * FROM components WHERE application_id=%s"
                " ORDER BY CASE WHEN display='' THEN name ELSE display END ASC", (app_id,)
            ).fetchall()
            return self._rows_with_pipelines(conn, rows)

    def get(self, app_id: str, name: str) -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT * FROM components WHERE application_id=%s AND name=%s", (app_id, name)
            ).fetchone()
            if row is None:
                return None
            return self._rows_with_pipelines(conn, [row])[0]

    def count(self, app_id: str) -> int:
        with self.pool.acquire() as conn:
            return int(conn.execute(
                "SELECT COUNT(*) AS n FROM components WHERE application_id=%s", (app_id,)
            ).fetchone()["n"])

    def names(self, app_id: str) -> List[str]:
        with self.pool.acquire() as conn:
            return [r["name"] for r in conn.execute(
                "SELECT name FROM components WHERE application_id=%s ORDER BY name", (app_id,)
            ).fetchall()]

    # ------------------------------------------------------------ writes

    def insert(self, app_id: str, meta: Dict[str, Any], pipelines: List[Dict[str, Any]],
               *, actor: str = "", origin: str = "ui") -> Dict[str, Any]:
        """Insert a component and its bindings. `IntegrityError` on a duplicate name."""
        now = _now()
        ns = _next_ns()
        cid = uuid.uuid4().hex[:12]
        with self.pool.transaction() as conn:
            conn.execute(
                "INSERT INTO components(id, application_id, name, display, description, repo,"
                " branch, owner, tags_json, default_version, build_file, origin, rev,"
                " updated_ns, created_at, created_by, updated_at, updated_by, template_id,"
                " custom_json)"
                " VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1,%s,%s,%s,%s,%s,%s,%s)",
                (cid, app_id, meta["name"], meta.get("display", ""),
                 meta.get("description", ""), meta.get("repo", ""), meta.get("branch", ""),
                 meta.get("owner", ""), _dump(meta.get("tags") or []),
                 meta.get("default_version") or "0.1.0", meta.get("build_file", ""), origin,
                 ns, now, actor or "", now,
                 actor or "", meta.get("template_id") or None,
                 _dump(meta.get("custom") or {})),
            )
            self._write_pipelines(conn, cid, pipelines)
        return self.get(app_id, meta["name"]) or {}

    def update_meta(self, app_id: str, name: str, fields: Dict[str, Any], *,
                    actor: str = "", expected_ns: Optional[int] = None) -> int:
        """Update metadata columns. Returns rows changed (0 = missing row or stale token)."""
        updates = {k: v for k, v in fields.items() if k in _META_FIELDS}
        if "template_id" in updates and not updates["template_id"]:
            # The FK accepts NULL, not '': an empty string means "no template"
            updates["template_id"] = None
        if not updates:
            return 0
        current = self.get(app_id, name)
        if current is None:
            return 0
        if expected_ns is not None and int(current["updated_ns"]) != int(expected_ns):
            return 0
        ns = _next_ns(current["updated_ns"])
        clause = ", ".join(f"{k}=%s" for k in updates)
        with self.pool.transaction() as conn:
            cur = conn.execute(
                f"UPDATE components SET {clause}, updated_ns=%s, updated_at=%s, updated_by=%s,"
                f" rev=rev+1 WHERE application_id=%s AND name=%s AND updated_ns=%s",
                (*updates.values(), ns, _now(), actor or "", app_id, name,
                 int(current["updated_ns"])),
            )
            return int(cur.rowcount or 0)

    def replace_pipelines(self, app_id: str, name: str, pipelines: List[Dict[str, Any]], *,
                          actor: str = "", expected_ns: Optional[int] = None) -> int:
        """Replace every binding of a component (wholesale, ordered by `position`)."""
        current = self.get(app_id, name)
        if current is None:
            return 0
        if expected_ns is not None and int(current["updated_ns"]) != int(expected_ns):
            return 0
        ns = _next_ns(current["updated_ns"])
        with self.pool.transaction() as conn:
            cur = conn.execute(
                "UPDATE components SET updated_ns=%s, updated_at=%s, updated_by=%s, rev=rev+1"
                " WHERE application_id=%s AND name=%s AND updated_ns=%s",
                (ns, _now(), actor or "", app_id, name, int(current["updated_ns"])),
            )
            if not cur.rowcount:
                return 0
            conn.execute("DELETE FROM component_pipelines WHERE component_id=%s", (current["id"],))
            self._write_pipelines(conn, current["id"], pipelines)
            return 1

    def delete(self, app_id: str, name: str) -> bool:
        with self.pool.transaction() as conn:
            cur = conn.execute("DELETE FROM components WHERE application_id=%s AND name=%s",
                               (app_id, name))
        return bool(cur.rowcount)

    def delete_by_application(self, conn: Connection, app_id: str) -> int:
        """Called from the application purge (shares its transaction; bindings cascade)."""
        cur = conn.execute("DELETE FROM components WHERE application_id=%s", (app_id,))
        return int(cur.rowcount or 0)

    # ------------------------------------------------------------ helpers

    @staticmethod
    def _write_pipelines(conn: Connection, component_id: str,
                         pipelines: List[Dict[str, Any]]) -> None:
        conn.executemany(
            "INSERT INTO component_pipelines(component_id, ref_id, position, name, path, env,"
            " display, params_json, is_default) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            [(component_id, p.get("id") or f"p{i + 1}", i, p.get("name") or "",
              p.get("path") or "", p.get("env") or "default", p.get("display") or "",
              _dump(p.get("params") or {}), 1 if p.get("default") else 0)
             for i, p in enumerate(pipelines)])


def _pipe_out(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": row["ref_id"],
        "name": row["name"],
        "path": row["path"],
        "env": row["env"],
        "display": row["display"],
        "params": _loads(row["params_json"], {}),
        "default": bool(row["is_default"]),
    }


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _loads(text: str, fallback: Any) -> Any:
    try:
        return json.loads(text or "")
    except (TypeError, ValueError):
        return fallback


def _loads_list(text: str) -> List[str]:
    value = _loads(text, [])
    return [str(v) for v in value] if isinstance(value, list) else []


def _loads_obj(text: str) -> Dict[str, Any]:
    value = _loads(text, {})
    return value if isinstance(value, dict) else {}
