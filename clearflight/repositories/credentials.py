"""Data access layer for credential types (credential_types) and credentials (credentials).

Conventions:
- The repository layer only touches ciphertext and never decrypts (decryption is the service
  layer's job), so plaintext values never appear here
- In inputs_json, secret fields hold "$encrypted$<token>" and non-secret fields hold plaintext
- Both tables are business entities: 12-hex primary keys, cursor pagination on created_at|id
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from ..core.db import ConnectionPool

CREDENTIAL_TYPE_FIELDS = {
    "name", "kind", "display", "description", "inputs_json", "injectors_json", "updated_at",
}
CREDENTIAL_FIELDS = {
    "name", "type_id", "type_name", "description", "inputs_json", "encrypted",
    "key_id", "expires_at", "last_used_at", "updated_at",
}


@dataclass(frozen=True)
class Scope:
    """Who a credential belongs to: an application, or one person.

    Required, keyword-only, and **without a default** on every read method. That is the point:
    adding `owner_type` to the table turns "which rows does this query see" into a decision
    every call site has to make, and a forgotten scope becomes a `TypeError` at import time
    rather than a silent read of somebody else's token. `Scope.app()` and `Scope.user()` are
    the only constructors -- an ad-hoc pair of strings is how the two get mixed up.

    A personal credential keeps `application_id` empty: it belongs to the person, not the
    tenant, so no application query can reach it even if its scope filter were wrong.
    """

    owner_type: str
    owner_id: str

    @classmethod
    def app(cls, application_id: str) -> "Scope":
        return cls("application", application_id or "default")

    @classmethod
    def user(cls, user_id: str) -> "Scope":
        if not user_id:
            raise ValueError("A user scope needs a user id")
        return cls("user", user_id)

    @property
    def is_user(self) -> bool:
        return self.owner_type == "user"

    def where(self, prefix: str = "") -> Tuple[str, List[Any]]:
        """SQL predicate + parameters for this scope (alias-aware)."""
        if self.is_user:
            return (f"{prefix}owner_type = 'user' AND {prefix}owner_id = %s",
                    [self.owner_id])
        return (f"{prefix}owner_type = 'application' AND {prefix}application_id = %s",
                [self.owner_id])


class RepositoryError(Exception):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sets(fields: Dict[str, Any], allowed: set) -> tuple[str, list]:
    bad = set(fields) - allowed
    if bad:
        raise RepositoryError(f"Disallowed fields for update: {sorted(bad)}")
    return ", ".join(f"{k}=%s" for k in fields), list(fields.values())


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _load(raw: Optional[str]) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


# ---------------------------------------------------------------- types


class CredentialTypeRepository:
    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    def create(self, type_id: str, name: str, kind: str, display: str,
               description: str, inputs: Dict[str, Any], injectors: Dict[str, Any],
               managed: int = 0, created_by: str = "") -> None:
        now = _now()
        with self.pool.transaction() as conn:
            conn.execute(
                "INSERT INTO credential_types(id, name, kind, display, description,"
                " inputs_json, injectors_json, managed, created_at, updated_at, created_by)"
                " VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (type_id, name, kind or "custom", display or "", description or "",
                 _json(inputs or {"fields": [], "required": []}),
                 _json(injectors or {}), 1 if managed else 0, now, now, created_by or ""),
            )

    def update(self, type_id: str, **fields: Any) -> None:
        if not fields:
            return
        clause, values = _sets(fields, CREDENTIAL_TYPE_FIELDS)
        with self.pool.transaction() as conn:
            conn.execute(
                f"UPDATE credential_types SET {clause} WHERE id=%s", (*values, type_id))

    def delete(self, type_id: str) -> None:
        with self.pool.transaction() as conn:
            conn.execute("DELETE FROM credential_types WHERE id=%s", (type_id,))

    def get(self, type_id: str) -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT * FROM credential_types WHERE id=%s", (type_id,)).fetchone()
        return _map_type(row)

    def get_by_name(self, name: str) -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT * FROM credential_types WHERE name=%s", (name,)).fetchone()
        return _map_type(row)

    def list(self, kind: str = "", managed: Optional[bool] = None,
             limit: int = 200) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM credential_types"
        where: List[str] = []
        args: List[Any] = []
        if kind:
            where.append("kind = %s")
            args.append(kind)
        if managed is not None:
            where.append("managed = %s")
            args.append(1 if managed else 0)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY managed DESC, name ASC LIMIT %s"
        args.append(limit)
        with self.pool.acquire() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [_map_type(r) for r in rows]

    def counts_by_kind(self) -> Dict[str, int]:
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT kind, COUNT(*) c FROM credential_types GROUP BY kind").fetchall()
        return {r["kind"]: r["c"] for r in rows}


# ---------------------------------------------------------------- credentials


class CredentialRepository:
    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    def create(self, cred_id: str, name: str, type_id: Optional[str], type_name: str,
               inputs: Dict[str, Any], encrypted: bool, key_id: str,
               description: str = "", created_by: str = "",
               application_id: str = "default", *, scope: Optional[Scope] = None,
               expires_at: str = "") -> None:
        scope = scope or Scope.app(application_id)
        now = _now()
        owner_id = scope.owner_id if scope.is_user else None
        app_id = "" if scope.is_user else scope.owner_id
        with self.pool.transaction() as conn:
            conn.execute(
                "INSERT INTO credentials(id, application_id, name, type_id, type_name,"
                " description, inputs_json, encrypted, key_id, created_at, updated_at,"
                " created_by, owner_type, owner_id, expires_at)"
                " VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (cred_id, app_id, name, type_id, type_name, description or "",
                 _json(inputs or {}), 1 if encrypted else 0, key_id or "",
                 now, now, created_by or "", scope.owner_type, owner_id,
                 expires_at or ""),
            )

    def update(self, cred_id: str, **fields: Any) -> None:
        if not fields:
            return
        clause, values = _sets(fields, CREDENTIAL_FIELDS)
        with self.pool.transaction() as conn:
            conn.execute(f"UPDATE credentials SET {clause} WHERE id=%s", (*values, cred_id))

    def delete(self, cred_id: str) -> None:
        with self.pool.transaction() as conn:
            conn.execute("DELETE FROM credentials WHERE id=%s", (cred_id,))

    def get(self, cred_id: str, *, scope: Scope) -> Optional[Dict[str, Any]]:
        clause, params = scope.where()
        with self.pool.acquire() as conn:
            row = conn.execute(
                f"SELECT * FROM credentials WHERE id=%s AND {clause}",
                (cred_id, *params)).fetchone()
        return _map_cred(row)

    def get_by_name(self, name: str, *, scope: Scope) -> Optional[Dict[str, Any]]:
        clause, params = scope.where()
        with self.pool.acquire() as conn:
            row = conn.execute(
                f"SELECT * FROM credentials WHERE name=%s AND {clause}",
                (name, *params)).fetchone()
        return _map_cred(row)

    def get_many_by_name(self, names: List[str], *,
                         scope: Scope) -> Dict[str, Dict[str, Any]]:
        """Fetch several credentials at once (avoids N+1); returns {name: row}."""
        names = [n for n in (names or []) if n]
        if not names:
            return {}
        marks = ",".join(["%s"] * len(names))
        clause, params = scope.where()
        with self.pool.acquire() as conn:
            rows = conn.execute(
                f"SELECT * FROM credentials WHERE {clause} AND name IN ({marks})",
                (*params, *names)).fetchall()
        return {r["name"]: _map_cred(r) for r in rows}

    def page(self, limit: int = 20, cursor: str = "", type_name: str = "",
             q: str = "", *, scope: Scope) -> Dict[str, Any]:
        """Cursor pagination: cursor is the (created_at, id) of the previous page's last item."""
        clause, params = scope.where()
        sql = "SELECT * FROM credentials"
        where: List[str] = [clause]
        args: List[Any] = list(params)
        if type_name:
            where.append("type_name = %s")
            args.append(type_name)
        if q:
            where.append("(name ILIKE %s OR description ILIKE %s)")
            args += [f"%{q}%", f"%{q}%"]
        if cursor:
            cur_created, _, cur_id = cursor.partition("|")
            where.append("(created_at < %s OR (created_at = %s AND id < %s))")
            args += [cur_created, cur_created, cur_id]
        sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, id DESC LIMIT %s"
        args.append(limit + 1)

        with self.pool.acquire() as conn:
            rows = conn.execute(sql, args).fetchall()
        items = [_map_cred(r) for r in rows[:limit]]
        has_more = len(rows) > limit
        next_cursor = ""
        if has_more and len(rows) >= limit:
            last = rows[limit - 1]
            next_cursor = f"{last['created_at']}|{last['id']}"
        return {"items": items, "next_cursor": next_cursor, "has_more": has_more}

    def all_rows(self, limit: int = 1000) -> List[Dict[str, Any]]:
        """Every credential row, across applications and people (rekey / integrity scans only)."""
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT * FROM credentials ORDER BY created_at ASC LIMIT %s",
                (limit,)).fetchall()
        return [_map_cred(r) for r in rows]

    def count_by_type(self, type_id: str) -> int:
        """Global count: "is this type still in use" must see every tenant and every person."""
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT COUNT(*) c FROM credentials WHERE type_id=%s", (type_id,)).fetchone()
        return int(row["c"] or 0)

    def counts_by_type_name(self, scope: Scope) -> Dict[str, int]:
        clause, params = scope.where()
        with self.pool.acquire() as conn:
            rows = conn.execute(
                f"SELECT type_name, COUNT(*) c FROM credentials WHERE {clause}"
                " GROUP BY type_name", params).fetchall()
        return {r["type_name"]: r["c"] for r in rows}

    def count_scope(self, scope: Scope, encrypted: Optional[bool] = None) -> int:
        clause, params = scope.where()
        sql = f"SELECT COUNT(*) c FROM credentials WHERE {clause}"
        if encrypted is not None:
            sql += " AND encrypted = %s"
            params = [*params, 1 if encrypted else 0]
        with self.pool.acquire() as conn:
            row = conn.execute(sql, params).fetchone()
        return int(row["c"] or 0)

    def touch_used(self, cred_ids: List[str]) -> None:
        """Best-effort `last_used_at`; a failure here must never fail a run."""
        ids = [i for i in (cred_ids or []) if i]
        if not ids:
            return
        marks = ",".join(["%s"] * len(ids))
        try:
            with self.pool.transaction() as conn:
                conn.execute(
                    f"UPDATE credentials SET last_used_at=%s WHERE id IN ({marks})",
                    (_now(), *ids))
        except Exception:  # pragma: no cover - a read-only database still runs
            pass


# ---------------------------------------------------------------- mapping


def _map_type(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    d = dict(row)
    d["inputs"] = _load(d.pop("inputs_json", None)) or {"fields": [], "required": []}
    d["injectors"] = _load(d.pop("injectors_json", None)) or {}
    d["managed"] = bool(d.get("managed"))
    if not isinstance(d["inputs"], dict):
        d["inputs"] = {"fields": [], "required": []}
    d["inputs"].setdefault("fields", [])
    d["inputs"].setdefault("required", [])
    return d


def _map_cred(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    d = dict(row)
    d["inputs"] = _load(d.pop("inputs_json", None)) or {}
    d["encrypted"] = bool(d.get("encrypted"))
    d["owner_type"] = d.get("owner_type") or "application"
    d["owner_id"] = d.get("owner_id") or ""
    return d
