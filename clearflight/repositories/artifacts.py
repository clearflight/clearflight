"""Artifact repository: files on disk + metadata rows + read/delete."""
from __future__ import annotations

import hashlib
import logging
import mimetypes
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..core.config import Settings
from ..core.db import ConnectionPool
from ..core.storage import StoreError, get_artifact_store

ARTIFACT_FIELDS = {
    "id", "run_id", "stage_id", "step_id", "name", "rel_path", "size",
    "sha256", "kind", "created_at", "label",
}

#: Column order for the two INSERTs below. Kept as a tuple so the values can be built with a
#: comprehension instead of repeating the row dict six times per call site.
_INSERT_COLUMNS = ("id", "run_id", "stage_id", "step_id", "name", "rel_path", "size",
                   "sha256", "kind", "created_at", "label")
_INSERT_SQL = (
    "INSERT INTO artifacts(id, run_id, stage_id, step_id, name, rel_path, size,"
    " sha256, kind, created_at, label)"
    " VALUES(" + ",".join(["%s"] * len(_INSERT_COLUMNS)) + ")"
    " ON CONFLICT(run_id, rel_path) DO UPDATE SET"
    "  stage_id=excluded.stage_id, step_id=excluded.step_id,"
    "  name=excluded.name, size=excluded.size, sha256=excluded.sha256,"
    "  kind=excluded.kind, label=excluded.label"
)


def _insert_values(row: Dict[str, Any]) -> tuple:
    return tuple(row[c] for c in _INSERT_COLUMNS)


TEXT_EXT = {
    ".txt", ".log", ".md", ".json", ".yaml", ".yml", ".ini", ".cfg", ".toml",
    ".py", ".js", ".ts", ".sh", ".conf", ".csv", ".xml", ".html", ".css",
}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".bmp", ".ico"}
ARCHIVE_EXT = {".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".whl", ".jar"}

MAX_LIST_ROWS = 5000
MAX_PREVIEW_BYTES = 256 * 1024

_log = logging.getLogger("clearflight.artifacts")


class ArtifactError(Exception):
    pass


class ArtifactBinaryError(ArtifactError):
    """The file exists but is not text, so it cannot be shown in the preview panel.

    A separate type because the answer is not "not found": the file is there and can be
    downloaded -- 415 Unsupported Media Type says exactly that, while 404 sends people
    looking for a file that is present.
    """


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sets(data: Dict[str, Any], allowed: set) -> Dict[str, Any]:
    bad = set(data) - allowed
    if bad:
        raise ArtifactError(f"Unknown fields: {', '.join(sorted(bad))}")
    return {k: v for k, v in data.items() if k in allowed}


TEXT_SNIFF_LIMIT = 65536


def sniff_kind(name: str, path: Optional[Path] = None) -> str:
    """Sniff the artifact kind by extension; for unknown ones (VERSION, Makefile, ...) read the
    content to decide."""
    ext = Path(name).suffix.lower()
    if ext in IMAGE_EXT:
        return "image"
    if ext in ARCHIVE_EXT:
        return "archive"
    if ext in TEXT_EXT:
        return "text"
    guess = mimetypes.guess_type(name)[0] or ""
    if guess.startswith("text/"):
        return "text"
    if guess.startswith("image/"):
        return "image"
    if path is not None:
        try:
            p = Path(path)
            if p.is_file() and p.stat().st_size <= TEXT_SNIFF_LIMIT:
                p.read_text(encoding="utf-8")
                return "text"
        except (OSError, UnicodeDecodeError, ValueError):
            pass
    return "binary"


def sha256_of(path: Path) -> Optional[str]:
    try:
        h = hashlib.sha256()
        with Path(path).open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


class ArtifactRepository:
    """Read and write artifact metadata; the files themselves live under
    settings.artifacts_dir(run_id)."""

    def __init__(self, pool: ConnectionPool, settings: Optional[Settings] = None):
        self.pool = pool
        if settings is None:
            from ..core.config import get_settings
            settings = get_settings()
        self.settings = settings
        self.store = get_artifact_store(settings)

    # ------------------------------------------------------------ path safety

    def _base(self, run_id: str) -> Path:
        return Path(self.settings.artifacts_dir(run_id)).resolve()

    def resolve(self, run_id: str, rel_path: str) -> Path:
        """Resolve rel_path to an absolute path; reject any path traversal."""
        base = self._base(run_id)
        target = (base / rel_path).resolve()
        if target != base and base not in target.parents:
            raise ArtifactError(f"Artifact path traversal: {rel_path}")
        return target

    # ------------------------------------------------------------ writes

    def add(
        self,
        *,
        run_id: str,
        rel_path: str,
        name: Optional[str] = None,
        stage_id: Optional[str] = None,
        step_id: Optional[str] = None,
        size: Optional[int] = None,
        sha256: Optional[str] = None,
        kind: Optional[str] = None,
        created_at: Optional[str] = None,
        label: str = "",
    ) -> Dict[str, Any]:
        rel = str(rel_path).replace("\\", "/").lstrip("/")
        if not rel or rel.startswith(".."):
            raise ArtifactError(f"Invalid artifact path: {rel_path}")
        fpath = self.resolve(run_id, rel)
        if size is None:
            size = fpath.stat().st_size if fpath.exists() else 0
        if sha256 is None:
            sha256 = sha256_of(fpath)
        if kind is None:
            kind = sniff_kind(rel, fpath)
        row = {
            "id": f"{run_id}:{rel}",
            "run_id": run_id,
            "stage_id": stage_id,
            "step_id": step_id,
            "name": name or Path(rel).name,
            "rel_path": rel,
            "size": int(size),
            "sha256": sha256,
            "kind": kind,
            "created_at": created_at or _now(),
            "label": str(label or ""),
        }
        with self.pool.transaction() as conn:
            conn.execute(_INSERT_SQL, _insert_values(row))
        return row

    def add_many(self, run_id: str, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        out = []
        with self.pool.transaction() as conn:
            for it in items:
                rel = str(it.get("rel_path") or it.get("path") or "").replace("\\", "/").lstrip("/")
                if not rel:
                    continue
                fpath = self.resolve(run_id, rel)
                row = {
                    "id": f"{run_id}:{rel}",
                    "run_id": run_id,
                    "stage_id": it.get("stage_id"),
                    "step_id": it.get("step_id"),
                    "name": it.get("name") or Path(rel).name,
                    "rel_path": rel,
                    "size": int(it.get("size") or (fpath.stat().st_size if fpath.exists() else 0)),
                    "sha256": it.get("sha256") or sha256_of(fpath),
                    "kind": it.get("kind") or sniff_kind(rel, fpath),
                    "created_at": it.get("created_at") or _now(),
                    "label": str(it.get("label") or ""),
                }
                conn.execute(_INSERT_SQL, _insert_values(row))
                out.append(row)
        return out

    # ------------------------------------------------------------ queries

    def list_by_run(self, run_id: str, stage_id: Optional[str] = None,
                    limit: int = MAX_LIST_ROWS) -> List[Dict[str, Any]]:
        """Artifacts of one run.

        `limit` is a guardrail: artifact paths are often written as `dist/**`, thousands at a
        time — returning everything would push the response into the MB range and make the
        frontend render it all at once (Phase-5 review issue 6).
        """
        sql = ("SELECT a.*, s.name AS stage_name FROM artifacts a"
               " LEFT JOIN stage_runs s ON s.run_id = a.run_id AND s.id = a.stage_id"
               " WHERE a.run_id = %s")
        args: List[Any] = [run_id]
        if stage_id:
            sql += " AND a.stage_id = %s"
            args.append(stage_id)
        sql += " ORDER BY a.created_at, a.rel_path LIMIT %s"
        args.append(max(1, int(limit)))
        with self.pool.acquire() as conn:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]

    def get(self, run_id: str, rel_path: str) -> Optional[Dict[str, Any]]:
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT * FROM artifacts WHERE run_id = %s AND rel_path = %s",
                (run_id, rel_path),
            ).fetchone()
            return dict(row) if row else None

    def find_by_name(self, run_id: str, name: str) -> Optional[Dict[str, Any]]:
        """Latest artifact of `run_id` whose workspace-relative name is `name`.

        `name` is what `{{ artifacts.<stage>.<label> }}` hands to a later step
        (e.g. `out/report.json`), while `rel_path` is where the bytes live in the store
        (`<stage>/<step_id>/out/report.json`). Several steps can write the same path; the
        newest row is the one a later step means.
        """
        with self.pool.acquire() as conn:
            row = conn.execute(
                "SELECT * FROM artifacts WHERE run_id = %s AND name = %s"
                " ORDER BY created_at DESC, rel_path DESC LIMIT 1",
                (run_id, name),
            ).fetchone()
            return dict(row) if row else None

    def names_by_run(self, run_id: str, limit: int = 20) -> List[str]:
        """Distinct workspace-relative names of this run's artifacts (for error hints)."""
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT DISTINCT name FROM artifacts WHERE run_id = %s"
                " ORDER BY name LIMIT %s", (run_id, max(1, int(limit)))
            ).fetchall()
            return [str(r["name"]) for r in rows if r.get("name")]

    def update(self, artifact_id: str, data: Dict[str, Any]) -> None:
        data = _sets(data, ARTIFACT_FIELDS - {"id"})
        if not data:
            return
        cols = ", ".join(f"{k}=:{k}" for k in data)
        with self.pool.transaction() as conn:
            conn.execute(f"UPDATE artifacts SET {cols} WHERE id = %s",
                         {**data, "id": artifact_id})

    # ------------------------------------------------------------ reads

    def read_text(self, run_id: str, rel_path: str, limit: int = MAX_PREVIEW_BYTES) -> Dict[str, Any]:
        size = self.store.size(run_id, rel_path)
        if size is None:
            raise ArtifactError("Artifact file not found")
        try:
            with self.store.open(run_id, rel_path) as fh:
                head = fh.read(limit) if size > limit else fh.read()
        except StoreError as exc:
            raise ArtifactError(str(exc)) from exc
        if size > limit:
            return {"content": head.decode("utf-8", errors="replace"),
                    "truncated": True, "size": size}
        try:
            text = head.decode("utf-8")
            return {"content": text, "truncated": False, "size": size}
        except UnicodeDecodeError:
            raise ArtifactBinaryError(
                "This artifact is binary (not UTF-8 text) and cannot be previewed; download it")

    def open(self, run_id: str, rel_path: str) -> Any:
        """Open a byte stream for streaming download (local file or GCS blob)."""
        return self.store.open(run_id, rel_path)

    def exists_file(self, run_id: str, rel_path: str) -> bool:
        return self.store.exists(run_id, rel_path)

    def stat_file(self, run_id: str, rel_path: str) -> Optional[int]:
        return self.store.size(run_id, rel_path)

    # ------------------------------------------------------------ delete

    def delete_by_run(self, run_id: str) -> int:
        with self.pool.transaction() as conn:
            cur = conn.execute("DELETE FROM artifacts WHERE run_id = %s", (run_id,))
            return cur.rowcount or 0

    def delete_by_step(self, step_id: str, run_id: str = "") -> int:
        """Delete the artifacts collected by a step (metadata + files on disk).

        Called before a rerun: stale artifacts would mix with the new results and the UI could
        not tell which run produced them. `run_id` locates the artifact directory; when omitted
        it is inferred from the `step_id` prefix (`<run_id>-...`).
        """
        rid = run_id or step_id.split("-", 1)[0]
        with self.pool.transaction() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT id, rel_path FROM artifacts WHERE step_id = %s", (step_id,)).fetchall()]
            if not rows:
                return 0
            conn.execute("DELETE FROM artifacts WHERE step_id = %s", (step_id,))
        base = self._base(rid)
        for row in rows:
            try:
                self.store.delete(rid, row["rel_path"])
            except StoreError:
                pass
        # Also clean up empty directories so reruns do not leave piles of empty shell folders
        # (the root directory itself is kept)
        for parent in {Path(r["rel_path"]).parent for r in rows}:
            if str(parent) in (".", "", "/"):
                continue
            try:
                (base / parent).rmdir()
            except (OSError, ValueError):
                pass
        return len(rows)

    def restore_to_workspace(self, run_id: str, workspace: Path) -> List[str]:
        """Copy this run's declared artifacts back into a freshly recreated workspace.

        Used when a rerun or a resumed run lands on an instance whose local workspace is
        missing (another node ran the first attempt, or local data was purged). Artifact
        metadata records both the store path (`rel_path`) and the workspace-relative name
        (`name`), so every declared file can be fetched from the configured store (local or
        GCS). When the same workspace path was declared more than once, the newest row wins.

        Returns the workspace-relative paths actually restored. Missing objects / I/O errors
        are logged and skipped: restoration is best effort and a missing artifact must not
        make the whole run unusable before a step gets a chance to fail with its own message.
        """
        workspace = Path(workspace)
        workspace.mkdir(parents=True, exist_ok=True)
        with self.pool.acquire() as conn:
            rows = conn.execute(
                "SELECT name, rel_path FROM artifacts WHERE run_id=%s"
                " ORDER BY created_at ASC, rel_path ASC", (run_id,)).fetchall()
        latest: Dict[str, str] = {}
        for row in rows:
            name = str(row["name"] or "").replace("\\", "/").strip()
            rel_path = str(row["rel_path"] or "")
            if not name or not rel_path:
                continue
            latest[name] = rel_path

        base = workspace.resolve()
        restored: List[str] = []
        for name, rel_path in latest.items():
            rel = Path(name)
            if rel.is_absolute() or any(part in ("..", "") for part in rel.parts):
                continue
            dest = (base / rel).resolve()
            if dest != base and base not in dest.parents:
                continue
            tmp = dest.with_name(dest.name + ".cf-restore.tmp")
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                with self.store.open(run_id, rel_path) as src, tmp.open("wb") as out:
                    shutil.copyfileobj(src, out, length=1 << 20)
                os.chmod(tmp, 0o600)
                tmp.replace(dest)
                restored.append(name)
            except (StoreError, OSError) as exc:
                _log.warning("cannot restore artifact %s for run %s: %s",
                             name, run_id, exc)
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
        return restored

    def purge_files(self, run_id: str) -> bool:
        try:
            self.store.delete_prefix(run_id)
        except StoreError:
            pass
        base = self._base(run_id)
        if base.exists():
            shutil.rmtree(base, ignore_errors=True)
        return not base.exists()
