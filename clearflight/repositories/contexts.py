"""Run context repository: read/write of the run_contexts table.

The context of one run (run) consists of three kinds of rows:
- scope='var': workflow vars / params / built-in env variables, written once when the run starts
- scope='step': results registered after each step finishes (including failed/skipped/canceled
  terminal states)
- scope='input': values submitted by users on manual approval gate steps, rows isolated by
  (stage, step)

Two read views:
- flat(): flat dict, the highest seq wins for duplicate keys — backs `{{ ver }}` in templates
- tree(): nested dict {vars, env, stages, steps} — backs `ctx.vars.*` / `ctx.stages.*`

Input isolation and references:
- The storage slot is UNIQUE(run_id, scope, stage, step, key) — only the same run, stage, step
  and key overwrite each other, so same-named fields in different steps never collide and need
  no extra namespace prefix.
- `inputs_view(run_id)` returns them keyed both as {step: {...}} and {'<stage>/<step>': {...}},
  backing `{{ inputs.<step>.<key> }}` and `{{ inputs['<stage>/<step>'].<key> }}` in templates.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..core.constants import BUILTIN_KEYS  # noqa: F401  (re-exported for engine / services)
from ..core.db import ConnectionPool

CONTEXT_FIELDS = {
    "scope", "key", "stage", "step", "status", "seq", "value_json", "updated_at",
}

SCOPE_VAR = "var"
SCOPE_STEP = "step"
SCOPE_INPUT = "input"

#: "Run metadata" keys injected by the engine. These go to `ctx.env`; other vars go to `ctx.vars`.
#:
#: The list itself lives in `core.constants` because the schema needs it too (a step writing one
#: of these names is rejected at load time) and importing it from here would be a cycle. Imported
#: at the top and re-exported so the engine and services keep one import site.

SCOPES = (SCOPE_VAR, SCOPE_STEP, SCOPE_INPUT)


def input_slot(stage: str, step: str) -> str:
    """Name of the fully qualified key in the `inputs` view: '<stage>/<step>'.

    `/` is used instead of `.` — `<stage>/<step>` needs the subscript form `inputs['a/b']` in
    Jinja, while `inputs.a.b` would first read `inputs.a` by attribute and break right there,
    leaving no room for ambiguity.
    """
    return f"{stage}/{step}" if stage else step


class ContextError(Exception):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return "null"


class ContextRepository:
    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    # ------------------------------------------------------------ writes

    def init(self, run_id: str, entries: Dict[str, Any], seq0: int = 0) -> None:
        """Write the initial variables (scope='var'), idempotent upsert.

        The keys of entries are the context keys; values must already be **redacted** (the
        caller is responsible for redaction). seq0 is allocated centrally by the caller (the
        engine) — var and step share one seq space, and flat() picks the highest seq to decide
        "who overrides whom", so the two sides must never each start from 0.
        """
        if not entries:
            return
        self.upsert_many(run_id, SCOPE_VAR, "", "", "", seq0, entries)

    def upsert(self, run_id: str, scope: str, stage: str, step: str, status: str,
               seq: int, key: str, value: Any) -> None:
        if scope not in SCOPES:
            raise ContextError(f"Unknown scope: {scope}")
        now = _now()
        with self.pool.transaction() as conn:
            conn.execute(
                "INSERT INTO run_contexts"
                "(id, run_id, scope, key, stage, step, status, seq, value_json, updated_at)"
                " VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                " ON CONFLICT(run_id, scope, stage, step, key) DO UPDATE SET"
                " status=excluded.status, seq=excluded.seq,"
                " value_json=excluded.value_json, updated_at=excluded.updated_at",
                (uuid.uuid4().hex[:16], run_id, scope, key, stage or "", step or "",
                 status or "", seq, _json(value), now),
            )

    def upsert_many(self, run_id: str, scope: str, stage: str, step: str, status: str,
                    seq0: int, entries: Dict[str, Any]) -> int:
        """Bulk write, allocating consecutive seq values in entries order; returns the row count."""
        if not entries:
            return 0
        if scope not in SCOPES:
            raise ContextError(f"Unknown scope: {scope}")
        now = _now()
        rows = [
            (uuid.uuid4().hex[:16], run_id, scope, key, stage or "", step or "",
             status or "", seq0 + i, _json(value), now)
            for i, (key, value) in enumerate(entries.items())
        ]
        with self.pool.transaction() as conn:
            conn.executemany(
                "INSERT INTO run_contexts"
                "(id, run_id, scope, key, stage, step, status, seq, value_json, updated_at)"
                " VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                " ON CONFLICT(run_id, scope, stage, step, key) DO UPDATE SET"
                " status=excluded.status, seq=excluded.seq,"
                " value_json=excluded.value_json, updated_at=excluded.updated_at",
                rows,
            )
        return len(rows)

    def max_seq(self, run_id: str) -> int:
        """Highest seq already used by this run (-1 when there is no context row yet).

        Used to seed sequence numbers on rerun: new rows must start at MAX(seq)+1, otherwise
        flat() keeps returning the old values.
        """
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT MAX(seq) m FROM run_contexts WHERE run_id=%s", (run_id,)).fetchone()
        value = row["m"] if row else None
        return int(value) if value is not None else -1

    def delete_by_run(self, run_id: str) -> int:
        with self.pool.transaction() as conn:
            cur = conn.execute("DELETE FROM run_contexts WHERE run_id=%s", (run_id,))
        return cur.rowcount or 0

    # ------------------------------------------------------------ inputs

    def save_inputs(self, run_id: str, stage: str, step: str,
                    values: Dict[str, Any], seq0: int) -> int:
        """Store the values a user submitted for one step (scope='input'). Returns the row count.

        Isolation relies on the unique slot `(run_id, scope, stage, step, key)` — same-named keys
        in different stages/steps land on different rows and never overwrite each other.
        Resubmitting the same step updates in place (seq grows, flat() sees the latest value),
        matching the intuition that "resubmitting changes the value".
        """
        if not stage or not step:
            raise ContextError(
                "Storing inputs requires both stage and step (isolation slot cannot be empty)")
        return self.upsert_many(run_id, SCOPE_INPUT, stage, step, "success", seq0, values)

    def inputs_by_step(self, run_id: str, stage: str, step: str) -> Dict[str, Any]:
        """Read the input values of a single step (the highest seq wins over overridden rows)."""
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT key, value_json FROM run_contexts c"
                " WHERE run_id=%s AND scope=%s AND stage=%s AND step=%s AND seq=("
                "   SELECT MAX(seq) FROM run_contexts"
                "   WHERE run_id=c.run_id AND scope=c.scope AND stage=c.stage"
                "     AND step=c.step AND key=c.key)"
                " ORDER BY seq ASC",
                (run_id, SCOPE_INPUT, stage or "", step or ""),
            ).fetchall()
        return {r["key"]: self._load(r["value_json"]) for r in rows}

    def inputs_view(self, run_id: str) -> Dict[str, Any]:
        """Reference view of all input values: {step: {...}, '<stage>/<step>': {...}}.

        Two keys so both reference styles resolve:
        - `{{ inputs.<step>.<key> }}` (when the step name is unique, checked by the engine
          before resolving)
        - `{{ inputs['<stage>/<step>'].<key> }}` (fully qualified form for duplicate step names)
        With duplicate step names the short key would point at the last one, so the engine only
        puts the short key into this view when the step name is unique — both are returned here
        and the caller decides what to expose.
        """
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT * FROM run_contexts WHERE run_id=%s AND scope=%s ORDER BY seq ASC",
                (run_id, SCOPE_INPUT),
            ).fetchall()
        merged: Dict[Any, Dict[str, Any]] = {}
        for r in rows:
            row = self._map(r)
            merged[row["stage"], row["step"], row["key"]] = (row["seq"], row["value"])
        out: Dict[str, Any] = {}
        for (stage, step, key), (_seq, value) in merged.items():
            out.setdefault(step, {})[key] = value
            out.setdefault(input_slot(stage, step), {})[key] = value
        return out

    def delete_inputs(self, run_id: str, stage: str = "", step: str = "") -> int:
        """Delete input rows. With stage/step only that step's rows are deleted, otherwise all
        inputs of the run."""
        sql = "DELETE FROM run_contexts WHERE run_id=%s AND scope=%s"
        args: List[Any] = [run_id, SCOPE_INPUT]
        if stage:
            sql += " AND stage=%s"
            args.append(stage)
        if step:
            sql += " AND step=%s"
            args.append(step)
        with self.pool.transaction() as conn:
            cur = conn.execute(sql, args)
        return cur.rowcount or 0

    # ------------------------------------------------------------ reads

    def list_by_run(self, run_id: str, scope: str = "", stage: str = "", key: str = "",
                    limit: int = 200, offset: int = 0) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM run_contexts WHERE run_id=%s"
        args: List[Any] = [run_id]
        if scope:
            sql += " AND scope=%s"
            args.append(scope)
        if stage:
            sql += " AND stage=%s"
            args.append(stage)
        if key:
            sql += " AND key=%s"
            args.append(key)
        sql += " ORDER BY seq ASC, id ASC LIMIT %s OFFSET %s"
        args += [max(1, int(limit)), max(0, int(offset))]
        with self.pool.acquire() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [self._map(r) for r in rows]

    def get(self, run_id: str, key: str, stage: str = "", step: str = "",
            scope: str = "") -> Optional[Dict[str, Any]]:
        """Read one key. With stage/step it is located exactly, otherwise the highest seq wins."""
        sql = "SELECT * FROM run_contexts WHERE run_id=%s AND key=%s"
        args: List[Any] = [run_id, key]
        if scope:
            sql += " AND scope=%s"
            args.append(scope)
        if stage:
            sql += " AND stage=%s"
            args.append(stage)
        if step:
            sql += " AND step=%s"
            args.append(step)
        sql += " ORDER BY seq DESC LIMIT 1"
        with self.pool.acquire() as conn:
            row = conn.execute(sql, args).fetchone()
        return self._map(row) if row else None

    def flat(self, run_id: str) -> Dict[str, Any]:
        """Flat view: the highest seq wins for duplicate keys — backs `{{ ver }}` in templates.

        Rows with scope != 'input' only: input values must be referenced through the
        `{{ inputs.* }}` namespace, otherwise a global shorthand like `{{ version }}` could be
        hijacked by some step's form field (different steps may all have key=version, and a flat
        view cannot express "which step's").
        """
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT key, value_json FROM run_contexts c"
                " WHERE run_id=%s AND scope != %s AND seq=("
                "  SELECT MAX(seq) FROM run_contexts"
                "  WHERE run_id=c.run_id AND key=c.key AND scope != %s)",
                (run_id, SCOPE_INPUT, SCOPE_INPUT),
            ).fetchall()
        out: Dict[str, Any] = {}
        for r in rows:
            out[r["key"]] = self._load(r["value_json"])
        return out

    def tree(self, run_id: str) -> Dict[str, Any]:
        """Nested view: {vars, run, env, stages, steps, inputs} — backs `ctx.*`.

        The vars/run split is decided by `BUILTIN_KEYS`: run metadata injected by the engine
        (run_id / workflow / component / application_id / various dirs / now) goes to `run`,
        everything else (workflow vars and launch params) goes to `vars`.

        `run` is the name to use; `env` is the same mapping under its old name, kept as an
        alias since 2.16.0 so existing workflows keep working. They are two separate
        dicts holding the same values — writing to one is not a supported thing to do anyway,
        since this view is read-only.

        `vars` / `run` are the **inputs frozen at run start** (scope=var rows) and do not follow
        step registrations — step output always goes to `steps` / `stages`. This is deliberate
        (review #13): `ctx.vars` means "how this run was launched", not "what variables exist
        now". For flat values produced by steps use `flat()` or `ctx.steps.*`.

        `inputs` is the namespace of user-submitted values, with step names and '<stage>/<step>'
        as sub-keys, backing `{{ inputs.<step>.<key> }}` and
        `{{ inputs['<stage>/<step>'].<key> }}`.
        """
        tree: Dict[str, Any] = {"vars": {}, "run": {}, "env": {}, "stages": {}, "steps": {},
                                "artifacts": {}, "inputs": {}}
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT * FROM run_contexts WHERE run_id=%s AND scope != %s"
                " ORDER BY seq ASC", (run_id, SCOPE_INPUT)
            ).fetchall()
        for r in rows:
            row = self._map(r)
            value = row["value"]
            if row["scope"] == SCOPE_VAR:
                bucket = "run" if row["key"] in BUILTIN_KEYS else "vars"
                tree[bucket][row["key"]] = value
                continue
            stage, step = row["stage"], row["step"]
            if stage and step:
                # The row whose key == step is the full status object, placed directly as
                # ctx.stages.<stage>.<step> (wrapping it again would break
                # `ctx.stages.build.bump.status`)
                if row["key"] == step:
                    tree["stages"].setdefault(stage, {})[step] = value
                    tree["steps"][step] = value
                else:
                    # register name / ansible_facts key: alias under steps, and also placed under
                    # stages — otherwise the same-named key is lost in the nested view
                    tree["steps"][row["key"]] = value
                    tree["stages"].setdefault(stage, {})[row["key"]] = value
            elif step:
                tree["steps"][row["key"]] = value
            else:
                tree["steps"][row["key"]] = value
        tree["env"] = dict(tree["run"])
        tree["artifacts"] = self.artifact_view(run_id)
        tree["inputs"] = self.inputs_view(run_id)
        return tree

    def artifact_view(self, run_id: str) -> Dict[str, Dict[str, List[str]]]:
        """`{stage: {label: [relative path, ...]}}` for the artifacts that were named.

        Backs `{{ artifacts.<stage>.<label> }}` / `ctx.artifacts.*`. Unnamed artifacts (a bare
        glob in `artifacts:`) are not listed: they have no handle to reference them by, and
        giving each one a generated name would make the view depend on match order.
        """
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT a.label, a.name, s.name AS stage_name FROM artifacts a"
                " LEFT JOIN stage_runs s ON s.id = a.stage_id"
                " WHERE a.run_id=%s AND a.label <> ''"
                " ORDER BY a.created_at ASC, a.rel_path ASC", (run_id,)
            ).fetchall()
        out: Dict[str, Dict[str, List[str]]] = {}
        for r in rows:
            row = self._map(r) if hasattr(r, "keys") else dict(r)
            stage = row.get("stage_name") or ""
            if not stage:
                continue
            out.setdefault(stage, {}).setdefault(row["label"], []).append(row["name"])
        return out

    def keys(self, run_id: str, limit: int = 50) -> List[str]:
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT key FROM run_contexts WHERE run_id=%s GROUP BY key ORDER BY MAX(seq) ASC"
                " LIMIT %s", (run_id, max(1, int(limit))),
            ).fetchall()
        return [r["key"] for r in rows]

    def count(self, run_id: str) -> int:
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT COUNT(*) n FROM run_contexts WHERE run_id=%s", (run_id,)).fetchone()
        return int(row["n"]) if row else 0

    # ------------------------------------------------------------ internals

    @staticmethod
    def _load(raw: Optional[str]) -> Any:
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return None

    def _map(self, row: Any) -> Dict[str, Any]:
        d = dict(row)
        d["value"] = self._load(d.pop("value_json", None))
        return d
