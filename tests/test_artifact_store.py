"""Object-store layer: local backend, the GCS backend, the factory, and the repository's
read/delete paths through the store.

The GCS client is never imported in tests: ``GcsArtifactStore``'s lazy bucket is replaced
with a fake, so the suite runs without ``google-cloud-storage`` installed.
"""
from __future__ import annotations

import io
import shutil
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos  # noqa: E402

from clearflight.core.storage import (  # noqa: E402
    GcsArtifactStore, LocalArtifactStore, StoreError, get_artifact_store,
    reset_artifact_store_cache,
)
from clearflight.repositories.artifacts import ArtifactError  # noqa: E402

RUN = "run-store"


class TestLocalArtifactStore(unittest.TestCase):
    def setUp(self):
        self.store = LocalArtifactStore(SETTINGS)
        self.base = Path(SETTINGS.artifacts_dir(RUN))
        shutil.rmtree(self.base, ignore_errors=True)

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def _src(self, data: bytes) -> Path:
        fh = tempfile.NamedTemporaryFile("wb", delete=False)
        fh.write(data)
        fh.close()
        return Path(fh.name)

    def test_put_then_open_size_exists(self):
        src = self._src(b"hello world")
        try:
            self.store.put(RUN, "sub/out.txt", src)
            self.assertTrue(self.store.exists(RUN, "sub/out.txt"))
            self.assertEqual(self.store.size(RUN, "sub/out.txt"), len(b"hello world"))
            with self.store.open(RUN, "sub/out.txt") as fh:
                self.assertEqual(fh.read(), b"hello world")
            self.assertTrue((self.base / "sub" / "out.txt").is_file())
        finally:
            src.unlink(missing_ok=True)

    def test_missing_is_none_and_not_exists(self):
        self.assertIsNone(self.store.size(RUN, "nope.txt"))
        self.assertFalse(self.store.exists(RUN, "nope.txt"))

    def test_delete_and_delete_prefix(self):
        src = self._src(b"x")
        try:
            self.store.put(RUN, "a.txt", src)
            self.store.put(RUN, "dir/b.txt", src)
            self.store.delete(RUN, "a.txt")
            self.assertFalse(self.store.exists(RUN, "a.txt"))
            self.assertTrue(self.store.exists(RUN, "dir/b.txt"))
            self.assertEqual(self.store.delete_prefix(RUN), 1)  # only dir/b.txt left
            self.assertFalse(self.store.exists(RUN, "dir/b.txt"))
            self.assertFalse(self.base.exists())
        finally:
            src.unlink(missing_ok=True)

    def test_path_traversal_rejected(self):
        for bad in ("../evil", "a/../../evil"):
            with self.subTest(bad=bad):
                with self.assertRaises(StoreError):
                    self.store.put(RUN, bad, Path("whatever"))


class TestArtifactStoreFactory(unittest.TestCase):
    def tearDown(self):
        reset_artifact_store_cache()

    def test_default_is_local(self):
        self.assertIsInstance(get_artifact_store(SETTINGS), LocalArtifactStore)

    def test_gcs_backend_returns_gcs_store(self):
        s = replace(SETTINGS, artifact_store="gcs", gcs_bucket="b")
        self.assertIsInstance(get_artifact_store(s), GcsArtifactStore)

    def test_cache_reuses_the_same_instance(self):
        self.assertIs(get_artifact_store(SETTINGS), get_artifact_store(SETTINGS))


class _FakeBlob:
    def __init__(self):
        self.uploaded = None
        self._data = b""
        self.size = None
        self.deleted = False
        self._exists = False

    def upload_from_filename(self, path):
        self.uploaded = str(path)
        self._data = Path(path).read_bytes()
        self.size = len(self._data)
        self._exists = True

    def open(self, mode="rb"):
        return io.BytesIO(self._data)

    def reload(self):
        pass

    def exists(self):
        return self._exists

    def delete(self):
        self.deleted = True
        self._exists = False


class _FakeBucket:
    def __init__(self):
        self.blobs = {}
        self.deleted_batches = []

    def blob(self, key):
        if key not in self.blobs:
            self.blobs[key] = _FakeBlob()
        return self.blobs[key]

    def list_blobs(self, prefix=""):
        return [b for k, b in self.blobs.items() if k.startswith(prefix)]

    def delete_blobs(self, blobs):
        for b in blobs:
            b.deleted = True
        self.deleted_batches.append(blobs)


class TestGcsArtifactStore(unittest.TestCase):
    def setUp(self):
        self.settings = replace(SETTINGS, gcs_bucket="test-bucket", gcs_prefix="")
        self.store = GcsArtifactStore(self.settings)
        self.bucket = _FakeBucket()
        self.store._bucket = self.bucket  # bypass the lazy client import
        self.base = Path(self.settings.artifacts_dir(RUN))
        shutil.rmtree(self.base, ignore_errors=True)

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def _src(self, data: bytes) -> Path:
        fh = tempfile.NamedTemporaryFile("wb", delete=False)
        fh.write(data)
        fh.close()
        return Path(fh.name)

    def test_put_uploads_and_keeps_local_cache(self):
        src = self._src(b"gcs-bytes")
        try:
            self.store.put(RUN, "out.bin", src)
            blob = self.bucket.blobs["artifacts/run-store/out.bin"]
            self.assertEqual(blob.uploaded, str(src))
            self.assertEqual(blob.size, len(b"gcs-bytes"))
            self.assertTrue((self.base / "out.bin").is_file())
        finally:
            src.unlink(missing_ok=True)

    def test_open_and_size_use_the_blob(self):
        blob = self.bucket.blob("artifacts/run-store/a.txt")
        blob._data = b"abc"
        blob.size = 3
        blob._exists = True
        self.assertEqual(self.store.size(RUN, "a.txt"), 3)
        self.assertTrue(self.store.exists(RUN, "a.txt"))
        with self.store.open(RUN, "a.txt") as fh:
            self.assertEqual(fh.read(), b"abc")

    def test_delete_removes_blob_and_cache(self):
        src = self._src(b"x")
        try:
            self.store.put(RUN, "gone.txt", src)
            blob = self.bucket.blobs["artifacts/run-store/gone.txt"]
            self.store.delete(RUN, "gone.txt")
            self.assertTrue(blob.deleted)
            self.assertFalse((self.base / "gone.txt").exists())
        finally:
            src.unlink(missing_ok=True)

    def test_delete_prefix_lists_and_deletes(self):
        src = self._src(b"x")
        try:
            self.store.put(RUN, "a.txt", src)
            self.store.put(RUN, "d/b.txt", src)
            self.store.put("other-run", "c.txt", src)
            n = self.store.delete_prefix(RUN)
            self.assertEqual(n, 2)
            run_blobs = [b for k, b in self.bucket.blobs.items()
                         if k.startswith("artifacts/run-store/")]
            other_blobs = [b for k, b in self.bucket.blobs.items()
                           if k.startswith("artifacts/other-run/")]
            self.assertTrue(all(b.deleted for b in run_blobs))
            self.assertFalse(any(b.deleted for b in other_blobs))
        finally:
            src.unlink(missing_ok=True)


class TestRepositoryReadsThroughStore(unittest.TestCase):
    def setUp(self):
        self.base = Path(SETTINGS.artifacts_dir(RUN))
        shutil.rmtree(self.base, ignore_errors=True)

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def test_read_text_streams_through_store(self):
        src = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8")
        src.write("preview me")
        src.close()
        try:
            LocalArtifactStore(SETTINGS).put(RUN, "r.txt", Path(src.name))
            out = repos().artifacts.read_text(RUN, "r.txt")
            self.assertEqual(out["content"], "preview me")
            self.assertFalse(out["truncated"])
        finally:
            Path(src.name).unlink(missing_ok=True)

    def test_read_text_missing_is_not_found(self):
        with self.assertRaises(ArtifactError):
            repos().artifacts.read_text(RUN, "missing.txt")


if __name__ == "__main__":
    unittest.main()
