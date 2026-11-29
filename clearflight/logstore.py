"""Run logs: one JSONL file per run, append-only with rotation and on-demand tail reads.

- Single write point: all run logs go through `append()`, so identical content is not written twice
- Rotation: past run_log_rotate_bytes the current file is renamed to .1/.2…, keeping at most N copies
- Batch writes: append_many locks once and opens once, so parallel steps do not fight over the lock
"""
from __future__ import annotations

import json
import logging
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from .core.config import Settings, get_settings
from .core.text import strip_nul
from . import redact

_log = logging.getLogger("clearflight.logstore")

_lock = threading.Lock()
ANSI_CLEAN = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def log_path(run_id: str, settings: Optional[Settings] = None) -> Path:
    s = settings or get_settings()
    p = s.run_dir(run_id) / "log.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _rotate(path: Path, settings: Settings) -> None:
    max_bytes = max(settings.run_log_rotate_bytes, 64 * 1024)
    keep = max(settings.run_log_rotate_count, 1)
    try:
        if not path.exists() or path.stat().st_size < max_bytes:
            return
    except OSError:
        return
    for i in range(keep, 0, -1):
        src = path.with_suffix(path.suffix + f".{i}")
        if i == keep:
            try:
                src.unlink()
            except OSError:
                pass
            continue
        dst = path.with_suffix(path.suffix + f".{i + 1}")
        if src.exists():
            try:
                src.rename(dst)
            except OSError:
                pass
    try:
        path.rename(path.with_suffix(path.suffix + ".1"))
    except OSError:
        pass


def append(run_id: str, level: str, message: str, **fields: Any) -> Dict[str, Any]:
    """Write one log record and return it (so it can be pushed to SSE as well)."""
    return append_many(run_id, [(level, str(message), fields)])[0]


def append_many(run_id: str, entries: Iterable[tuple]) -> List[Dict[str, Any]]:
    """Batch write under a single lock. entries: [(level, message, fields), ...]"""
    items = list(entries)
    if not items:
        return []
    settings = get_settings()
    now = datetime.now(timezone.utc).isoformat()
    recs: List[Dict[str, Any]] = []
    for level, message, fields in items:
        # Strip ANSI before credential redaction: this is the only persist exit for run logs,
        # append()/append_lines() all delegate here, and SSE pushes these return values
        msg = strip_nul(redact.mask_text(run_id, ANSI_CLEAN.sub("", str(message))))
        rec = {"ts": now, "level": level, "message": msg}
        rec.update(fields or {})
        recs.append(rec)
    path = log_path(run_id, settings)
    with _lock:
        try:
            _rotate(path, settings)
        except Exception as exc:
            # A failed rotation does not break this write, but the file will keep growing — leave a trace
            _log.warning("Log rotation failed %s: %r", path, exc)
        with path.open("a", encoding="utf-8") as fh:
            for rec in recs:
                fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    return recs


def append_lines(run_id: str, text: str, level: str = "info", **fields: Any) -> List[Dict[str, Any]]:
    """Split multi-line output into several log records (keeping the line structure for the UI)."""
    lines = str(text).splitlines() or [""]
    return append_many(run_id, [(level, ln, fields) for ln in lines])


def _iter_files(path: Path, settings: Settings):
    yield path
    for i in range(1, max(settings.run_log_rotate_count, 1) + 1):
        p = path.with_suffix(path.suffix + f".{i}")
        if p.exists():
            yield p


def read_all(run_id: str, limit: Optional[int] = None,
             stage: Optional[str] = None, step: Optional[str] = None,
             level: Optional[str] = None) -> List[Dict[str, Any]]:
    settings = get_settings()
    path = log_path(run_id, settings)
    files = [p for p in _iter_files(path, settings) if p.exists()]
    if not files:
        return []
    records: List[Dict[str, Any]] = []
    for fp in files:  # Current file first, history after; sorted by time at the end
        try:
            with fp.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if stage and rec.get("stage") != stage:
                        continue
                    if step and rec.get("step") != step:
                        continue
                    if level and rec.get("level") != level:
                        continue
                    records.append(rec)
        except OSError:
            continue
    records.sort(key=lambda r: r.get("ts", ""))
    return records[-limit:] if limit else records


def iter_records(run_id: str) -> Iterable[Dict[str, Any]]:
    yield from read_all(run_id)


def purge(run_id: str) -> None:
    settings = get_settings()
    for fp in _iter_files(log_path(run_id, settings), settings):
        try:
            fp.unlink()
        except OSError:
            pass
