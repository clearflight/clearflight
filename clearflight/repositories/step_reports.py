"""Step reports: one row per (run, stage, step); a stage's lights are the merge of its rows.

The report used to be one row per stage, written after the last step returned. That made the
light depend on the slowest step: an approval gate held for two days meant two days with no
light, even though the build check that produced the report had finished on the first
minute. Rows are now written the moment the step that produced them reaches a terminal state.

`step_id=''` is not a step: it is a report declared on `stage.artifacts` instead of on a
specific step, i.e. "the stage as a whole says this". It is ordered last when merging, so a
stage-level statement wins over what an individual step said about the same key.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from ..core.db import ConnectionPool


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


#: Steps in declaration order, the stage-level row last. `COALESCE` because a row may outlive
#: its step_runs row (deleted step) and a NULL position would sort unpredictably.
_SELECT = """
SELECT r.run_id, r.stage_id, r.step_id, r.summary, r.fields_json
  FROM step_reports r
  LEFT JOIN step_runs s ON s.id = r.step_id
 WHERE {where}
 ORDER BY r.run_id, r.stage_id,
          CASE WHEN r.step_id = '' THEN 1 ELSE 0 END,
          COALESCE(s.position, 0)
"""


class StepReportRepository:
    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    # ------------------------------------------------------------ writes

    def upsert(self, run_id: str, stage_id: str, step_id: str, summary: str,
               fields: List[Dict[str, Any]]) -> None:
        """Replace this row whole: a field dropped from the JSON disappears from the lights."""
        with self.pool.transaction() as conn:
            conn.execute(
                "INSERT INTO step_reports(run_id, stage_id, step_id, summary, fields_json,"
                " updated_at) VALUES(%s,%s,%s,%s,%s,%s)"
                " ON CONFLICT(run_id, stage_id, step_id) DO UPDATE SET"
                "  summary=excluded.summary, fields_json=excluded.fields_json,"
                "  updated_at=excluded.updated_at",
                (run_id, stage_id, step_id or "", summary or "",
                 json.dumps(fields or [], ensure_ascii=False), _now()),
            )

    def delete(self, run_id: str, stage_id: str, step_id: str) -> int:
        """Drop one row. Called when a rerun of that step no longer produces a report: a stale
        green light is worse than no light, because it claims something was checked."""
        with self.pool.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM step_reports WHERE run_id=%s AND stage_id=%s AND step_id=%s",
                (run_id, stage_id, step_id or ""))
            return cur.rowcount or 0

    def delete_stage(self, run_id: str, stage_id: str) -> int:
        """Drop every row of a stage (used before a stage-level rerun resets its steps)."""
        with self.pool.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM step_reports WHERE run_id=%s AND stage_id=%s", (run_id, stage_id))
            return cur.rowcount or 0

    # ------------------------------------------------------------ reads

    def list_by_run(self, run_id: str) -> Dict[str, Dict[str, Any]]:
        with self.pool.acquire() as conn:
            rows = conn.execute(_SELECT.format(where="r.run_id = %s"), (run_id,)).fetchall()
        return _merge(rows)

    def list_by_runs(self, run_ids: Iterable[str]) -> Dict[str, Dict[str, Dict[str, Any]]]:
        """Bulk fetch for the ledger: one query per page, never per row."""
        ids = [r for r in run_ids if r]
        if not ids:
            return {}
        marks = ",".join(["%s"] * len(ids))
        with self.pool.acquire() as conn:
            rows = conn.execute(
                _SELECT.format(where="r.run_id IN (" + marks + ")"), tuple(ids)).fetchall()
        grouped: Dict[str, List[Any]] = {}
        for row in rows:
            grouped.setdefault(row["run_id"], []).append(row)
        # every requested id gets an entry: the caller zips the result with the page of runs
        return {rid: _merge(grouped.get(rid) or []) for rid in ids}


def _merge(rows: List[Any]) -> Dict[str, Dict[str, Any]]:
    """Rows (already ordered) -> {stage_id: {summary, fields}}.

    Fields keep the position they first appeared at, so the ledger's dots stay column-aligned
    across runs; a later step that re-states the same key replaces the value in place. That is
    the whole point of ordering by step: "the dot in column 3 is the image" must not depend on
    which step happened to report last.
    """
    out: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        stage = out.setdefault(row["stage_id"], {"summary": "", "fields": []})
        for field in _decode_fields(row["fields_json"]):
            key = field.get("key")
            for i, seen in enumerate(stage["fields"]):
                if seen.get("key") == key:
                    stage["fields"][i] = field
                    break
            else:
                stage["fields"].append(field)
        if row["summary"]:
            stage["summary"] = row["summary"]
    return {k: v for k, v in out.items() if v["fields"]}


def _decode_fields(raw: Any) -> List[Dict[str, Any]]:
    try:
        fields = json.loads(raw or "[]")
    except (ValueError, TypeError):
        return []
    return fields if isinstance(fields, list) else []


#: A dot is 8px wide and the ledger shows ten of them; the native tooltip is the only place a
#: reader can learn what a dot means without leaving the page. 200 chars (MAX_VALUE) would make
#: a tooltip that runs off screen, so clamp it here -- the full value is still in the detail page.
LIGHT_VALUE = 60


def _one_line(text: str) -> str:
    """HTML title is a single line: a newline in the report value would truncate the tooltip
    at a random word, so collapse all whitespace first."""
    text = " ".join(str(text).split())
    return text if len(text) <= LIGHT_VALUE else text[:LIGHT_VALUE - 1].rstrip() + "…"


def lights_of(report: Optional[Dict[str, Any]]) -> Optional[List[Dict[str, str]]]:
    """The list-page projection: label + status + a clipped value, in declared order.

    Fields without a verdict are kept (with an empty status) so the dots stay aligned column
    by column -- "the third dot is always the image" is worth more than "only draw what has a
    colour".

    `value` is carried only for the tooltip. It is clamped to 60 chars, so a page of ten rows
    costs a few KB, not the full report; the detail page remains the place to read the whole
    thing.
    """
    if not report:
        return None
    fields = report.get("fields") or []
    if not isinstance(fields, list) or not fields:
        return None
    out = []
    for f in fields:
        if not isinstance(f, dict):
            continue
        out.append({
            "key": str(f.get("key") or ""),
            "label": str(f.get("label") or f.get("key") or ""),
            "status": str(f.get("status") or ""),
            "value": _one_line(f.get("value") or ""),
        })
    return out or None
