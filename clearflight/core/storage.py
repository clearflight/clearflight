"""Artifact object store: local filesystem (default) or Google Cloud Storage.

The byte payload of an artifact is a separate concern from its metadata row (which stays in
PostgreSQL). This module is the single place that decides where those bytes live. The default
`local` backend keeps today's behaviour -- files under ``settings.artifacts_dir(run_id)`` --
and `gcs` moves them to a bucket while keeping a local copy as a read cache.

The GCS client is imported lazily, so a local-only deployment never needs the
`google-cloud-storage` dependency at import time. Credentials come from Application Default
Credentials (``GOOGLE_APPLICATION_CREDENTIALS``, GCE metadata, or GKE Workload Identity) --
nothing credential-shaped is read from the application config.
"""
from __future__ import annotations

import shutil
import threading
from pathlib import Path
from typing import BinaryIO, Dict, Optional, Protocol

from .config import Settings, get_settings


class StoreError(Exception):
    """An object-store operation failed (bucket unreachable, forbidden, bad path, ...)."""


class ArtifactStore(Protocol):
    """Where artifact bytes live, keyed by ``(run_id, rel_path)``.

    ``rel_path`` is the artifact's path relative to the run's artifacts root -- the same value
    stored in the ``artifacts.rel_path`` column. ``put`` is called with a local file (the
    collect stage has just written the local cache copy); ``open`` returns a byte stream for
    download / preview. ``size`` returning ``None`` means the object does not exist.
    """

    def put(self, run_id: str, rel_path: str, local_path: Path) -> None: ...

    def open(self, run_id: str, rel_path: str) -> BinaryIO: ...

    def size(self, run_id: str, rel_path: str) -> Optional[int]: ...

    def exists(self, run_id: str, rel_path: str) -> bool: ...

    def delete(self, run_id: str, rel_path: str) -> None: ...

    def delete_prefix(self, run_id: str) -> int: ...


def _safe_rel(rel_path: str) -> str:
    """Normalise an artifact rel_path and refuse path traversal."""
    rel = str(rel_path).replace("\\", "/").lstrip("/")
    if not rel or rel.startswith("..") or "/../" in f"/{rel}/":
        raise StoreError(f"Invalid artifact path: {rel_path}")
    return rel


class LocalArtifactStore:
    """Files under ``settings.artifacts_dir(run_id)`` -- the historical behaviour.

    This is also the shape GCS deployments keep as their read cache, so the path safety and
    cache-directory logic live here once.
    """

    def __init__(self, settings: Settings):
        self._settings = settings

    def _path(self, run_id: str, rel_path: str) -> Path:
        rel = _safe_rel(rel_path)
        base = Path(self._settings.artifacts_dir(run_id)).resolve()
        target = (base / rel).resolve()
        if target != base and base not in target.parents:
            raise StoreError(f"Artifact path traversal: {rel_path}")
        return target

    def put(self, run_id: str, rel_path: str, local_path: Path) -> None:
        dest = self._path(run_id, rel_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(local_path, dest)

    def open(self, run_id: str, rel_path: str) -> BinaryIO:
        try:
            return self._path(run_id, rel_path).open("rb")
        except OSError as exc:
            raise StoreError(f"cannot open artifact {rel_path}: {exc}") from exc

    def size(self, run_id: str, rel_path: str) -> Optional[int]:
        try:
            p = self._path(run_id, rel_path)
            return p.stat().st_size if p.is_file() else None
        except (OSError, StoreError):
            return None

    def exists(self, run_id: str, rel_path: str) -> bool:
        try:
            return self._path(run_id, rel_path).is_file()
        except StoreError:
            return False

    def delete(self, run_id: str, rel_path: str) -> None:
        try:
            self._path(run_id, rel_path).unlink(missing_ok=True)
        except (OSError, StoreError):
            pass

    def delete_prefix(self, run_id: str) -> int:
        base = Path(self._settings.artifacts_dir(run_id))
        count = 0
        if base.exists():
            count = sum(1 for p in base.rglob("*") if p.is_file())
        shutil.rmtree(base, ignore_errors=True)
        return count


class GcsArtifactStore:
    """Artifact bytes in a Google Cloud Storage bucket, local files as a read cache."""

    def __init__(self, settings: Settings):
        self._settings = settings
        self._local = LocalArtifactStore(settings)
        self._client = None
        self._bucket = None

    def _get_bucket(self):
        if self._bucket is None:
            if not self._settings.gcs_bucket:
                raise StoreError(
                    "artifact storage is `gcs` but CLEARFLIGHT_GCS_BUCKET is empty")
            from google.cloud import storage  # lazy import: local deployments never need it

            self._client = storage.Client()
            self._bucket = self._client.bucket(self._settings.gcs_bucket)
        return self._bucket

    def _key(self, run_id: str, rel_path: str) -> str:
        rel = _safe_rel(rel_path)
        prefix = (self._settings.gcs_prefix or "").strip("/")
        return f"{prefix}/artifacts/{run_id}/{rel}" if prefix else f"artifacts/{run_id}/{rel}"

    def _prefix(self, run_id: str) -> str:
        prefix = (self._settings.gcs_prefix or "").strip("/")
        return f"{prefix}/artifacts/{run_id}/" if prefix else f"artifacts/{run_id}/"

    def _blob(self, run_id: str, rel_path: str):
        return self._get_bucket().blob(self._key(run_id, rel_path))

    def put(self, run_id: str, rel_path: str, local_path: Path) -> None:
        # Keep the local copy as a read cache (deliberate: size/sha256/kind are computed from
        # it by the repository, and preview/download can hit it on a hot node).
        self._local.put(run_id, rel_path, local_path)
        try:
            self._blob(run_id, rel_path).upload_from_filename(str(local_path))
        except Exception as exc:  # noqa: BLE001 - surface any transport/auth failure as StoreError
            raise StoreError(f"upload to GCS failed for {rel_path}: {exc}") from exc

    def open(self, run_id: str, rel_path: str) -> BinaryIO:
        try:
            return self._blob(run_id, rel_path).open("rb")
        except Exception as exc:  # noqa: BLE001
            raise StoreError(f"cannot open artifact {rel_path}: {exc}") from exc

    def size(self, run_id: str, rel_path: str) -> Optional[int]:
        blob = self._blob(run_id, rel_path)
        try:
            blob.reload()
            return blob.size
        except Exception:  # noqa: BLE001 - missing object reads as "no size"
            return None

    def exists(self, run_id: str, rel_path: str) -> bool:
        try:
            return bool(self._blob(run_id, rel_path).exists())
        except Exception:  # noqa: BLE001
            return False

    def delete(self, run_id: str, rel_path: str) -> None:
        try:
            self._blob(run_id, rel_path).delete()
        except Exception:  # noqa: BLE001 - deleting a missing object is a no-op
            pass
        self._local.delete(run_id, rel_path)

    def delete_prefix(self, run_id: str) -> int:
        prefix = self._prefix(run_id)
        blobs = list(self._get_bucket().list_blobs(prefix=prefix))
        if blobs:
            try:
                self._get_bucket().delete_blobs(blobs)
            except Exception as exc:  # noqa: BLE001
                raise StoreError(f"GCS delete_prefix failed for {prefix}: {exc}") from exc
        self._local.delete_prefix(run_id)
        return len(blobs)


_store_cache: Dict[tuple, ArtifactStore] = {}
_store_lock = threading.Lock()


def get_artifact_store(settings: Optional[Settings] = None) -> ArtifactStore:
    """Return the configured artifact store, cached per (backend, bucket, prefix, data_dir)."""
    settings = settings or get_settings()
    backend = settings.artifact_store
    key = (backend, settings.gcs_bucket, settings.gcs_prefix, str(settings.data_dir))
    with _store_lock:
        store = _store_cache.get(key)
        if store is None:
            store = GcsArtifactStore(settings) if backend == "gcs" else LocalArtifactStore(settings)
            _store_cache[key] = store
        return store


def reset_artifact_store_cache() -> None:
    """Drop cached stores (tests, and after a settings reload)."""
    with _store_lock:
        _store_cache.clear()
