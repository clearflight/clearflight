"""Data access layer for releases (release ledger).

The source of truth is the runs table; releases.status is only a snapshot:
- Read paths always LEFT JOIN runs and use COALESCE to get the real status;
- When a run reaches a terminal state, sync_status() lazily writes the snapshot back (still
  displayable after the run has been pruned).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..core.db import ConnectionPool
from .runs import TERMINAL_STATUSES

RELEASE_FIELDS = {
    "status", "message", "finished_at", "duration_ms", "run_id",
    "workflow", "workflow_path", "env", "version", "stage_total", "stage_done",
}

# The ledger's built-in flow. Used only to seed the column order and to label a column
# "standard" in the UI -- the table itself is configured per application.
STANDARD_STAGES = ("build", "deployment", "test", "release", "post-release")

# Terminal run states. Shared with the run repository on purpose: a hand-written list
# dropped "timed_out" here once, which left releases of timed-out runs pending forever.
TERMINAL = TERMINAL_STATUSES

_SELECT = (
    "SELECT r.*, s.status AS run_status, s.duration_ms AS run_duration,"
    " s.finished_at AS run_finished, s.message AS run_message"
    " FROM releases r LEFT JOIN runs s ON s.id = r.run_id"
)


def _like(term: str) -> str:
    """Wrap a search term for ILIKE, escaping the two wildcards.

    Without this, typing `1.0_1` matches `1.0.1` (the `_` is "any one character") and a lone
    `%` matches the whole ledger -- a search box that answers "everything" reads as broken.
    PostgreSQL's LIKE treats a backslash in the pattern as the escape character by default.
    """
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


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


class ReleaseRepository:
    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    # ---------------------------------------------------------------- writes

    def create(self, release_id: str, component: str, version: str, env: str,
               workflow: str, workflow_path: str, run_id: str,
               params: Dict[str, Any], created_by: str = "",
               request_id: str = "", application_id: str = "default") -> None:
        with self.pool.transaction() as conn:
            conn.execute(
                "INSERT INTO releases(id, application_id, component, version, env, workflow,"
                " workflow_path, run_id, status, params_json, created_at, created_by,"
                " request_id)"
                " VALUES(%s,%s,%s,%s,%s,%s,%s,%s,'pending',%s,%s,%s,%s)",
                (release_id, application_id, component, version, env or "default",
                 workflow, workflow_path or "", run_id, _json(params or {}), _now(),
                 created_by or "", request_id or ""),
            )

    def update(self, release_id: str, **fields: Any) -> None:
        if not fields:
            return
        clause, values = _sets(fields, RELEASE_FIELDS)
        with self.pool.transaction() as conn:
            conn.execute(f"UPDATE releases SET {clause} WHERE id=%s", (*values, release_id))

    def sync_status(self, run_id: str) -> bool:
        """Write the run's terminal state back to the releases snapshot. Idempotent; skipped when
        the run is not terminal."""
        if not run_id:
            return False
        with self.pool.transaction() as conn:
            row = conn.execute(
                "SELECT status, message, duration_ms, finished_at FROM runs WHERE id=%s",
                (run_id,)).fetchone()
            if not row or row["status"] not in TERMINAL:
                return False
            marks = ",".join(["%s"] * len(TERMINAL))
            stages = conn.execute(
                f"SELECT COUNT(*) c, SUM(CASE WHEN status IN ({marks}) THEN 1 ELSE 0 END) d"
                " FROM stage_runs WHERE run_id=%s",
                (*TERMINAL, run_id)).fetchone()
            conn.execute(
                "UPDATE releases SET status=%s, message=%s, duration_ms=%s, finished_at=%s,"
                " stage_total=%s, stage_done=%s WHERE run_id=%s AND status != %s",
                (row["status"], row["message"] or "", row["duration_ms"],
                 row["finished_at"], stages["c"] or 0, stages["d"] or 0,
                 run_id, row["status"]),
            )
        return True

    # ---------------------------------------------------------------- reads

    def get(self, release_id: str, application_id: str = "default") -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute(
                f"{_SELECT} WHERE r.id=%s AND r.application_id=%s",
                (release_id, application_id)).fetchone()
        return _map(row)

    def get_by_run(self, run_id: str, application_id: str = "default") -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute(
                f"{_SELECT} WHERE r.run_id=%s AND r.application_id=%s",
                (run_id, application_id)).fetchone()
        return _map(row)

    def page(self, limit: int = 20, cursor: str = "", component: str = "",
             status: str = "", env: str = "", tags: Optional[List[str]] = None,
             q: str = "", application_id: str = "default") -> Dict[str, Any]:
        """Cursor pagination: cursor is `<created_at>|<seq>` of the previous page's last item.

        `seq` (identity) rather than `id`: ids are random hex, so ordering by them at the same
        microsecond is a coin flip and a page boundary could repeat or skip a row.
        """
        sql = _SELECT
        where: List[str] = ["r.application_id = %s"]
        args: List[Any] = [application_id]
        if q and q.strip():
            # What a reader remembers about a release: the version they shipped, the component
            # it belonged to, the pipeline that ran it, or the id from a link. Lower-cased by
            # ILIKE, so "PROD" finds a pipeline named "prod".
            like = _like(q.strip())
            where.append("(r.id ILIKE %s OR r.component ILIKE %s"
                         " OR r.version ILIKE %s OR r.workflow ILIKE %s)")
            args += [like, like, like, like]
        if component:
            where.append("r.component = %s")
            args.append(component)
        if env:
            where.append("r.env = %s")
            args.append(env)
        if status:
            where.append("COALESCE(s.status, r.status) = %s")
            args.append(status)
        if tags:
            # AND, not OR: "prod hotfix" means both, so a second term narrows the result the way
            # a second filter does. Case-insensitive for the same reason clean_labels() dedupes
            # `Prod`/`prod`: one label must not need two searches.
            keys = sorted({t.casefold() for t in tags if t})
            marks = ",".join(["%s"] * len(keys))
            where.append(
                " (SELECT COUNT(DISTINCT lower(x.value)) FROM"
                " jsonb_array_elements_text(r.tags_json::jsonb) AS x(value)"
                f" WHERE lower(x.value) IN ({marks})) = %s")
            args += keys + [len(keys)]
        if cursor:
            cur_created, _, cur_seq = cursor.partition("|")
            where.append("(r.created_at < %s OR (r.created_at = %s AND r.seq < %s))")
            args += [cur_created, cur_created, int(cur_seq or 0)]
        sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY r.created_at DESC, r.seq DESC LIMIT %s"
        args.append(limit + 1)

        with self.pool.acquire() as conn:
            rows = conn.execute(sql, args).fetchall()
        items = [_map(r) for r in rows[:limit]]
        has_more = len(rows) > limit
        next_cursor = ""
        if has_more and len(rows) >= limit:
            last = rows[limit - 1]
            next_cursor = f"{last['created_at']}|{last['seq']}"
        return {"items": items, "next_cursor": next_cursor, "has_more": has_more}

    def last_by_components(self, names: Optional[List[str]] = None,
                           application_id: str = "default") -> Dict[str, Dict[str, Any]]:
        """Fetch the latest release of several components at once (avoids N+1)."""
        sql = (
            "SELECT r.*, s.status AS run_status, s.duration_ms AS run_duration,"
            " s.finished_at AS run_finished, s.message AS run_message"
            " FROM releases r LEFT JOIN runs s ON s.id = r.run_id"
            " WHERE r.application_id = %s"
            " AND r.seq = (SELECT MAX(x.seq) FROM releases x"
            " WHERE x.component = r.component AND x.application_id = r.application_id)"
        )
        args: List[Any] = [application_id]
        if names:
            marks = ",".join(["%s"] * len(names))
            sql += f" AND r.component IN ({marks})"
            args += list(names)
        with self.pool.acquire() as conn:
            rows = conn.execute(sql, args).fetchall()
        out: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            item = _map(r)
            out[item["component"]] = item
        return out

    def latest_version(self, component: str, env: str = "",
                       application_id: str = "default") -> Optional[str]:
        sql = "SELECT version FROM releases WHERE application_id=%s AND component=%s"
        args: List[Any] = [application_id, component]
        if env:
            sql += " AND env=%s"
            args.append(env)
        sql += " ORDER BY created_at DESC, seq DESC LIMIT 1"
        with self.pool.acquire() as conn:
            row = conn.execute(sql, args).fetchone()
        return row["version"] if row else None

    def has_success(self, component: str, version: str, env: str,
                    application_id: str = "default") -> bool:
        """Whether the same component + version + env was released successfully before (a guard
        against duplicate releases; it does not block rerunning a failed one)."""
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT COUNT(*) c FROM releases r WHERE r.application_id=%s AND r.component=%s"
                " AND r.version=%s AND r.env=%s AND COALESCE("
                "  (SELECT s.status FROM runs s WHERE s.id = r.run_id), r.status) = 'success'",
                (application_id, component, version, env)).fetchone()
        return bool(row["c"])

    def has_active(self, component: str, version: str, env: str,
                   application_id: str = "default") -> bool:
        """Whether a release of the same component + version + env is still in flight.

        has_success() only blocks a *successful* duplicate, so two clicks (or two people)
        could start the same version in the same environment twice; the ledger then holds two
        rows for one release.
        """
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT COUNT(*) c FROM releases r WHERE r.application_id=%s AND r.component=%s"
                " AND r.version=%s AND r.env=%s AND COALESCE("
                "  (SELECT s.status FROM runs s WHERE s.id = r.run_id), r.status)"
                " IN ('pending','running','waiting')",
                (application_id, component, version, env)).fetchone()
        return bool(row["c"])

    def count_by_component(self, component: str,
                           application_id: str = "default") -> int:
        """Releases recorded for a component (the delete guard: history would be orphaned)."""
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT COUNT(*) c FROM releases WHERE application_id=%s AND component=%s",
                (application_id, component)).fetchone()
        return int(row["c"]) if row else 0

    def status_counts(self, application_id: str = "default") -> Dict[str, int]:
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT COALESCE(s.status, r.status) st, COUNT(*) c FROM releases r"
                " LEFT JOIN runs s ON s.id = r.run_id"
                " WHERE r.application_id=%s GROUP BY st", (application_id,)).fetchall()
        return {r["st"]: r["c"] for r in rows}

    def latest_run_id(self, application_id: str = "default") -> str:
        """Run of the most recent release; the column layout is seeded from its stage order."""
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT run_id FROM releases WHERE application_id=%s AND run_id IS NOT NULL"
                " ORDER BY created_at DESC, id DESC LIMIT 1", (application_id,)).fetchone()
        return (row["run_id"] or "") if row else ""

    def set_tags(self, release_id: str, tags: List[str],
                 application_id: str = "default") -> bool:
        """Replace the label list of one release. Returns False when the row is not ours."""
        with self.pool.transaction() as conn:
            cur = conn.execute(
                "UPDATE releases SET tags_json=%s WHERE id=%s AND application_id=%s",
                (_json(list(tags)), release_id, application_id))
            return cur.rowcount > 0

    def tag_usage(self, application_id: str = "default",
                  limit: int = 200) -> List[Dict[str, Any]]:
        """Every label used in this ledger with its release count, most used first.

        Grouped on the folded value so `Prod` and `prod` are one entry (the spelling shown is
        whichever sorts first — stable, if arbitrary; the UI only needs one representative).
        """
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT min(x.value) AS tag, COUNT(*) AS c FROM releases r"
                " CROSS JOIN LATERAL jsonb_array_elements_text(r.tags_json::jsonb) AS x(value)"
                " WHERE r.application_id=%s GROUP BY lower(x.value)"
                " ORDER BY c DESC, lower(x.value) LIMIT %s",
                (application_id, max(1, limit))).fetchall()
        return [{"tag": r["tag"], "count": int(r["c"])} for r in rows]


class LedgerColumnRepository:
    """Order / label / visibility of the release ledger's stage columns.

    Deliberately narrow: it never invents stage names from the workflow files -- the service
    decides what "seen so far" means and this layer only persists the layout.
    """

    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    def list(self, application_id: str = "default") -> List[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT name, label, position, visible FROM release_ledger_columns"
                " WHERE application_id=%s ORDER BY position", (application_id,)).fetchall()
        return [dict(r) for r in rows]

    def replace(self, application_id: str, rows: List[Dict[str, Any]],
                actor: str = "") -> None:
        """Whole-list replacement: dragging one row changes half the positions, so a per-row
        PATCH would leave a half-applied order on failure."""
        now = _now()
        with self.pool.transaction() as conn:
            conn.execute("DELETE FROM release_ledger_columns WHERE application_id=%s",
                         (application_id,))
            conn.executemany(
                "INSERT INTO release_ledger_columns(application_id, name, label, position,"
                " visible, updated_at, updated_by) VALUES(%s,%s,%s,%s,%s,%s,%s)",
                [(application_id, r["name"], r.get("label") or "", i,
                  1 if r.get("visible", True) else 0, now, actor)
                 for i, r in enumerate(rows)])

    def delete_all(self, application_id: str = "default") -> None:
        with self.pool.transaction() as conn:
            conn.execute("DELETE FROM release_ledger_columns WHERE application_id=%s",
                         (application_id,))

    def append_missing(self, application_id: str, names: List[str],
                       actor: str = "") -> int:
        """Append hidden rows for stages nobody configured yet; returns how many were added.

        Appended hidden on purpose: a new workflow must not silently widen everybody's ledger.
        """
        if not names:
            return 0
        now = _now()
        added = 0
        with self.pool.transaction() as conn:
            have = {r["name"] for r in conn.execute(
                "SELECT name FROM release_ledger_columns WHERE application_id=%s",
                (application_id,))}
            row = conn.execute(
                "SELECT COALESCE(MAX(position), -1) m FROM release_ledger_columns"
                " WHERE application_id=%s", (application_id,)).fetchone()
            pos = int(row["m"]) if row else -1
            for name in names:
                if not name or name in have:
                    continue
                pos += 1
                conn.execute(
                    "INSERT INTO release_ledger_columns(application_id, name,"
                    " label, position, visible, updated_at, updated_by)"
                    " VALUES(%s,%s,'',%s,0,%s,%s)"
                    " ON CONFLICT (application_id, name) DO NOTHING",
                    (application_id, name, pos, now, actor))
                have.add(name)
                added += 1
        return added


def _map(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    item = dict(row)
    item.pop("seq", None)             # identity column, ordering only
    # Prefer the source of truth: use the run's status while the run still exists; fall back to
    # the snapshot only after the run has been pruned
    run_status = item.pop("run_status", None)
    item["status"] = run_status or item.get("status")
    item["run_missing"] = not run_status
    if run_status:
        item["duration_ms"] = item.pop("run_duration", None)
        item["finished_at"] = item.pop("run_finished", None)
        item["message"] = item.pop("run_message", None) or ""
    else:
        item.pop("run_duration", None)
        item.pop("run_finished", None)
        item.pop("run_message", None)
    try:
        item["params"] = json.loads(item.get("params_json") or "{}")
    except json.JSONDecodeError:
        item["params"] = {}
    # Same shape as components: a plain list on the wire, JSON text in the row. A hand-edited
    # row must not 500 the ledger, so a parse failure reads as "untagged".
    try:
        parsed = json.loads(item.pop("tags_json", "[]") or "[]")
        item["tags"] = [str(t) for t in parsed] if isinstance(parsed, list) else []
    except (json.JSONDecodeError, TypeError):
        item["tags"] = []
    return item
