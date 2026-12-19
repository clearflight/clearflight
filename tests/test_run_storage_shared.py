"""Shared-storage fixes for multi-instance deployments.

Three things that used to live only on the executing node now survive an instance switch:
- the workflow snapshot (`runs.workflow_yaml`, covered further in test_run_snapshot.py);
- run logs (`run_logs`, with legacy `log.jsonl` fallback);
- the declared artifacts restored into a recreated workspace on rerun/resume.
"""
from __future__ import annotations

import io
import json
import sys
import unittest
import uuid
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, wait_until, write_workflow  # noqa: E402

from clearflight import logstore  # noqa: E402
from clearflight.engine import Engine, get_engine  # noqa: E402
from clearflight.repositories.artifacts import ArtifactRepository  # noqa: E402
from clearflight.schema import load_workflow_file  # noqa: E402
from clearflight.services.runs import RunService  # noqa: E402


def _suffix() -> str:
    return uuid.uuid4().hex[:8]


class TestRunLogsInPostgres(unittest.TestCase):
    def _run(self) -> tuple[str, str]:
        tag = _suffix()
        wf_name = f"log-db-{tag}"
        marker = f"log-marker-{tag}"
        path = write_workflow(f"""
name: {wf_name}
stages:
  - name: s1
    steps:
      - name: say
        module: shell
        args: {{cmd: "echo {marker}"}}
""")
        wf = load_workflow_file(path)
        run = Engine(settings=SETTINGS, repos=repos()).run_sync(wf)
        wait_until(lambda: (repos().runs.get(run["id"]) or {}).get("status") in
                   ("success", "failed"))
        return run["id"], marker

    def test_logs_visible_without_local_file_and_filters_limit(self):
        run_id, marker = self._run()
        run = repos().runs.get(run_id)
        self.assertEqual(run["status"], "success", run.get("message"))
        items = logstore.read_all(run_id, repos=repos())
        self.assertTrue(any(marker in (r.get("message") or "") for r in items))
        # No local log.jsonl is required for new runs: the canonical store is PostgreSQL.
        Path(SETTINGS.run_dir(run_id), "log.jsonl").unlink(missing_ok=True)
        items = logstore.read_all(run_id, repos=repos())
        self.assertTrue(any(marker in (r.get("message") or "") for r in items))
        # stage/step filters and tail limit still work on the DB rows
        filtered = logstore.read_all(run_id, repos=repos(), stage="s1", step="say")
        self.assertTrue(filtered)
        self.assertTrue(all(r.get("step") == "say" for r in filtered))
        with repos().pool.acquire() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM run_logs WHERE run_id=%s", (run_id,)).fetchone()["c"]
        self.assertGreater(count, 1)
        tail = logstore.read_all(run_id, repos=repos(), limit=1)
        self.assertEqual(len(tail), 1)

    def test_purge_removes_database_rows_and_legacy_file(self):
        run_id, _ = self._run()
        legacy = SETTINGS.run_dir(run_id) / "log.jsonl"
        legacy.write_text('{"ts":"x","level":"info","message":"old"}\n', encoding="utf-8")
        logstore.purge(run_id, repos=repos(), settings=SETTINGS)
        with repos().pool.acquire() as conn:
            n = conn.execute(
                "SELECT COUNT(*) AS c FROM run_logs WHERE run_id=%s", (run_id,)).fetchone()["c"]
        self.assertEqual(n, 0)
        self.assertFalse(legacy.exists())

    def test_legacy_log_file_still_readable_when_no_db_rows(self):
        run_id = f"legacy{uuid.uuid4().hex[:8]}"
        repos().runs.create(run_id, "legacy-wf", "", {}, "local")
        path = SETTINGS.run_dir(run_id) / "log.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "ts": "2026-01-01T00:00:00+00:00", "level": "info",
            "message": "from the old file", "stage": "s",
        }) + "\n", encoding="utf-8")
        items = logstore.read_all(run_id, repos=repos())
        self.assertEqual([r.get("message") for r in items], ["from the old file"])


class TestWorkspaceRestore(unittest.TestCase):
    def test_rerun_on_missing_workspace_restores_declared_artifacts(self):
        tag = _suffix()
        wf_name = f"restore-{tag}"
        content = f"artifact-{tag}"
        path = write_workflow(f"""
name: {wf_name}
stages:
  - name: build
    steps:
      - name: make
        module: shell
        args: {{cmd: "echo {content} > dist.txt"}}
        artifacts:
          - {{name: dist, path: "dist.txt"}}
  - name: verify
    needs: [build]
    steps:
      - name: check
        module: shell
        args: {{cmd: "cat dist.txt"}}
""")
        wf = load_workflow_file(path)
        engine = Engine(settings=SETTINGS, repos=repos())
        run = engine.run_sync(wf)
        self.assertEqual(run["status"], "success", run.get("message"))
        run_id = run["id"]
        ws = Path(SETTINGS.workspace_dir(run_id))
        self.assertTrue((ws / "dist.txt").is_file())

        # Simulate the rerun landing on an instance whose local workspace is missing.
        import shutil
        shutil.rmtree(ws)
        svc = RunService(repos=repos(), settings=SETTINGS)
        out = svc.rerun(run_id, "verify", "check", mode="only")
        self.assertTrue(out["accepted"])
        wait_until(lambda: not get_engine().is_active(run_id))
        run = repos().runs.get(run_id)
        self.assertEqual(run["status"], "success", run.get("message"))
        self.assertTrue((ws / "dist.txt").is_file())
        rows = repos().steps.list_by_run(run_id)
        check = next(r for r in rows if r["name"] == "check")
        self.assertEqual(check["status"], "success", check.get("message"))
        self.assertIn(content, check.get("stdout") or "")

    def test_artifact_repository_restores_from_gcs_like_store(self):
        run_id = f"rest-gcs-{uuid.uuid4().hex[:8]}"
        repos().runs.create(run_id, "wf", "", {}, "local")
        repos().artifacts.add(
            run_id=run_id, rel_path="build/step/dist.txt", name="dist.txt",
            size=4, sha256="x", kind="text", stage_id=None, step_id=None)

        class _FakeBlob:
            def __init__(self, data):
                self.data = data

            def open(self, mode="rb"):
                return io.BytesIO(self.data)

        class _FakeBucket:
            def __init__(self, data):
                self.data = data

            def blob(self, key):
                self.assert_key = key
                return _FakeBlob(self.data)

        settings = replace(SETTINGS, artifact_store="gcs", gcs_bucket="bucket",
                           gcs_prefix="")
        repo = ArtifactRepository(repos().pool, settings)
        repo.store._bucket = _FakeBucket(b"gcs-data")

        target = Path(SETTINGS.workspace_dir(run_id))
        import shutil
        shutil.rmtree(target, ignore_errors=True)
        restored = repo.restore_to_workspace(run_id, target)
        self.assertEqual(restored, ["dist.txt"])
        self.assertEqual((target / "dist.txt").read_text(encoding="utf-8"), "gcs-data")


if __name__ == "__main__":
    unittest.main()
