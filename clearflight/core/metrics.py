"""In-process metrics: counters / histograms / gauges, for /api/v1/metrics and the ops page.

No prometheus dependency; output supports both JSON and the Prometheus text format.
"""
from __future__ import annotations

import threading
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional

_started_at = time.time()
_lock = threading.Lock()
_counters: Dict[str, float] = defaultdict(float)
_histograms: Dict[str, List[float]] = defaultdict(list)
_gauges: Dict[str, float] = {}

MAX_SAMPLES = 1000


def incr(name: str, value: float = 1.0, **labels: Any) -> None:
    with _lock:
        _counters[_key(name, labels)] += value


def observe(name: str, value: float, **labels: Any) -> None:
    with _lock:
        bucket = _histograms[_key(name, labels)]
        bucket.append(float(value))
        if len(bucket) > MAX_SAMPLES:
            del bucket[: len(bucket) - MAX_SAMPLES]


def gauge(name: str, value: float, **labels: Any) -> None:
    with _lock:
        _gauges[_key(name, labels)] = float(value)


def _key(name: str, labels: Optional[dict]) -> str:
    if not labels:
        return name
    inner = ",".join(f"{k}={v}" for k, v in sorted(labels.items()))
    return f"{name}{{{inner}}}"


def _parse(key: str) -> tuple[str, Dict[str, str]]:
    name, _, rest = key.partition("{")
    labels: Dict[str, str] = {}
    if rest.endswith("}"):
        for pair in rest[:-1].split(","):
            if "=" in pair:
                k, _, v = pair.partition("=")
                labels[k] = v
    return name, labels


def _stats(values: List[float]) -> Dict[str, float]:
    if not values:
        return {"count": 0, "avg": 0.0, "p50": 0.0, "p95": 0.0, "max": 0.0}
    s = sorted(values)
    n = len(s)
    return {
        "count": n,
        "avg": round(sum(s) / n, 2),
        "p50": round(s[int(n * 0.5)], 2),
        "p95": round(s[min(int(n * 0.95), n - 1)], 2),
        "max": round(s[-1], 2),
    }


def snapshot() -> Dict[str, Any]:
    with _lock:
        counters = dict(_counters)
        histograms = {k: list(v) for k, v in _histograms.items()}
        gauges = dict(_gauges)
    return {
        "uptime_seconds": round(time.time() - _started_at, 1),
        "counters": {_parse(k)[0]
                     + ("|" + ",".join(f"{a}={b}" for a, b in _parse(k)[1].items())
                        if _parse(k)[1] else ""): v
                     for k, v in counters.items()},
        "histograms": {k: _stats(v) for k, v in histograms.items()},
        "gauges": gauges,
    }


def prometheus_text(prefix: str = "clearflight") -> str:
    """Output the Prometheus text format (invalid characters in names become _)."""
    with _lock:
        counters = dict(_counters)
        histograms = {k: list(v) for k, v in _histograms.items()}
        gauges = dict(_gauges)

    def safe(text: str) -> str:
        return "".join(c if c.isalnum() else "_" for c in text)

    lines: List[str] = []
    for key, value in counters.items():
        name, labels = _parse(key)
        lines.append(f"# TYPE {prefix}_{safe(name)} counter")
        lines.append(_line(f"{prefix}_{safe(name)}", labels, value))
    for key, stats in {k: _stats(v) for k, v in histograms.items()}.items():
        name, labels = _parse(key)
        base = f"{prefix}_{safe(name)}"
        lines.append(f"# TYPE {base} summary")
        for q, v in (("0.5", stats["p50"]), ("0.95", stats["p95"])):
            lines.append(_line(base, {**labels, "quantile": q}, v))
        lines.append(_line(base + "_count", labels, stats["count"]))
    for key, value in gauges.items():
        name, labels = _parse(key)
        lines.append(f"# TYPE {prefix}_{safe(name)} gauge")
        lines.append(_line(f"{prefix}_{safe(name)}", labels, value))
    return "\n".join(lines) + "\n"


def _line(name: str, labels: Dict[str, str], value: float) -> str:
    if labels:
        inner = ",".join(f'{k}="{v}"' for k, v in sorted(labels.items()))
        return f"{name}{{{inner}}} {value}"
    return f"{name} {value}"


def reset() -> None:
    with _lock:
        _counters.clear()
        _histograms.clear()
        _gauges.clear()
