"""Data access layer for the policy template (global singleton).

UNIQUE on `scope_key`, currently only 'global' is written. The column exists so that a future
"platform baseline + team hardening" model only adds rows instead of changing the schema:
one row per `application:<id>`.

SQL only; rule parsing, caching, optimistic locking and permissions live in `services/control.py`.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from ..core.db import ConnectionPool

SCOPE_GLOBAL = "global"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row_to_dict(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    item = dict(row)
    try:
        item["rules"] = json.loads(item.get("rules_json") or "[]")
    except (TypeError, ValueError):
        # If the DB was corrupted by hand, do not 500 the whole endpoint: treat as empty rules
        # and let the service layer ask the user to save again
        item["rules"] = []
        item["rules_error"] = True
    return item


class ControlRepository:
    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    def get(self, scope_key: str = SCOPE_GLOBAL) -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT * FROM workflow_templates WHERE scope_key=%s", (scope_key,)
            ).fetchone()
        return _row_to_dict(row)

    def upsert(self, *, template_id: str, scope_key: str, name: str, description: str,
               rules: list, enabled: bool, enforcement: str,
               actor: str, expected_version: Optional[int] = None) -> Dict[str, Any]:
        """Save the whole template. With expected_version it uses an optimistic lock (None = skip).

        Returns the full saved row; a mismatched `expected_version` raises `ConflictError`
        (the service layer turns it into 409). New rows start at version 1, updates bump it by 1 —
        the version is the human-facing "which revision of the policy is this", not an internal
        counter, so no timestamp is needed.
        """
        now = _now()
        payload = json.dumps(rules or [], ensure_ascii=False)
        with self.pool.transaction() as conn:
            cur = conn.execute(
                "SELECT id, version FROM workflow_templates WHERE scope_key=%s", (scope_key,)
            ).fetchone()
            if cur is None:
                conn.execute(
                    "INSERT INTO workflow_templates(id, scope_key, name, description,"
                    " version, enabled, enforcement, rules_json, created_by, updated_by,"
                    " created_at, updated_at)"
                    " VALUES(%s,%s,%s,%s,1,%s,%s,%s,%s,%s,%s,%s)",
                    (template_id, scope_key, name, description,
                     1 if enabled else 0, enforcement, payload,
                     actor, actor, now, now),
                )
            else:
                if expected_version is not None and int(cur["version"]) != int(expected_version):
                    raise _VersionConflict(int(cur["version"]), int(expected_version))
                conn.execute(
                    "UPDATE workflow_templates SET name=%s, description=%s, version=version+1,"
                    " enabled=%s, enforcement=%s, rules_json=%s, updated_by=%s, updated_at=%s"
                    " WHERE scope_key=%s",
                    (name, description, 1 if enabled else 0, enforcement, payload,
                     actor, now, scope_key),
                )
        return self.get(scope_key) or {}

    def patch(self, scope_key: str, *, enabled: Optional[bool] = None,
              enforcement: Optional[str] = None, actor: str = "") -> Optional[Dict[str, Any]]:
        """Change only the switch / enforcement level, not the rules, and do not bump the version
        (the policy content has not changed)."""
        sets, args = [], []
        if enabled is not None:
            sets.append("enabled=%s")
            args.append(1 if enabled else 0)
        if enforcement is not None:
            sets.append("enforcement=%s")
            args.append(enforcement)
        if not sets:
            return self.get(scope_key)
        sets += ["updated_by=%s", "updated_at=%s"]
        args += [actor, _now(), scope_key]
        with self.pool.transaction() as conn:
            conn.execute(f"UPDATE workflow_templates SET {', '.join(sets)} WHERE scope_key=%s",
                         args)
        return self.get(scope_key)

    def delete(self, scope_key: str = SCOPE_GLOBAL) -> bool:
        with self.pool.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM workflow_templates WHERE scope_key=%s", (scope_key,))
            return bool(cur.rowcount)


class _VersionConflict(Exception):
    """Optimistic lock conflict (the service layer turns it into 409)."""

    def __init__(self, current: int, expected: int):
        self.current = current
        self.expected = expected
        super().__init__(f"Template was modified by someone else (current v{current}, "
                         f"you edited based on v{expected})")
