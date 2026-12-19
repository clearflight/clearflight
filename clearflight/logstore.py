"""Run logs: persisted in PostgreSQL (`run_logs`), one JSON record per row.

- Single write point: all run logs go through `append()` / `append_many()`, so identical
  content is not written twice
- Shared across instances: the database is the source of truth, so `/logs`, downloads and
  retention work no matter which instance executed the run
- Legacy fallback: records written before migration m0014 live in `run_dir/log.jsonl`; when a
  run has no database rows, reads fall back to that file, and if the database is unavailable
  writes degrade to the old local file so a failing log sink never takes down a step
"""
from __future__ import annotations

import json
import logging
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set

from .core.config import Settings, get_settings
from .core.text import strip_nul
from . import redact

_log = logging.getLogger("clearflight.logstore")

_lock = threading.Lock()
_fallback_warned: Set[str] = set()
_fallback_lock = threading.Lock()
ANSI_CLEAN = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def log_path(run_id: str, settings: Optional[Settings] = None) -> Path:
    """Legacy per-run JSONL location (read fallback and local degradation target)."""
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


def _write_file(run_id: str, recs: List[Dict[str, Any]], settings: Settings) -> None:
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


def _resolve_repos(repos: Any):
    """Return the repository aggregate to use, or None when PostgreSQL is not initialized.

    `repos` is threaded through by callers that own an explicit aggregate (the engine / test
    repositories). Without it we only use the already-bootstrapped global pool: logstore must
    never trigger a database bootstrap as a side effect (it is called from tests/CLI paths
    that intentionally run without the global store).
    """
    if repos is not None:
        return repos
    try:
        from .repositories import get_pool, get_repositories

        if get_pool() is None:
            return None
        return get_repositories()
    except Exception:
        return None


def _warn_fallback_once(run_id: str, exc: Exception) -> None:
    with _fallback_lock:
        if run_id in _fallback_warned:
            return
        _fallback_warned.add(run_id)
    _log.warning("Run log persistence to PostgreSQL failed for %s (%s); "
                 "falling back to local log file for this run", run_id, exc)


def append(run_id: str, level: str, message: str, *, _repos: Any = None,
           _settings: Optional[Settings] = None, **fields: Any) -> Dict[str, Any]:
    """Write one log record and return it (so it can be pushed to SSE as well)."""
    return append_many(run_id, [(level, str(message), fields)],
                       _repos=_repos, _settings=_settings)[0]


def append_many(run_id: str, entries: Iterable[tuple], *, _repos: Any = None,
                _settings: Optional[Settings] = None) -> List[Dict[str, Any]]:
    """Persist a batch. entries: [(level, message, fields), ...]"""
    items = list(entries)
    if not items:
        return []
    settings = _settings or get_settings()
    now = datetime.now(timezone.utc).isoformat()
    recs: List[Dict[str, Any]] = []
    for level, message, fields in items:
        # Strip ANSI before credential redaction: this is the only persist exit for run logs,
        # append()/append_lines() all delegate here, and SSE pushes these return values
        msg = strip_nul(redact.mask_text(run_id, ANSI_CLEAN.sub("", str(message))))
        rec = {"ts": now, "level": level, "message": msg}
        rec.update(fields or {})
        recs.append(rec)
    repo = _resolve_repos(_repos)
    if repo is not None:
        try:
            repo.logs.append_many(run_id, recs)
            return recs
        except Exception as exc:      # noqa: BLE001 - a failed log write must not fail a step
            _warn_fallback_once(run_id, exc)
    try:
        _write_file(run_id, recs, settings)
    except OSError as exc:            # noqa: BLE001
        _log.warning("Failed to write run log for %s: %s", run_id, exc)
    return recs


def append_lines(run_id: str, text: str, level: str = "info",
                 *, _repos: Any = None, _settings: Optional[Settings] = None,
                 **fields: Any) -> List[Dict[str, Any]]:
    """Split multi-line output into several log records (keeping the line structure for the UI)."""
    lines = str(text).splitlines() or [""]
    return append_many(run_id, [(level, ln, fields) for ln in lines],
                       _repos=_repos, _settings=_settings)


def _iter_files(path: Path, settings: Settings):
    yield path
    for i in range(1, max(settings.run_log_rotate_count, 1) + 1):
        p = path.with_suffix(path.suffix + f".{i}")
        if p.exists():
            yield p


def _read_file_all(run_id: str, settings: Settings, limit: Optional[int] = None,
                   stage: Optional[str] = None, step: Optional[str] = None,
                   level: Optional[str] = None) -> List[Dict[str, Any]]:
    """Legacy reader for `run_dir/log.jsonl` (runs written before m0014)."""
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


def read_all(run_id: str, limit: Optional[int] = None,
             stage: Optional[str] = None, step: Optional[str] = None,
             level: Optional[str] = None, *, repos: Any = None,
             settings: Optional[Settings] = None) -> List[Dict[str, Any]]:
    repo = _resolve_repos(repos)
    if repo is not None:
        try:
            records = repo.logs.read(run_id, limit=limit, stage=stage, step=step, level=level)
            if records:
                return records
            if repo.logs.has_any(run_id):
                return []
        except Exception as exc:      # noqa: BLE001 - degrade to the legacy file
            _log.debug("Reading run logs from PostgreSQL failed for %s: %s", run_id, exc)
    # No database rows (or database unavailable): legacy local jsonl for pre-m0014 runs
    return _read_file_all(run_id, settings or get_settings(), limit, stage, step, level)


def iter_records(run_id: str, *, repos: Any = None,
                 settings: Optional[Settings] = None) -> Iterable[Dict[str, Any]]:
    yield from read_all(run_id, repos=repos, settings=settings)


def purge(run_id: str, *, repos: Any = None, settings: Optional[Settings] = None) -> None:
    repo = _resolve_repos(repos)
    if repo is not None:
        try:
            repo.logs.purge(run_id)
        except Exception as exc:      # noqa: BLE001 - cleanup is best effort
            _log.debug("Purging run logs from PostgreSQL failed for %s: %s", run_id, exc)
    settings = settings or get_settings()
    for fp in _iter_files(log_path(run_id, settings), settings):
        try:
            fp.unlink()
        except OSError:
            pass
    with _fallback_lock:
        _fallback_warned.discard(run_id)
