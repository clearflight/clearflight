"""Data access layer for runs / stage_runs / step_runs.

Updates are only allowed through allowlisted fields (never build column names with f-strings).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..core.db import ConnectionPool

# ---------------------------------------------------------------- field allowlists

RUN_FIELDS = {
    "workflow", "workflow_path", "status", "backend", "params_json", "created_at",
    "started_at", "finished_at", "duration_ms", "message", "request_id",
    # Runtime workflow snapshot coordinates (content lives in runs.workflow_yaml, with the
    # per-run workflow.yml kept as a local cache/fallback for rows written before m0013)
    "workflow_rev", "workflow_sha256",
    # How the manual gate was released on the first launch (1=auto 0=wait for trigger),
    # reused on rerun
    "auto_approve",
    # Initiator identity triple: display name / user id / source
    # Written only at creation and immutable afterwards — once a run starts, "who started it"
    # is a fait accompli.
    "actor", "actor_id", "actor_source",
    # Scheduling state: how far the run got, which process is driving it, and the two
    # requests that used to live only in memory (cancel / timeout).
    "phase", "owner", "lease_until", "cancel_requested", "timed_out",
    # Start of the current execution attempt. `started_at` is the run's original start (what
    # `{{ now }}` reproduces on a rerun); the workflow timeout is measured from this one, so a
    # rerun gets a fresh budget instead of the previous attempt's spent one.
    "attempt_started_at",
}
STAGE_FIELDS = {
    "name", "display", "position", "status", "started_at", "finished_at",
    "duration_ms", "message",
}
# Terminal run states. Cleanup policy and status checks must share this one list — the cleanup
# list previously missed `timed_out` (Phase-1 review issue 5), so long-running timed-out tasks
# were never reclaimed.
TERMINAL_STATUSES = ("success", "failed", "skipped", "canceled", "timed_out")

STEP_FIELDS = {
    "name", "module", "args_json", "position", "status", "backend", "attempt", "rc",
    "changed", "started_at", "finished_at", "duration_ms", "stdout", "stderr",
    "result_json", "message",
    # the approval gate and the execution lease (see the migration docstring)
    "gate_deadline", "approved_at", "approved_by", "owner", "lease_until",
}


class RepositoryError(Exception):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _plus(seconds: int) -> str:
    """A moment `seconds` in the future, in the same format as `_now`.

    Every timestamp in this table is `+00:00`-suffixed ISO, which sorts correctly as a string
    -- that is what makes the lease checks a plain `lease_until < %s` comparison.
    """
    return (datetime.now(timezone.utc) + timedelta(seconds=max(0, int(seconds)))).isoformat()


def _sets(fields: Dict[str, Any], allowed: set) -> tuple[str, list]:
    bad = set(fields) - allowed
    if bad:
        raise RepositoryError(f"Disallowed fields for update: {sorted(bad)}")
    clause = ", ".join(f"{k}=%s" for k in fields)
    return clause, list(fields.values())


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _load(raw: Optional[str]) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


# ---------------------------------------------------------------- runs


class RunRepository:
    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    def create(self, run_id: str, workflow: str, workflow_path: str, params: Dict[str, Any],
               backend: str, request_id: str = "", application_id: str = "default",
               workflow_rev: str = "", workflow_sha256: str = "",
               actor: str = "", actor_id: str = "",
               actor_source: str = "", workflow_yaml: str = "") -> None:
        """Create a run. The actor triple is immutable once the run starts.

        `auto_approve` stays in the table for historical rows (runs created before approval
        became a workflow declaration); new rows are written with 1 and nothing reads it.
        `workflow_yaml` is the raw workflow text this run executes; it is stored in the
        database so any instance can read the snapshot.
        """
        with self.pool.transaction() as conn:
            conn.execute(
                "INSERT INTO runs(id, application_id, workflow, workflow_path, status, backend,"
                " params_json, created_at, message, request_id, workflow_rev, workflow_sha256,"
                " workflow_yaml, auto_approve, actor, actor_id, actor_source)"
                " VALUES(%s,%s,%s,%s,'pending',%s,%s,%s,'',%s,%s,%s,%s,1,%s,%s,%s)",
                (run_id, application_id, workflow, workflow_path, backend,
                 _json(params or {}), _now(), request_id,
                 workflow_rev or "", workflow_sha256 or "", workflow_yaml or "",
                 actor or "", actor_id or "", actor_source or ""),
            )

    def workflow_text(self, run_id: str) -> Optional[str]:
        """The raw workflow YAML snapshot stored on the run row; None when the run is absent.

        Kept out of `get()` / `_map()` so list and detail payloads do not carry the full YAML
        document on every query (and the API response models cannot leak it through extra=allow).
        """
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT workflow_yaml FROM runs WHERE id=%s", (run_id,)).fetchone()
        if row is None:
            return None
        return row["workflow_yaml"] or ""

    def get(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute("SELECT * FROM runs WHERE id=%s", (run_id,)).fetchone()
        return self._map(row)

    def update(self, run_id: str, **fields: Any) -> None:
        if not fields:
            return
        clause, values = _sets(fields, RUN_FIELDS)
        with self.pool.transaction() as conn:
            conn.execute(f"UPDATE runs SET {clause} WHERE id=%s", (*values, run_id))

    def cancel_if_active(self, run_id: str, message: str = "") -> bool:
        """Mark a run canceled only while it is still running; return whether it changed.

        The engine calls this when it no longer holds the run (after a restart, say). Writing
        the status unconditionally raced with the finishing write: a run that completed between
        the status check and the update ended up "canceled" while its steps had succeeded.
        """
        marks = ",".join(["%s"] * len(TERMINAL_STATUSES))
        now = _now()
        with self.pool.transaction() as conn:
            cur = conn.execute(
                f"UPDATE runs SET status='canceled', finished_at=%s, message=%s"
                f" WHERE id=%s AND status NOT IN ({marks})",
                (now, message, run_id, *TERMINAL_STATUSES),
            )
            return cur.rowcount > 0

    # ------------------------------------------------------------ scheduling
    #
    # A "lease" is the right to drive a run: `owner` names the process, `lease_until` is when
    # that right lapses unless renewed. Everything here is a conditional UPDATE and a rowcount
    # check -- no read-then-write, because the whole point is that two processes may be looking
    # at the same row at the same time.

    def claim(self, run_id: str, owner: str, ttl_seconds: int,
              can_steal: Optional[Callable[[str], bool]] = None) -> bool:
        """Take the lease on a run if nobody else holds a live one.

        Returns True only for the one caller that won. A stale lease (`lease_until` in the
        past) is free to take: that is how a run abandoned by a killed process gets picked up
        again, and it is also why `lease_until` is renewed on every scheduler tick rather than
        once per stage.

        `can_steal(owner)` lets the caller break a *not yet expired* lease when it can prove
        the holder is gone -- same host, pid no longer exists. Without it a restart would sit
        idle for the full TTL before resuming its own runs.
        """
        now = _now()
        until = _plus(ttl_seconds)
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT owner, lease_until FROM runs WHERE id=%s", (run_id,)).fetchone()
            if row is None:
                return False
            held, until_db = row["owner"], row["lease_until"] or ""
            if held and held != owner and until_db >= now:
                if not (can_steal and can_steal(held)):
                    return False
                # The holder is provably gone, so its lease stops counting. Dropping it first
                # is what lets the UPDATE below match: SQL cannot express "that pid is dead".
                with self.pool.transaction() as conn:
                    conn.execute(
                        "UPDATE runs SET owner='', lease_until='' WHERE id=%s AND owner=%s",
                        (run_id, held))
        with self.pool.transaction() as conn:
            cur = conn.execute(
                "UPDATE runs SET owner=%s, lease_until=%s"
                " WHERE id=%s AND status IN ('pending','running','waiting')"
                "   AND (owner IN ('', %s) OR lease_until < %s)",
                (owner, until, run_id, owner, now),
            )
            return cur.rowcount > 0

    def renew(self, run_id: str, owner: str, ttl_seconds: int) -> bool:
        """Extend our own lease. False means we lost it -- stop working on this run."""
        with self.pool.transaction() as conn:
            cur = conn.execute(
                "UPDATE runs SET lease_until=%s WHERE id=%s AND owner=%s",
                (_plus(ttl_seconds), run_id, owner),
            )
            return cur.rowcount > 0

    def release(self, run_id: str, owner: str) -> None:
        with self.pool.transaction() as conn:
            conn.execute(
                "UPDATE runs SET owner='', lease_until='' WHERE id=%s AND owner=%s",
                (run_id, owner),
            )

    def yield_run(self, run_id: str, owner: str) -> None:
        """Give a running run back so a successor can drive it, without cancelling it.

        Used on shutdown: the process is going away, the run is not finished. Status returns to
        `pending` (it is runnable again) while `phase` stays where it was -- the work already
        done must not be repeated, and the next process resumes from the next layer.
        """
        with self.pool.transaction() as conn:
            conn.execute(
                "UPDATE runs SET status='pending', owner='', lease_until=''"
                " WHERE id=%s AND owner=%s AND status IN ('running','waiting')",
                (run_id, owner),
            )

    def list_schedulable(self, limit: int = 200) -> List[Dict[str, Any]]:
        """Every run that still has work: cheap enough to scan each tick."""
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT * FROM runs WHERE status IN ('pending','running','waiting')"
                " ORDER BY created_at LIMIT %s", (limit,)).fetchall()
        return [self._map(r) for r in rows if r is not None]

    def request_cancel(self, run_id: str) -> bool:
        """Persist "stop this run". Returns False when it already finished.

        The in-process Event is still set by the engine (so a running step notices within
        milliseconds), but the flag is what survives a restart and what another instance sees.
        """
        marks = ",".join(["%s"] * len(TERMINAL_STATUSES))
        with self.pool.transaction() as conn:
            cur = conn.execute(
                f"UPDATE runs SET cancel_requested=1 WHERE id=%s AND status NOT IN ({marks})",
                (run_id, *TERMINAL_STATUSES),
            )
            return cur.rowcount > 0

    def mark_timed_out(self, run_id: str) -> bool:
        """Flag the run as killed by the workflow timeout, then ask it to stop."""
        marks = ",".join(["%s"] * len(TERMINAL_STATUSES))
        with self.pool.transaction() as conn:
            cur = conn.execute(
                f"UPDATE runs SET timed_out=1, cancel_requested=1"
                f" WHERE id=%s AND status NOT IN ({marks})",
                (run_id, *TERMINAL_STATUSES),
            )
            return cur.rowcount > 0

    def recover_orphans(self, can_steal: Callable[[str], bool]) -> Dict[str, Any]:
        """Move runs abandoned by a dead process back to a runnable state.

        A step interrupted mid-flight goes back to `pending`, not `failed`: it never finished,
        so "failed" would be a lie, and rerunning it is exactly what a CI step is expected to
        tolerate. A `manual` step is left alone -- it is waiting for a person, not for a
        process, and the approval it is waiting for may still arrive.

        Only runs whose lease is lapsed (or whose holder is provably gone) are touched; a live
        peer's runs stay untouched.
        """
        now = _now()
        with self.pool.transaction() as conn:
            # `FOR UPDATE` locks every candidate row for the duration of this transaction, so
            # the read of `owner`/`lease_until` and the UPDATE below are one atomic unit: a
            # peer that claims a run between the two is blocked until we commit, and its own
            # UPDATE then re-evaluates against our committed state instead of racing us.
            rows = conn.execute(
                "SELECT id, owner, lease_until FROM runs"
                " WHERE status IN ('pending','running','waiting') FOR UPDATE").fetchall()
            orphans = [r["id"] for r in rows
                       if not r["owner"] or (r["lease_until"] or "") < now
                       or can_steal(r["owner"])]
            if not orphans:
                return {"runs": 0, "steps": 0}
            marks = ",".join(["%s"] * len(orphans))
            steps = conn.execute(
                f"UPDATE step_runs SET status='pending', message='Interrupted by restart',"
                f" owner='', lease_until='', started_at=NULL"
                f" WHERE status='running' AND run_id IN ({marks})", tuple(orphans))
            # A run parked at an approval/input gate is `waiting` on purpose and holds no
            # lease; sweeping it back to `pending` would make its status flicker on every
            # recovery scan of another instance. Only an interrupted `running` run is re-queued.
            runs = conn.execute(
                f"UPDATE runs SET status='pending', owner='', lease_until=''"
                f" WHERE id IN ({marks}) AND status='running'", tuple(orphans))
        return {"runs": runs.rowcount, "steps": steps.rowcount}

    def unfinished(self) -> List[Dict[str, Any]]:
        """Runs that claim to be executing (used by startup to decide whether to warn)."""
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT * FROM runs WHERE status IN ('running','waiting')").fetchall()
        return [self._map(r) for r in rows]

    def page(self, limit: int = 20, cursor: str = "", status: str = "",
             workflow: str = "", application_id: str = "default") -> Dict[str, Any]:
        """Cursor pagination: the cursor is the `seq` of the last item on the previous page.

        Why not `created_at`: it is an ISO string with an offset, so lexicographic order matches
        time order only within one time zone; after the server changes zone, old and new rows mix
        badly — which shows up as pages silently skipping runs (Phase-5 review issue 7).
        `seq` is an identity column: insertion order, monotonic, immune to time zones.
        """
        sql = "SELECT * FROM runs"
        where, args = ["application_id = %s"], [application_id]
        if status:
            where.append("status = %s")
            args.append(status)
        if workflow:
            where.append("workflow = %s")
            args.append(workflow)
        if cursor:
            try:
                after = int(cursor)
            except (TypeError, ValueError):
                after = 0      # legacy format (created_at|id) or garbage: treat as first page
            if after:
                where.append("seq < %s")
                args.append(after)
        sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY seq DESC LIMIT %s"
        args.append(limit + 1)

        with self.pool.acquire() as conn:
            rows = conn.execute(sql, args).fetchall()
        items = [self._map(r) for r in rows[:limit]]     # `_map` drops the ordering column
        has_more = len(rows) > limit
        next_cursor = ""
        if has_more and items:
            next_cursor = str(rows[limit - 1]["seq"])
        return {"items": items, "next_cursor": next_cursor, "has_more": has_more}

    def count_active(self, application_id: str = "default") -> int:
        with self.pool.acquire() as conn:
            return conn.execute(
                "SELECT COUNT(*) c FROM runs WHERE application_id=%s"
                " AND status IN ('pending','running','waiting')", (application_id,)
            ).fetchone()["c"]

    def list_active(self, application_id: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM runs WHERE status IN ('pending','running','waiting')"
        args: List[Any] = []
        if application_id is not None:
            sql += " AND application_id = %s"
            args.append(application_id)
        sql += " ORDER BY created_at"
        with self.pool.acquire() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [self._map(r) for r in rows]

    def reap_stale(self, older_than_iso: str) -> int:
        """Mark stranded running/pending runs as canceled (fallback after a process restart,
        across all applications)."""
        with self.pool.transaction() as conn:
            cur = conn.execute(
                "UPDATE runs SET status='canceled', finished_at=%s,"
                " message=CASE WHEN message='' THEN 'System restart, run canceled' ELSE message END"
                " WHERE status IN ('pending','running','waiting') AND created_at < %s",
                (older_than_iso, older_than_iso),
            )
            n = cur.rowcount or 0
            if n:
                conn.execute(
                    "UPDATE stage_runs SET status='canceled' WHERE status IN ('pending','running','waiting')"
                    " AND run_id IN (SELECT id FROM runs WHERE status='canceled')"
                )
                # steps can also be 'manual' (waiting for a human approval gate): missing them
                # leaves them waiting forever, and after a restart nobody can release or cancel
                # them (Phase-2 review issue 3)
                conn.execute(
                    "UPDATE step_runs SET status='canceled' WHERE status IN"
                    " ('pending','running','manual','waiting')"
                    " AND run_id IN (SELECT id FROM runs WHERE status='canceled')"
                )
            return n

    def status_counts(self, application_id: str = "default") -> Dict[str, int]:
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) c FROM runs WHERE application_id=%s GROUP BY status",
                (application_id,)).fetchall()
        return {r["status"]: r["c"] for r in rows}

    def expired(self, before_iso: str, keep_latest: int = 0,
                application_id: str = "default") -> List[str]:
        """Return the terminal run ids eligible for cleanup (keeping the latest keep_latest)."""
        marks = ",".join(["%s"] * len(TERMINAL_STATUSES))
        with self.pool.acquire() as conn:
            rows = conn.execute(
                f"SELECT id FROM runs WHERE application_id=%s AND status IN ({marks})"
                " AND finished_at IS NOT NULL AND finished_at < %s"
                " ORDER BY finished_at DESC",
                (application_id, *TERMINAL_STATUSES, before_iso),
            ).fetchall()
        ids = [r["id"] for r in rows]
        return ids[keep_latest:] if keep_latest else ids

    def oldest_overflow(self, keep_latest: int,
                        application_id: str = "default") -> List[str]:
        """Return the run ids beyond the count-based retention limit."""
        marks = ",".join(["%s"] * len(TERMINAL_STATUSES))
        with self.pool.acquire() as conn:
            rows = conn.execute(
                f"SELECT id FROM runs WHERE application_id=%s AND status IN ({marks})"
                " ORDER BY created_at DESC",
                (application_id, *TERMINAL_STATUSES),
            ).fetchall()
        return [r["id"] for r in rows[keep_latest:]]

    def application_ids(self) -> List[str]:
        """application_ids that ever appeared in the DB (including historical runs of deleted
        applications)."""
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT DISTINCT application_id FROM runs WHERE application_id <> ''"
            ).fetchall()
        return [r["application_id"] for r in rows]

    def delete(self, run_id: str) -> None:
        # Child tables rely on ON DELETE CASCADE
        with self.pool.transaction() as conn:
            conn.execute("DELETE FROM runs WHERE id=%s", (run_id,))

    @staticmethod
    def _map(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if row is None:
            return None
        d = dict(row)
        d.pop("seq", None)            # identity column, ordering only
        d.pop("workflow_yaml", None)  # large snapshot; fetched on demand via workflow_text()
        d["params"] = _load(d.pop("params_json", None)) or {}
        return d


# ---------------------------------------------------------------- stages


class StageRepository:
    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    def create(self, stage_id: str, run_id: str, name: str, display: str, position: int) -> None:
        with self.pool.transaction() as conn:
            conn.execute(
                "INSERT INTO stage_runs(id, run_id, name, display, position, status, message)"
                " VALUES(%s,%s,%s,%s,%s,'pending','')",
                (stage_id, run_id, name, display or name, position),
            )

    def update(self, stage_id: str, **fields: Any) -> None:
        if not fields:
            return
        clause, values = _sets(fields, STAGE_FIELDS)
        with self.pool.transaction() as conn:
            conn.execute(f"UPDATE stage_runs SET {clause} WHERE id=%s", (*values, stage_id))

    def list_by_runs(self, run_ids: List[str]) -> Dict[str, List[Dict[str, Any]]]:
        """Bulk fetch stages of several runs (for list pages, avoids N+1 queries)."""
        if not run_ids:
            return {}
        marks = ",".join(["%s"] * len(run_ids))
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT id, run_id, name, display, position, status, duration_ms, message"
                " FROM stage_runs WHERE run_id IN (" + marks + ")"
                " ORDER BY run_id, position", tuple(run_ids),
            ).fetchall()
        out: Dict[str, List[Dict[str, Any]]] = {rid: [] for rid in run_ids}
        for r in rows:
            out.setdefault(r["run_id"], []).append(dict(r))
        return out

    def list_by_run(self, run_id: str) -> List[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT * FROM stage_runs WHERE run_id=%s ORDER BY position", (run_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    def get(self, stage_id: str) -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute("SELECT * FROM stage_runs WHERE id=%s", (stage_id,)).fetchone()
        return dict(row) if row else None

    def names_for_application(self, application_id: str = "default") -> List[Dict[str, str]]:
        """Every stage name this application has ever run, with the newest display name.

        Used to materialise ledger columns: the header must not depend on the current page, so
        the "what exists" question is answered across all releases, not the 20 rows on screen.
        """
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "WITH ranked AS ("
                "  SELECT sr.name AS name, sr.display AS display,"
                "         ROW_NUMBER() OVER (PARTITION BY sr.name"
                "                            ORDER BY r.created_at DESC, sr.position ASC) rn"
                "  FROM stage_runs sr JOIN releases r ON r.run_id = sr.run_id"
                "  WHERE r.application_id = %s)"
                " SELECT name, display FROM ranked WHERE rn = 1 ORDER BY name",
                (application_id,)).fetchall()
        return [{"name": r["name"], "display": r["display"] or ""} for r in rows]


# ---------------------------------------------------------------- steps


class StepRepository:
    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    def create(self, step_id: str, run_id: str, stage_id: str, name: str, module: str,
               args: Dict[str, Any], position: int) -> str:
        """Create (or reuse) the step row; returns the step_id that is **actually in effect**.

        Never `INSERT OR REPLACE`: `step_runs` has `UNIQUE(stage_id, position)`, and REPLACE
        means "delete the conflicting row, then insert". When a rerun happens after the workflow
        changed, the position baked into the row id comes from the **current** workflow index, so
        the new row collides with another step's position and silently deletes that step's
        history even though it **did not take part in this rerun** (Phase-1 review issue 7).

        Match by identity, not position: look up the old row by `(stage_id, name)` and reuse its
        id (and position) when found, to avoid hitting the position unique constraint again;
        only refresh the display info. Callers must use the returned value instead of the id
        they built themselves, otherwise they write to a nonexistent row.
        """
        with self.pool.transaction() as conn:
            row = conn.execute(
                "SELECT id FROM step_runs WHERE stage_id=%s AND name=%s",
                (stage_id, name),
            ).fetchone()
            if row is not None and row["id"] != step_id:
                conn.execute(
                    "UPDATE step_runs SET module=%s, args_json=%s WHERE id=%s",
                    (module or "", _json(args or {}), row["id"]),
                )
                return row["id"]
            conn.execute(
                "INSERT INTO step_runs(id, run_id, stage_id, name, module,"
                " args_json, position, status, message, attempt)"
                " VALUES(%s,%s,%s,%s,%s,%s,%s,'pending','',1)"
                # Refresh the display info only. Resetting the result here would make every
                # `create()` call -- including the ones that merely ensure a row exists while
                # closing a stage -- overwrite a step that already succeeded. Rerun resets
                # explicitly through `reset()`.
                " ON CONFLICT(id) DO UPDATE SET module=excluded.module,"
                " args_json=excluded.args_json, position=excluded.position",
                (step_id, run_id, stage_id, name, module or "",
                 _json(args or {}), position),
            )
            return step_id

    def update(self, step_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
        """Apply `fields` and return the row **as stored**.

        `RETURNING *` is not cosmetic: the engine broadcasts the row to the UI after every
        status change, and re-reading it with `get()` doubled the statements per step (a
        20-step run cost ~40 extra SELECTs). One round trip, same data.
        """
        if not fields:
            return self.get(step_id)
        clause, values = _sets(fields, STEP_FIELDS)
        with self.pool.transaction() as conn:
            row = conn.execute(
                f"UPDATE step_runs SET {clause} WHERE id=%s RETURNING *",
                (*values, step_id),
            ).fetchone()
        return self._map(row) if row else None

    def reset(self, step_id: str) -> None:
        """Reset to pending: clear the outputs and terminal fields of the previous execution and
        set attempt back to 1.

        Used by rerun. Only "result" fields are touched; name / module / args_json / position /
        backend stay as they are — they are this execution's identity and a rerun must not
        rewrite them. `status='pending'` is already covered by the CHECK constraint on
        step_runs, so no migration is needed.
        """
        with self.pool.transaction() as conn:
            conn.execute(
                "UPDATE step_runs SET status='pending', attempt=1, rc=NULL, changed=NULL,"
                " started_at=NULL, finished_at=NULL, duration_ms=NULL,"
                " stdout='', stderr='', result_json=NULL, message='',"
                " gate_deadline='' WHERE id=%s",
                (step_id,),
            )

    def list_by_stage(self, stage_id: str) -> List[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT * FROM step_runs WHERE stage_id=%s ORDER BY position", (stage_id,)
            ).fetchall()
        return [self._map(r) for r in rows]

    def list_by_run(self, run_id: str) -> List[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT * FROM step_runs WHERE run_id=%s ORDER BY stage_id, position", (run_id,)
            ).fetchall()
        return [self._map(r) for r in rows]

    def progress_by_runs(self, run_ids: List[str]) -> Dict[str, Dict[str, int]]:
        """Bulk fetch step progress for several runs: total / done / manual.

        Used by list pages to draw the progress bar (done/total) and hint "waiting for manual
        trigger" (manual>0).
        """
        if not run_ids:
            return {}
        marks = ",".join(["%s"] * len(run_ids))
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT run_id,"
                " COUNT(*) AS total,"
                " SUM(CASE WHEN status IN ('success','failed','skipped','canceled')"
                " THEN 1 ELSE 0 END) AS done,"
                " SUM(CASE WHEN status IN ('manual','waiting') THEN 1 ELSE 0 END) AS manual,"
                " SUM(CASE WHEN status IN ('manual','waiting') THEN 1 ELSE 0 END) AS waiting"
                " FROM step_runs WHERE run_id IN (" + marks + ") GROUP BY run_id",
                tuple(run_ids),
            ).fetchall()
        return {
            r["run_id"]: {
                "total": int(r["total"] or 0),
                "done": int(r["done"] or 0),
                "manual": int(r["manual"] or 0),
                "waiting": int(r["waiting"] or 0),
            }
            for r in rows
        }

    def get(self, step_id: str) -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute("SELECT * FROM step_runs WHERE id=%s", (step_id,)).fetchone()
        return self._map(row) if row else None

    # ------------------------------------------------------------ approval gates

    def park(self, step_id: str, deadline: str = "") -> None:
        """Mark a step as waiting for a person and give up the execution lease.

        `manual` is the state the UI already renders as "waiting for manual trigger"; what
        changes in 2.14.0 is that no thread is sitting behind it any more.
        """
        with self.pool.transaction() as conn:
            conn.execute(
                "UPDATE step_runs SET status='waiting', gate_deadline=%s, owner='',"
                " lease_until='' WHERE id=%s", (deadline or "", step_id))

    def approve(self, step_id: str, by: str = "") -> bool:
        """Release a parked step: write who approved it and make it runnable again.

        `pending` is accepted as well as `manual`: a user may approve while the step row exists
        but the step has not reached its gate yet (submission is faster than the scheduler).
        The approval is persisted *before* the scheduler is woken -- the worker reads it the
        moment it is dispatched, so writing later would race with "approved but still parked".
        """
        with self.pool.transaction() as conn:
            cur = conn.execute(
                "UPDATE step_runs SET"
                # A parked step becomes runnable again; any other state only records the
                # approval. That matters right after a rerun: the caller may approve before
                # the reset has reached this step, and dropping the approval there would make
                # the gate silently ignore a click that was acknowledged as accepted.
                " status=CASE WHEN status IN ('manual','waiting') THEN 'pending' ELSE status END,"
                " approved_at=%s, approved_by=%s, gate_deadline='',"
                " message=CASE WHEN status IN ('manual','waiting') THEN '' ELSE message END"
                " WHERE id=%s AND status NOT IN ('success','failed','skipped','timed_out')",
                (_now(), by or "", step_id))
            return cur.rowcount > 0

    def expired_gates(self, limit: int = 50, run_id: str = "") -> List[Dict[str, Any]]:
        """Parked steps whose approval deadline has passed (all runs, or one run)."""
        sql = ("SELECT * FROM step_runs WHERE status IN ('manual','waiting') AND gate_deadline != ''"
               " AND gate_deadline < %s")
        params: List[Any] = [_now()]
        if run_id:
            sql += " AND run_id=%s"
            params.append(run_id)
        sql += " LIMIT %s"
        params.append(limit)
        with self.pool.acquire() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [self._map(r) for r in rows]

    def unpark_expired(self, step_id: str, message: str) -> bool:
        """Record an expired gate's timeout while keeping it `waiting`.

        A timeout is not a verdict on the release: the deadline is cleared (so the expiry scan
        stops matching this row) and the message records why, but the step stays `waiting` so
        the stage, run and release keep their waiting status and a late approval or input
        submission can still release it.
        """
        with self.pool.transaction() as conn:
            cur = conn.execute(
                "UPDATE step_runs SET status='waiting', message=%s, gate_deadline=''"
                " WHERE id=%s AND status IN ('manual','waiting')"
                " AND gate_deadline != '' AND gate_deadline < %s",
                (message, step_id, _now()))
            return cur.rowcount > 0

    def clear_approvals(self, run_id: str,
                        targets: Optional[List[Tuple[str, str]]] = None) -> None:
        """Drop approvals so a rerun has to pass its gates again.

        `targets` narrows it to the (stage, step) pairs that will actually rerun. An "only this
        step" rerun leaves its downstream alone, and their approvals are part of what is being
        left alone — wiping them would make a successful step look unapproved.
        """
        with self.pool.transaction() as conn:
            if targets is None:
                conn.execute(
                    "UPDATE step_runs SET approved_at='', approved_by='', gate_deadline=''"
                    " WHERE run_id=%s", (run_id,))
                return
            if not targets:
                return
            cond = " OR ".join(["(st.name=%s AND s.name=%s)"] * len(targets))
            params: List[Any] = [run_id] + [v for pair in targets for v in pair]
            conn.execute(
                "UPDATE step_runs s SET approved_at='', approved_by='', gate_deadline=''"
                " FROM stage_runs st WHERE st.id=s.stage_id AND s.run_id=%s"
                f" AND ({cond})", params)

    @staticmethod
    def _map(row: Dict[str, Any]) -> Dict[str, Any]:
        d = dict(row)
        d["args"] = _load(d.pop("args_json", None)) or {}
        d["result"] = _load(d.pop("result_json", None))
        return d
