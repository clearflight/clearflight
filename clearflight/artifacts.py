"""Artifact collection: globs declared by step / stage -> copied into the run's artifacts
dir and persisted.

Safety: matches are always confined to the workspace; rel_path resolution must not
traverse outside the artifacts root.

`capture` exists because the artifacts dir is **node-local**: the copy under
`artifacts_dir(run_id)` lives on the machine that ran the stage, and once more than one
instance serves the API the next reader may be a different machine that cannot see it.
Anything that must be readable later (the stage report) therefore has to leave the
filesystem while we are still the process that produced it: the declared filenames are read
here, in memory, and travel on the returned records instead of being re-read from disk.
"""
from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from . import redact
from .core.config import Settings, get_settings
from .core.storage import StoreError, get_artifact_store
from .repositories import ArtifactRepository, get_repositories

_log = logging.getLogger("clearflight.artifacts")


#: Artifact content is scanned for registered credential values before anything is copied.
#: Files above this size are skipped: the case worth catching is "the build wrote the token
#: into a config file", not reading a 2 GB tarball into memory.
SCAN_LIMIT = 1024 * 1024

#: Values shorter than this are not scanned. `redact` registers a short secret field
#: unconditionally (a 4-digit PIN must be masked in the log), but matching "1234" against
#: every artifact would reject honest files -- ports, years, fixture IDs. 8 is the same
#: threshold `redact.register` uses for non-forced values.
SCAN_MIN_LEN = 8


class ArtifactSecretError(Exception):
    """Nothing was collected: an artifact's content contains a credential value.

    Raised before any file is copied, so a rejected batch leaves no half-collected artifacts
    behind. The message names the files, because "some artifact leaked" without the path
    turns a one-minute fix into a hunt.
    """

    def __init__(self, files: Sequence[str]) -> None:
        self.files = list(files)
        shown = ", ".join(self.files[:5])
        more = f" (+{len(self.files) - 5} more)" if len(self.files) > 5 else ""
        super().__init__(
            "artifact content contains a credential value, so nothing was collected: "
            f"{shown}{more}. Write secrets outside the workspace, delete the file before the "
            "step ends, or mask it before declaring `artifacts:`")


class ArtifactPathError(Exception):
    """Nothing was collected: the destination directory would fall outside the run's
    artifacts root.

    Raised before `mkdir`, because the order matters: creating the directory first and
    rejecting the row afterwards leaves copies on disk that no row points at, outside the
    directory they belong to.
    """

    def __init__(self, prefix: str) -> None:
        super().__init__(
            f"artifact prefix {prefix!r} escapes the run's artifacts directory, so nothing "
            "was collected. A stage name is used as that directory -- use `display` for a "
            "human-readable label.")


def _secret_values(run_id: str) -> List[str]:
    """Credential values long enough to be matched against file content (see SCAN_MIN_LEN)."""
    return [v for v in redact.values_of(run_id) if len(v) >= SCAN_MIN_LEN]


def _contains_secret(src: Path, values: Sequence[str]) -> bool:
    """True when `src` is UTF-8 text under the size limit and contains one of `values`."""
    try:
        if src.stat().st_size > SCAN_LIMIT:
            return False
        raw = src.read_bytes()
    except OSError:
        return False
    if b"\x00" in raw[:4096]:
        # Binary: a byte-level hit is a coincidence, not a leak. Refusing `.jar`/`.png`
        # because a 12-byte sequence happens to appear inside would make the check unusable.
        return False
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return any(v in text for v in values)


def _block_credentials(run_id: str, files: Sequence[Path], workspace: Path) -> None:
    """Refuse the whole batch when any declared file carries a credential value."""
    values = _secret_values(run_id)
    if not values:
        return
    hits: List[str] = []
    for src in files:
        if not _contains_secret(src, values):
            continue
        try:
            hits.append(str(src.relative_to(workspace)))
        except ValueError:
            hits.append(src.name)
    if hits:
        raise ArtifactSecretError(hits)


def _capture_text(src: Path, limit: int) -> Dict[str, Any]:
    """Read a small file now, so the caller never has to find it on disk later.

    Never raises: an unreadable or oversized file degrades to a marker the caller turns into
    a warning, because artifact collection must not fail a build.
    """
    try:
        size = src.stat().st_size
    except OSError:
        return {"unreadable": True}
    if size > limit:
        return {"too_large": True, "size": size}
    try:
        return {"content": src.read_text(encoding="utf-8"), "size": size}
    except (OSError, UnicodeDecodeError):
        return {"unreadable": True}


def _match(patterns: List[str], workspace: Path) -> List[Path]:
    """Match globs inside the workspace; results stay confined to it (path traversal guard)."""
    out: List[Path] = []
    seen: set = set()
    for raw in patterns or []:
        pat = str(raw)
        cand = Path(pat) if pat.startswith("/") else workspace / pat
        if any(ch in pat for ch in "*?["):
            try:
                matched = sorted(p for p in workspace.rglob(pat) if p.is_file())
            except (OSError, ValueError):
                matched = []
        else:
            matched = [cand] if cand.is_file() else []
        for m in matched:
            try:
                if not _inside(m, workspace):
                    continue
                rp = str(m.resolve())
            except OSError:
                continue
            if rp in seen:
                continue
            seen.add(rp)
            out.append(m)
    return out


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except Exception:
        return False


def collect(run_id: str, stage_id: Optional[str], step_id: Optional[str],
            patterns: List[str], workspace: str, prefix: str,
            repos: Optional[Any] = None, settings: Optional[Settings] = None,
            capture: Optional[Mapping[str, int]] = None,
            labels: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """Collect artifacts and return the persisted artifact records.

    `labels` runs parallel to `patterns`: the file a pattern matched gets that label, which is
    what `{{ artifacts.<stage>.<label> }}` reads. An empty / missing label means "unnamed" and
    the file stays visible only in the UI. When two patterns match the same file the **first**
    label wins — the declaration order is the only stable tie-break, and letting the last one
    win would make the handle depend on glob order.

    `capture` maps a filename to a byte limit. Matching files (by basename) are read from the
    workspace here and their text is attached to the returned record as `captured`, so a
    later consumer does not have to open the copy under the artifacts dir -- see the module
    docstring. The key is deliberately outside `ARTIFACT_FIELDS`: it is payload for this
    caller, not a column.
    """
    if not patterns:
        return []
    settings = settings or get_settings()
    repos = repos or get_repositories()
    store = get_artifact_store(settings)
    ws = Path(workspace)
    artifacts_root = Path(settings.artifacts_dir(run_id))
    dest_root = artifacts_root / prefix

    # Refuse before touching the disk, not after. `prefix` is a stage name (or a step id),
    # and `mkdir(parents=True)` happily creates `../..` -- so the copies used to land
    # outside the run's artifacts dir and the rejection only arrived when the row was
    # inserted, leaving files nothing pointed at. The schema rejects such a stage name too;
    # this is the guard for every other caller and for runs replaying an old file.
    if prefix and not _inside(dest_root, artifacts_root):
        raise ArtifactPathError(prefix)

    # Match first, then scan, then copy: a rejected batch must not leave files under the
    # artifacts dir that no row points at. Scanning the declared files only (never the whole
    # workspace) keeps the cost proportional to what the author asked to collect.
    matches = _match(patterns, ws)
    _block_credentials(run_id, matches, ws)
    dest_root.mkdir(parents=True, exist_ok=True)

    # Which pattern claimed each file, so a named entry can be resolved without matching
    # twice in the caller. `_match` dedupes within one call, so the map is built per pattern.
    label_of: Dict[str, str] = {}
    for idx, pat in enumerate(patterns):
        label = (labels[idx] if labels and idx < len(labels) else "") or ""
        if not label:
            continue
        for src in _match([pat], ws):
            try:
                label_of.setdefault(str(src.resolve()), label)
            except OSError:
                continue

    pending: List[Dict[str, Any]] = []
    for src in matches:
        try:
            rel = src.relative_to(ws)
        except ValueError:
            continue
        safe_parts = [p for p in rel.parts if p not in ("..", "")]
        dest = dest_root.joinpath(*safe_parts)
        dest.parent.mkdir(parents=True, exist_ok=True)
        captured = None
        if capture:
            limit = capture.get(src.name)
            if limit is not None:
                captured = _capture_text(src, limit)
        try:
            if src.is_file():
                store.put(run_id, str(dest.relative_to(artifacts_root)), src)
        except (OSError, shutil.Error, StoreError) as exc:
            # A file that fails to copy/upload is skipped rather than half-recorded: the
            # metadata row is only written below, so the list never claims a file whose bytes
            # are missing (fail-closed without aborting the whole batch).
            _log.warning("artifact %s not collected: %s", src.name, exc)
            continue
        try:
            claimed = label_of.get(str(src.resolve()), "")
        except OSError:
            claimed = ""
        rec = {
            "run_id": run_id,
            "stage_id": stage_id,
            "step_id": step_id,
            "label": claimed,
            "name": str(rel),
            "rel_path": str(dest.relative_to(artifacts_root)),
        }
        if captured is not None:
            rec["_capture"] = captured
        pending.append(rec)

    if not pending:
        return []
    rows = repos.artifacts.add_many(run_id, pending)
    if capture:
        by_path = {p["rel_path"]: p["_capture"] for p in pending if "_capture" in p}
        for row in rows:
            got = by_path.get(row["rel_path"])
            if got is not None:
                row["captured"] = got
    return rows


def capture_files(patterns: List[str], workspace: Path,
                  names: Mapping[str, int], *, run_id: str = "") -> Dict[str, Dict[str, Any]]:
    """Read declared files without collecting them as artifacts.

    Needed for a report declared on `stage.artifacts`: it must become visible the moment a
    step writes it, but collecting the stage's artifacts once per step would copy the same
    files again and insert a second `artifacts` row for each. Returns `{basename: captured}`,
    keeping the shallowest match when the same name appears under several paths.

    A report carrying a credential value is not read at all: `{"blocked": ...}` has no
    `content`, and `reports.ingest_captured` drops such a record (and deletes the stale row),
    which is the right outcome for a blocked report.
    """
    best: Dict[str, Path] = {}
    for src in _match(patterns, workspace):
        limit = names.get(src.name)
        if limit is None:
            continue
        seen = best.get(src.name)
        if seen is None or len(str(src)) < len(str(seen)):
            best[src.name] = src
    values = _secret_values(run_id) if run_id else []
    out: Dict[str, Dict[str, Any]] = {}
    for name, path in best.items():
        if values and _contains_secret(path, values):
            out[name] = {"blocked": "credential"}
            continue
        out[name] = _capture_text(path, names[name])
    return out


def artifact_file(run_id: str, rel_path: str, repos: Optional[ArtifactRepository] = None) -> Path:
    """Resolve an artifact file path (traversal guard)."""
    repo = repos or get_repositories().artifacts
    return repo.resolve(run_id, rel_path)
