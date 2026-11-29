"""`clearflight.report.json`: what a step wants to say about how it went.

The report is optional and purely informational. Nothing in this module may fail a build:
bad JSON, a wrong schema, an oversized file or a malformed field all degrade to "no report"
(or "that field is dropped") with a warning in the service log.

Shape (v1):

    {"schema": "clearflight.report/v1",
     "summary": "3/6 pods ready",
     "fields": [{"key": "replicas", "label": "Replicas", "value": "3/6",
                 "status": "amber", "format": "text"}]}

`status` is per field, not per step: a step that exits 0 can still have one red check, and
"which check" is exactly what the ledger's dots are for.

**Rows are written when the step finishes, not when the stage does.** A stage can hold an
approval gate for days; writing the light after its last step returned meant the build check
that finished on the first minute stayed invisible until the approval arrived -- and a restart
during the wait lost it for good. See `engine._finish_step_artifacts`.

**The text arrives in memory.** `ingest` never opens a file: the step's artifacts are
collected by the process that ran it, and that process reads the report then (see
`artifacts.collect(capture=...)`) and hands the content over on the record. This module used
to resolve `rel_path` under the run's artifacts dir and read it back, which works on one
machine and breaks the moment a second instance serves the API: that dir is node-local, so
the reader would be looking for a file on someone else's disk.
"""
from __future__ import annotations

import json
import posixpath
import re
from typing import Any, Dict, List, Optional, Sequence

from .core.logging import get_logger

_log = get_logger("clearflight.reports")

FILENAME = "clearflight.report.json"
SCHEMA = "clearflight.report/v1"

MAX_FILE_BYTES = 64 * 1024
MAX_FIELDS = 10
MAX_SUMMARY = 200
MAX_LABEL = 32
MAX_VALUE = 200

STATUSES = ("green", "amber", "red")
FORMATS = ("text", "code", "link")

KEY_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,31}$")


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _scalar(value: Any) -> Optional[str]:
    """string / number / bool -> str. Anything else (list, object, null) is not a value."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value
    return None


def parse(raw: str) -> Optional[Dict[str, Any]]:
    """Parse and validate the report. Returns None when the whole document must be ignored."""
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        _log.warning("stage report: not valid JSON, ignored")
        return None
    if not isinstance(data, dict):
        _log.warning("stage report: top level is not an object, ignored")
        return None
    if data.get("schema") != SCHEMA:
        _log.warning("stage report: schema is not %s, ignored", SCHEMA)
        return None

    summary = data.get("summary")
    summary = _clip(summary, MAX_SUMMARY) if isinstance(summary, str) else ""

    raw_fields = data.get("fields")
    if not isinstance(raw_fields, list):
        _log.warning("stage report: fields is not a list, ignored")
        return None
    if len(raw_fields) > MAX_FIELDS:
        _log.warning("stage report: %d fields, keeping the first %d",
                     len(raw_fields), MAX_FIELDS)
        raw_fields = raw_fields[:MAX_FIELDS]

    fields: List[Dict[str, str]] = []
    seen = set()
    for item in raw_fields:
        if not isinstance(item, dict):
            continue
        key = item.get("key")
        if not isinstance(key, str) or not KEY_RE.match(key):
            _log.warning("stage report: dropping a field with an invalid key: %r", key)
            continue
        if key in seen:
            _log.warning("stage report: duplicate key %s, keeping the first", key)
            continue
        value = _scalar(item.get("value"))
        if value is None:
            _log.warning("stage report: field %s has no scalar value, dropped", key)
            continue
        seen.add(key)
        label = item.get("label")
        label = _clip(label, MAX_LABEL) if isinstance(label, str) and label.strip() else key
        fmt = item.get("format")
        status = item.get("status")
        fields.append({
            "key": key,
            "label": label,
            "value": _clip(value, MAX_VALUE),
            "status": status if status in STATUSES else "",
            "format": fmt if fmt in FORMATS else "text",
        })

    if not fields:
        _log.warning("stage report: no usable field, ignored")
        return None
    return {"summary": summary, "fields": fields}


def _pick(saved: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The report artifact, if this stage produced one.

    Several matches (a glob collected the same file twice under different paths) resolve to the
    shortest path: the shallow one is the one the stage meant.
    """
    hits = [r for r in saved or []
            if posixpath.basename(str(r.get("name") or "").replace("\\", "/")) == FILENAME]
    if not hits:
        return None
    if len(hits) > 1:
        _log.warning("stage report: %d copies found, using the shortest path", len(hits))
    return min(hits, key=lambda r: len(str(r.get("rel_path") or "")))


def ingest(run_id: str, stage_id: str, step_id: str, saved: Sequence[Dict[str, Any]],
           repos: Any) -> Optional[Dict[str, Any]]:
    """Store the report captured while collecting this step's artifacts.

    `step_id` is `''` for a report declared on `stage.artifacts` ("the stage as a whole says
    this"); otherwise it is the step that produced it. Rows are written as soon as that step
    reaches a terminal state -- waiting for the whole stage would delay the light by however
    long the slowest step takes, which for an approval gate is days.

    A record without `captured` means the caller collected the artifacts without asking for
    the content. That is a wiring bug, not "the stage produced no report" -- but the outcome
    is the same (no lights), so it warns and moves on rather than raising into the build.
    """
    rec = _pick(saved)
    if rec is None:
        repos.step_reports.delete(run_id, stage_id, step_id)
        return None
    return ingest_captured(run_id, stage_id, step_id, rec.get("captured"), repos)


def ingest_captured(run_id: str, stage_id: str, step_id: str, cap: Any,
                    repos: Any) -> Optional[Dict[str, Any]]:
    """Validate and store an already-read report. `cap is None` means "nothing to store".

    Always deletes the row on every failure path: a rerun that no longer produces a report
    must not leave the previous light standing, or the ledger claims a check happened that
    did not.
    """
    if not isinstance(cap, dict):
        _log.warning("stage report: %s was collected without capture, ignored", FILENAME)
        repos.step_reports.delete(run_id, stage_id, step_id)
        return None
    if cap.get("too_large"):
        _log.warning("stage report: %s is larger than %d bytes, ignored",
                     FILENAME, MAX_FILE_BYTES)
        repos.step_reports.delete(run_id, stage_id, step_id)
        return None
    raw = cap.get("content")
    if not isinstance(raw, str):
        _log.warning("stage report: %s could not be read as UTF-8 text, ignored", FILENAME)
        repos.step_reports.delete(run_id, stage_id, step_id)
        return None

    report = parse(raw)
    if report is None:
        repos.step_reports.delete(run_id, stage_id, step_id)
        return None
    repos.step_reports.upsert(run_id, stage_id, step_id, report["summary"], report["fields"])
    return report
