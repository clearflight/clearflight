"""Runtime redaction: collect credential plaintext per run and replace values at every persist exit.

Why a module-level "run_id -> value list" registry instead of contextvars or a field on ExecContext:
- logstore.append() is the only log persist point and is called from dozens of places
  with only run_id in reach; one registry covers it with no signature change (SSE pushes
  append()'s return value, so a single change covers everything)
- Parallel steps run in a ThreadPoolExecutor, where contextvars propagation is unreliable

Why value replacement only, rather than key-name regexes (password: xxx and the like):
- Key names both miss real secrets (base64, chunked output, echoed into unrelated fields)
  and raise false positives on normal output
- What value replacement misses is "output was transformed" — an accepted residual risk (see README)

Lifecycle: register when a run starts, clear in _safe_run's finally block.
"""
from __future__ import annotations

import copy
import logging
import threading
from typing import Any, Dict, Iterable, List

MASK = "********"

# Values that are too short are not masked: starring "root" / "123456" / "true" only makes
# logs harder to read, and such values are not worth the collateral damage
MIN_LEN = 8
MAX_VALUES_PER_RUN = 200
#: Must stay well above execution.queue_max (default 64) so a full queue can never evict the
#: redaction table of a run that is still executing or still waiting.
MAX_RUNS = 256

#: Shown in place of any persisted text once a run registered more secret values than can be
#: masked. Fail-closed: leaking is not an option, so the output is withheld instead.
OVERFLOW_SENTINEL = "[redacted: too many secrets to mask safely]"

_log = logging.getLogger("clearflight.redact")

_lock = threading.Lock()
_REG: Dict[str, List[str]] = {}
_overflow: set = set()


def register(run_id: str, values: Iterable[Any], *, force: bool = False) -> None:
    """Register a batch of values to mask. Empty / duplicate values are skipped.

    - force=False (default): values shorter than MIN_LEN are skipped too, so generic
      short strings like "root"/"true" are not starred by mistake.
    - force=True: the source is known to be an explicit secret field, so register
      unconditionally — short tokens / PINs / OTPs must be masked or they reach the
      logs and results in plaintext.
    """
    if not run_id:
        return
    add: List[str] = []
    for v in values or ():
        if v is None:
            continue
        s = v if isinstance(v, str) else str(v)
        if not s:
            continue
        if not force and len(s) < MIN_LEN:
            continue
        if s not in add:
            add.append(s)
    if not add:
        return
    with _lock:
        bucket = _REG.setdefault(run_id, [])
        for s in add:
            if s not in bucket:
                bucket.append(s)
        if len(bucket) > MAX_VALUES_PER_RUN:
            del bucket[MAX_VALUES_PER_RUN:]
            _overflow.add(run_id)
            _log.error(
                "run %s registered %d secret values, masking only the first %d; "
                "its output will be withheld", run_id, len(bucket), MAX_VALUES_PER_RUN)
        # Also evict the oldest run so a long-running service does not accumulate entries
        while len(_REG) > MAX_RUNS:
            evicted = next(iter(_REG))
            _REG.pop(evicted, None)
            _overflow.discard(evicted)
            _log.error("redaction table evicted run %s (max %d runs)", evicted, MAX_RUNS)


def clear(run_id: str) -> None:
    with _lock:
        _REG.pop(run_id, None)
        _overflow.discard(run_id)


def values_of(run_id: str) -> List[str]:
    with _lock:
        return list(_REG.get(run_id, ()))


def has(run_id: str) -> bool:
    with _lock:
        return run_id in _REG


def mask_text(run_id: str, text: Any) -> Any:
    """Replace sensitive values in text with MASK. Returns the input untouched when nothing is registered."""
    if not run_id or not isinstance(text, str) or not text:
        return text
    with _lock:
        overflowed = run_id in _overflow
        bucket = _REG.get(run_id)
    if overflowed:
        # A run that exceeded the mask budget cannot guarantee that every secret is
        # replaced, so nothing it persists is shown. This is the fail-closed half of the
        # capacity cap in register(): the error is loud, the leak is impossible.
        return OVERFLOW_SENTINEL
    if not bucket:
        return text
    out = text
    for secret in bucket:
        if secret in out:
            out = out.replace(secret, MASK)
    return out


def mask_value_in(obj: Any, run_id: str) -> Any:
    """Deep-copy and replace every string leaf; return the object as-is when
    nothing is registered (zero cost).

    Used for step_runs.args_json / result_json — execution sees real values, the DB and UI only see masks.
    """
    if not run_id:
        return obj
    with _lock:
        if run_id not in _REG:
            return obj
    return _walk(copy.deepcopy(obj), run_id)


def _walk(node: Any, run_id: str) -> Any:
    if isinstance(node, str):
        return mask_text(run_id, node)
    if isinstance(node, dict):
        return {k: _walk(v, run_id) for k, v in node.items()}
    if isinstance(node, list):
        return [_walk(v, run_id) for v in node]
    if isinstance(node, tuple):
        return tuple(_walk(v, run_id) for v in node)
    return node
