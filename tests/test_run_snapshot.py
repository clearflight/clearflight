"""Per-run workflow snapshot: editing the source yml must not affect runs already started.

Covers every read path of "looking back at this run":
- at submit time write run_dir/workflow.yml and record sha256 / rev;
- the manual gate input spec (`input_forms` / `step_inputs_spec`) reads the snapshot;
- rerun (`_rerun_context`) reads the snapshot;
- when the snapshot is missing, fall back to the source (backwards compatible, so old runs do
  not become unusable).
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, wait_until, write_workflow  # noqa: E402

WF = """
name: snap-wf
stages:
  - name: build
    steps:
      - {name: echo, module: command, args: {cmd: "echo hi"}}
"""

# Changed version: renamed step plus an extra manual gate with inputs.
# Only used by cases that "change the source but never run it" -- a gate with inputs waits
# forever for a submission, so running it would hang.
WF_CHANGED = """
name: snap-wf
stages:
  - name: build
    steps:
      - {name: echo2, module: command, args: {cmd: "echo changed"}}
  - name: approve
    needs: [build]
    steps:
      - name: gate
        module: command
        args: {cmd: "echo gate"}
        trigger: manual
        inputs:
          - {key: go, label: whether to continue, type: bool}
"""

# Another changed version: only the step is renamed, safe to execute (verifies that "later
# runs pick up new content")
WF_RENAMED = """
name: snap-wf
stages:
  - name: build
    steps:
      - {name: echo2, module: command, args: {cmd: "echo renamed"}}
"""


# Written once at module level: if each subclass ran setUpClass it would write several
# workflows with the same name and `load("snap-wf")` would only take the first in sort order --
# then "editing the source" would not touch the one actually loaded.
PATH = write_workflow(WF, name="snap-wf")


class SnapshotTestCase(unittest.TestCase):
    path = PATH

    @classmethod
    def setUpClass(cls):
        from clearflight.services.runs import RunService

        cls.svc = RunService(repos(), application_id="default")

    def setUp(self):
        Path(self.path).write_text(WF, encoding="utf-8")

    def tearDown(self):
        Path(self.path).write_text(WF, encoding="utf-8")

    def _run(self) -> str:
        created = self.svc.create("snap-wf", params={})
        run_id = created["id"]
        wait_until(lambda: (repos().runs.get(run_id) or {}).get("status")
                   if (repos().runs.get(run_id) or {}).get("status")
                   not in ("pending", "running") else None)
        return run_id


class TestSnapshotWritten(SnapshotTestCase):
    def test_snapshot_file_and_sha_recorded(self):
        run_id = self._run()
        run = repos().runs.get(run_id)
        self.assertEqual(run["status"], "success", run.get("message"))

        self.assertEqual(repos().runs.workflow_text(run_id), WF,
                         "submitting must persist the workflow yml in the database")
        snap = SETTINGS.run_dir(run_id) / "workflow.yml"
        self.assertTrue(snap.exists(), "the local cache snapshot is still written")
        self.assertEqual(snap.read_text(encoding="utf-8"), WF)

        import hashlib
        expect = hashlib.sha256(WF.encode("utf-8")).hexdigest()
        self.assertEqual(run["workflow_sha256"], expect)
        # A local source has no rev (only a configured git repo has one)
        self.assertEqual(run["workflow_rev"], "")

    def test_snapshot_api_returns_original_text(self):
        run_id = self._run()
        data = self.svc.snapshot(run_id)
        self.assertIsNotNone(data)
        self.assertEqual(data["content"], WF)
        self.assertTrue(data["sha256"])
        self.assertTrue(data["has_snapshot"])

    def test_snapshot_missing_for_unknown_run(self):
        # A well-formed but non-existent run_id (safe_run_id rejects non-hex input)
        self.assertIsNone(self.svc.snapshot("deadbeefcafe"))


class TestSourceChangeDoesNotAffectRun(SnapshotTestCase):
    """Core requirement: after the source yml changes, a started run sees the same definition."""

    def test_input_spec_comes_from_snapshot(self):
        run_id = self._run()
        # Switch to the "one manual input gate" version
        Path(self.path).write_text(WF_CHANGED, encoding="utf-8")

        # The snapshot has no inputs, so the form must be empty -- reading the source would
        # conjure up an extra gate
        self.assertEqual(self.svc.input_forms(run_id), [])
        self.assertEqual(self.svc.step_inputs_spec(run_id, "approve", "gate"), [])

    def test_rerun_uses_snapshot(self):
        run_id = self._run()
        Path(self.path).write_text(WF_CHANGED, encoding="utf-8")

        # In the snapshot the step is still called echo; reading the source would not find it
        # and the rerun would be blocked with a 404
        plan = self.svc.rerun_plan(run_id, "build", "echo")
        self.assertEqual(plan["target"], {"stage": "build", "step": "echo"})

        # Conversely: a step newly added to the source does not exist in the snapshot, so
        # rerunning it must report not found
        with self.assertRaises(Exception) as ctx:
            self.svc.rerun_plan(run_id, "build", "echo2")
        self.assertIn("echo2", str(ctx.exception))

    def test_new_run_picks_up_new_content(self):
        """The snapshot pins one run only; later runs still pick up new content."""
        first = self._run()
        Path(self.path).write_text(WF_RENAMED, encoding="utf-8")
        second = self._run()
        self.assertNotEqual(
            repos().runs.get(first)["workflow_sha256"],
            repos().runs.get(second)["workflow_sha256"],
            "the two runs have different content, so the sha256 must differ")


class TestFallbackWithoutSnapshot(SnapshotTestCase):
    """The authoritative snapshot lives in runs.workflow_yaml; deleting the local cache file
    must not lose it. A legacy row with an empty column still falls back to the source."""

    def test_removing_local_file_keeps_db_snapshot(self):
        run_id = self._run()
        Path(SETTINGS.run_dir(run_id) / "workflow.yml").unlink()
        data = self.svc.snapshot(run_id)
        self.assertIsNotNone(data)
        self.assertEqual(data["content"], WF)
        self.assertEqual(self.svc.step_inputs_spec(run_id, "build", "echo"), [])

    def test_legacy_row_without_db_snapshot_falls_back_to_source(self):
        run_id = self._run()
        # Simulate a run written before migration m0013 (content only in the local cache).
        with repos().pool.transaction() as conn:
            conn.execute("UPDATE runs SET workflow_yaml='' WHERE id=%s", (run_id,))
        Path(SETTINGS.run_dir(run_id) / "workflow.yml").unlink()
        self.assertIsNone(self.svc.snapshot(run_id))
        # The source still yields the definition (the source is still WF at this point)
        self.assertEqual(self.svc.step_inputs_spec(run_id, "build", "echo"), [])


if __name__ == "__main__":
    unittest.main()
