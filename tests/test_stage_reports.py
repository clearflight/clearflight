"""Stage reports: field-level RAG lights on the release ledger (2.11.0).

The contract worth pinning, in order of how expensive it would be to get wrong:

* a broken report never fails a build — bad JSON, wrong schema, oversized file all degrade
  to "no report";
* a rerun that drops the report deletes the old row (a stale green light lies about a check
  that did not run this time);
* the list payload carries label + status only, in declared order, including fields without
  a verdict (hollow dots keep the columns aligned);
* the detail payload carries values.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, write_workflow  # noqa: E402

from clearflight import artifacts as artifacts_mod  # noqa: E402
from clearflight import reports  # noqa: E402
from clearflight.engine import Engine  # noqa: E402
from clearflight.schema import load_workflow_file  # noqa: E402
from clearflight.repositories.step_reports import lights_of  # noqa: E402
from clearflight.services.releases import ReleaseService  # noqa: E402
from clearflight.services.runs import RunService  # noqa: E402

APP = "default"


def _doc(**over) -> str:
    data = {
        "schema": "clearflight.report/v1",
        "summary": "3/6 pods ready",
        "fields": [
            {"key": "version", "label": "Version", "value": "2.11.0", "status": "green"},
            {"key": "replicas", "label": "Replicas", "value": "3/6 ready", "status": "amber"},
        ],
    }
    data.update(over)
    return json.dumps(data, ensure_ascii=False)


class TestParse(unittest.TestCase):
    def test_valid_document(self):
        got = reports.parse(_doc())
        self.assertIsNotNone(got)
        self.assertEqual(got["summary"], "3/6 pods ready")
        self.assertEqual([f["key"] for f in got["fields"]], ["version", "replicas"])
        self.assertEqual(got["fields"][1]["status"], "amber")

    def test_broken_json_is_ignored(self):
        self.assertIsNone(reports.parse("{not json"))

    def test_wrong_schema_is_ignored(self):
        self.assertIsNone(reports.parse(_doc(schema="clearflight.report/v2")))
        self.assertIsNone(reports.parse(json.dumps({"fields": []})))

    def test_fields_must_be_a_list(self):
        self.assertIsNone(reports.parse(_doc(fields={"a": 1})))

    def test_empty_fields_is_no_report(self):
        self.assertIsNone(reports.parse(_doc(fields=[])))

    def test_more_than_ten_fields_are_truncated(self):
        fields = [{"key": f"k{i}", "value": str(i)} for i in range(14)]
        got = reports.parse(_doc(fields=fields))
        self.assertEqual(len(got["fields"]), 10)
        self.assertEqual(got["fields"][9]["key"], "k9")

    def test_bad_field_is_dropped_others_survive(self):
        fields = [
            {"key": "ok", "value": "1"},
            {"key": "Bad Key", "value": "2"},          # uppercase + space
            {"key": "no-value"},                        # value is required
            {"key": "list", "value": [1, 2]},           # not a scalar
            {"key": "ok", "value": "duplicate"},        # duplicate key, first wins
            {"key": "after", "value": True},
        ]
        got = reports.parse(_doc(fields=fields))
        self.assertEqual([f["key"] for f in got["fields"]], ["ok", "after"])
        self.assertEqual(got["fields"][0]["value"], "1")
        self.assertEqual(got["fields"][1]["value"], "true")

    def test_unknown_status_and_format_fall_back(self):
        got = reports.parse(_doc(fields=[
            {"key": "a", "value": "1", "status": "yellow", "format": "html"},
        ]))
        self.assertEqual(got["fields"][0]["status"], "")
        self.assertEqual(got["fields"][0]["format"], "text")

    def test_label_defaults_to_key_and_is_clipped(self):
        got = reports.parse(_doc(fields=[
            {"key": "image", "value": "x"},
            {"key": "long", "value": "x", "label": "x" * 60},
        ]))
        self.assertEqual(got["fields"][0]["label"], "image")
        self.assertEqual(len(got["fields"][1]["label"]), 32)
        self.assertTrue(got["fields"][1]["label"].endswith("…"))


class _WithRun(unittest.TestCase):
    """A real run + stage, because stage_reports has two foreign keys."""

    run_id = ""
    stage_id = ""

    def setUp(self):
        # run ids are hex only (safe_run_id); 12 chars like the real ones
        self.run_id = f"{(id(self) * 7919) & 0xFFFFFFFFFFFF:012x}"
        self.stage_id = f"{self.run_id}-0-build"
        r = repos()
        r.runs.delete(self.run_id)
        r.runs.create(self.run_id, "wf.yml", "/tmp/wf.yml", {}, "local")
        r.stages.create(self.stage_id, self.run_id, "build", "Build", 0)

    def tearDown(self):
        repos().runs.delete(self.run_id)

    def _artifact_dir(self) -> Path:
        d = Path(SETTINGS.artifacts_dir(self.run_id)) / "build"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _write(self, text: str) -> list:
        """A record shaped like the one `artifacts.collect(capture=...)` returns.

        The file is still written -- that is what collection does -- but `ingest` must only
        use the captured text, never this copy.
        """
        d = self._artifact_dir()
        (d / reports.FILENAME).write_text(text, encoding="utf-8")
        return [{"name": reports.FILENAME, "rel_path": f"build/{reports.FILENAME}",
                 "captured": {"content": text, "size": len(text.encode("utf-8"))}}]

    def _rec(self, captured, name: str = reports.FILENAME, rel: str = "") -> dict:
        return {"name": name, "rel_path": rel or f"build/{name}", "captured": captured}


class TestIngest(_WithRun):
    def _stored(self):
        return repos().step_reports.list_by_run(self.run_id).get(self.stage_id)

    def test_stores_fields_and_summary(self):
        reports.ingest(self.run_id, self.stage_id, "", self._write(_doc()), repos())
        got = self._stored()
        self.assertEqual(got["summary"], "3/6 pods ready")
        self.assertEqual(len(got["fields"]), 2)

    def test_no_report_deletes_the_previous_one(self):
        reports.ingest(self.run_id, self.stage_id, "", self._write(_doc()), repos())
        self.assertIsNotNone(self._stored())
        # next run of the same stage produced nothing
        reports.ingest(self.run_id, self.stage_id, "", [], repos())
        self.assertIsNone(self._stored(), "a stale light must not survive a rerun")

    def test_oversized_file_is_ignored(self):
        reports.ingest(self.run_id, self.stage_id, "",
                       [self._rec({"too_large": True,
                                   "size": reports.MAX_FILE_BYTES + 10})], repos())
        self.assertIsNone(self._stored())

    def test_broken_json_still_deletes_the_old_row(self):
        reports.ingest(self.run_id, self.stage_id, "", self._write(_doc()), repos())
        reports.ingest(self.run_id, self.stage_id, "", self._write("{oops"), repos())
        self.assertIsNone(self._stored())

    def test_record_without_capture_is_ignored(self):
        """Collection without `capture=` is a wiring bug; it must not silently read the file."""
        d = self._artifact_dir()
        (d / reports.FILENAME).write_text(_doc(), encoding="utf-8")
        reports.ingest(self.run_id, self.stage_id, "",
                       [{"name": reports.FILENAME, "rel_path": f"build/{reports.FILENAME}"}],
                       repos())
        self.assertIsNone(self._stored(),
                          "a record without captured text must not fall back to the filesystem")

    def test_unreadable_capture_is_ignored(self):
        reports.ingest(self.run_id, self.stage_id, "", [self._rec({"unreadable": True})], repos())
        self.assertIsNone(self._stored())

    def test_uses_the_captured_text_not_the_file_on_disk(self):
        """The point of the change: what was read at collection time wins.

        A different instance cannot see this node's artifacts dir, so the only trustworthy
        copy is the one captured while the stage ran.
        """
        captured = _doc(summary="captured while running")
        d = self._artifact_dir()
        (d / reports.FILENAME).write_text(_doc(summary="stale copy on disk"), encoding="utf-8")
        reports.ingest(self.run_id, self.stage_id, "",
                       [self._rec({"content": captured, "size": len(captured)})], repos())
        self.assertEqual(self._stored()["summary"], "captured while running")

    def test_only_the_basename_matches(self):
        """`dist/clearflight.report.json` is the report; `report.json` is not."""
        reports.ingest(self.run_id, self.stage_id, "",
                       [self._rec({"content": _doc(), "size": 10}, name="report.json")], repos())
        self.assertIsNone(self._stored())

    def test_cascade_on_run_delete(self):
        reports.ingest(self.run_id, self.stage_id, "", self._write(_doc()), repos())
        repos().runs.delete(self.run_id)
        with repos().pool.acquire() as conn:
            n = conn.execute("SELECT COUNT(*) c FROM step_reports WHERE run_id=%s",
                             (self.run_id,)).fetchone()["c"]
        self.assertEqual(n, 0)


class TestArtifactCapture(unittest.TestCase):
    """`collect(capture=...)`: the report text leaves the filesystem inside the record.

    Everything here is about the multi-instance future: the artifacts dir under
    `data_dir/runs/<run>/artifacts` is node-local, so the process that ran the stage has to
    hand the content over instead of leaving a path for a later reader to chase.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.run_id = f"{(id(self) * 104729) & 0xFFFFFFFFFFFF:012x}"
        self.stage_id = f"{self.run_id}-0-build"
        r = repos()
        r.runs.delete(self.run_id)
        r.runs.create(self.run_id, "wf.yml", "/tmp/wf.yml", {}, "local")
        r.stages.create(self.stage_id, self.run_id, "build", "Build", 0)

    def tearDown(self):
        repos().runs.delete(self.run_id)
        shutil.rmtree(self.tmp, ignore_errors=True)
        shutil.rmtree(Path(SETTINGS.artifacts_dir(self.run_id)), ignore_errors=True)

    def _put(self, text: str, name: str = reports.FILENAME) -> None:
        d = self.tmp / "out"
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(text, encoding="utf-8")

    def _collect(self, capture):
        return artifacts_mod.collect(
            self.run_id, self.stage_id, None, ["out/*"], str(self.tmp), prefix="build",
            repos=repos(), settings=SETTINGS, capture=capture)

    def test_content_travels_on_the_record(self):
        self._put(_doc())
        rows = self._collect({reports.FILENAME: reports.MAX_FILE_BYTES})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["captured"]["content"], _doc())

    def test_not_listed_means_not_captured(self):
        self._put("plain", name="notes.txt")
        rows = self._collect({reports.FILENAME: reports.MAX_FILE_BYTES})
        self.assertNotIn("captured", rows[0], "only requested filenames are read")

    def test_no_capture_argument_changes_nothing(self):
        self._put(_doc())
        rows = self._collect(None)
        self.assertNotIn("captured", rows[0])
        self.assertTrue((Path(SETTINGS.artifacts_dir(self.run_id)) / rows[0]["rel_path"]).exists())

    def test_oversized_is_marked_not_read(self):
        self._put(_doc() + " " * 2048)
        rows = self._collect({reports.FILENAME: 1024})
        self.assertTrue(rows[0]["captured"].get("too_large"))

    def test_non_utf8_is_marked_unreadable(self):
        d = self.tmp / "out"
        d.mkdir(parents=True, exist_ok=True)
        (d / reports.FILENAME).write_bytes(b"\xff\xfe\x00bad")
        rows = self._collect({reports.FILENAME: reports.MAX_FILE_BYTES})
        self.assertTrue(rows[0]["captured"].get("unreadable"))

    def test_capture_is_not_a_database_column(self):
        """`captured` is caller payload; it must not leak into the artifacts row."""
        self._put(_doc())
        rows = self._collect({reports.FILENAME: reports.MAX_FILE_BYTES})
        self.assertNotIn("_capture", rows[0])
        stored = repos().artifacts.get(self.run_id, rows[0]["rel_path"])
        self.assertNotIn("captured", stored)


class TestProjection(_WithRun):
    def test_lights_keep_fields_without_a_verdict(self):
        reports.ingest(self.run_id, self.stage_id, "", self._write(_doc(fields=[
            {"key": "version", "label": "Version", "value": "1", "status": "green"},
            {"key": "endpoint", "label": "Endpoint", "value": "https://x"},
            {"key": "health", "label": "Health", "value": "ok", "status": "red"},
        ])), repos())
        report = repos().step_reports.list_by_run(self.run_id)[self.stage_id]
        lights = lights_of(report)
        self.assertEqual([x["label"] for x in lights], ["Version", "Endpoint", "Health"])
        self.assertEqual([x["status"] for x in lights], ["green", "", "red"])
        # The value rides along only for the hover tooltip; without it a dot says "Replicas" but
        # not "3/6 ready", and reading the number would need a click into the run.
        self.assertEqual([x["value"] for x in lights], ["1", "https://x", "ok"])

    def test_light_values_are_clipped_and_flattened(self):
        long = "a" * 200 + "\n" + "b" * 200
        lights = lights_of({"summary": "", "fields": [
            {"key": "k", "label": "Long value", "value": long, "status": "green"}]})
        self.assertLessEqual(len(lights[0]["value"]), 60)
        self.assertTrue(lights[0]["value"].endswith("…"))
        self.assertNotIn("\n", lights[0]["value"])

    def test_no_report_projects_to_none(self):
        self.assertIsNone(lights_of(None))
        self.assertIsNone(lights_of({"summary": "", "fields": []}))


class TestApiShape(_WithRun):
    """What the two endpoints actually return (service layer, no HTTP round trip)."""

    def setUp(self):
        super().setUp()
        r = repos()
        self.release_id = f"{(id(self) * 104729) & 0xFFFFFFFFFFFF:012x}"
        r.releases.create(
            release_id=self.release_id, component="api", version="2.11.0", env="prod",
            workflow="wf.yml", workflow_path="/tmp/wf.yml", run_id=self.run_id,
            params={}, application_id=APP,
        )
        reports.ingest(self.run_id, self.stage_id, "", self._write(_doc()), repos())

    def tearDown(self):
        with repos().pool.transaction() as conn:
            conn.execute("DELETE FROM releases WHERE id=%s", (self.release_id,))
        super().tearDown()

    def test_list_carries_lights_with_clipped_values(self):
        page = ReleaseService(repos(), SETTINGS, application_id=APP).list(limit=50)
        row = next(i for i in page["items"] if i["id"] == self.release_id)
        stage = next(s for s in row["stages"] if s["name"] == "build")
        lights = stage["report"]["lights"]
        self.assertEqual(len(lights), 2)
        self.assertEqual(lights[1], {"key": "replicas", "label": "Replicas", "status": "amber",
                                     "value": "3/6 ready"})

    def test_detail_carries_full_fields(self):
        got = RunService(repos(), SETTINGS, application_id=APP).detail(self.run_id)
        stage = next(s for s in got["stages"] if s["name"] == "build")
        self.assertEqual(stage["report"]["summary"], "3/6 pods ready")
        self.assertEqual(stage["report"]["fields"][0]["value"], "2.11.0")
        self.assertEqual(stage["report"]["fields"][0]["format"], "text")


REPORT_WF = """
name: rpt-e2e
stages:
  - name: deploy
    artifacts: ["out/clearflight.report.json"]
    steps:
      - name: write-report
        module: shell
        args:
          cmd: |
            mkdir -p out
            cat > out/clearflight.report.json <<'JSON'
            {"schema": "clearflight.report/v1", "summary": "5/5 pods ready",
             "fields": [{"key": "replicas", "label": "Replicas", "value": "5/5", "status": "green"},
                        {"key": "endpoint", "label": "Endpoint", "value": "https://x.example.com"}]}
            JSON
"""

NO_REPORT_WF = """
name: rpt-e2e-none
stages:
  - name: deploy
    steps:
      - {name: noop, module: debug, args: {msg: hi}}
"""


class TestEngineIntegration(unittest.TestCase):
    """The wiring is what unit tests cannot prove: a real run must end up with a row, and a run
    without the file must not. Everything else (parsing rules) is covered above."""

    def _run(self, text, name):
        wf = load_workflow_file(write_workflow(text, name=name))
        engine = Engine(backend="local", settings=SETTINGS, repos=repos())
        try:
            return engine.run_sync(wf)
        finally:
            engine.shutdown()

    def test_run_records_the_report(self):
        run = self._run(REPORT_WF, "rpt-e2e")
        self.assertEqual(run["status"], "success", run.get("message"))
        stage = repos().stages.list_by_run(run["id"])[0]
        stored = repos().step_reports.list_by_run(run["id"])[stage["id"]]
        self.assertEqual(stored["summary"], "5/5 pods ready")
        self.assertEqual([f["status"] for f in stored["fields"]], ["green", ""])

    def test_run_without_report_writes_nothing(self):
        run = self._run(NO_REPORT_WF, "rpt-e2e-none")
        self.assertEqual(run["status"], "success", run.get("message"))
        self.assertEqual(repos().step_reports.list_by_run(run["id"]), {})

    def test_the_row_survives_losing_the_artifacts_dir(self):
        """Multi-instance in miniature: the reader cannot see the producer's disk.

        Collection is wrapped so the whole artifacts dir is deleted between `collect` and
        `ingest` -- exactly the situation of a second instance, which never had those files.
        The report must still land, because its text travelled in memory.
        """
        original = artifacts_mod.collect

        def collect_then_wipe(*args, **kwargs):
            rows = original(*args, **kwargs)
            if rows:
                shutil.rmtree(Path(SETTINGS.artifacts_dir(rows[0]["run_id"])),
                              ignore_errors=True)
            return rows

        with mock.patch.object(artifacts_mod, "collect", collect_then_wipe):
            run = self._run(REPORT_WF, "rpt-e2e-wipe")

        self.assertEqual(run["status"], "success", run.get("message"))
        stage = repos().stages.list_by_run(run["id"])[0]
        stored = repos().step_reports.list_by_run(run["id"])[stage["id"]]
        self.assertEqual(stored["summary"], "5/5 pods ready",
                         "the report must not depend on the artifacts dir still existing")
        self.assertFalse(Path(SETTINGS.artifacts_dir(run["id"])).exists(),
                         "the test is only meaningful if the dir really is gone")


STEP_REPORT_WF = """
name: rpt-step
trigger: auto
stages:
  - name: deploy
    steps:
      - name: build
        module: shell
        artifacts: ["out/clearflight.report.json"]
        args:
          cmd: |
            mkdir -p out
            cat > out/clearflight.report.json <<'JSON'
            {"schema": "clearflight.report/v1", "summary": "build ok",
             "fields": [{"key": "image", "label": "Image", "value": "v1", "status": "green"},
                        {"key": "replicas", "label": "Replicas", "value": "1/3", "status": "amber"}]}
            JSON
      - name: approve
        module: debug
        trigger: manual
        needs: [build]
        args: {msg: hold}
"""


class TestStepLevelReports(unittest.TestCase):
    """The report belongs to the step that produced it, not to the stage.

    The behaviour this pins is the reason the table was rebuilt: a build check finishes, an
    approval gate holds the next step for however long a human takes, and the light must
    already be visible while that gate is still closed. Under the old stage-level row it was
    written only after the last step returned -- i.e. after the approval.
    """

    def test_light_exists_while_the_next_step_waits_for_approval(self):
        wf = load_workflow_file(write_workflow(STEP_REPORT_WF, name="rpt-step-early"))
        engine = Engine(backend="local", settings=SETTINGS, repos=repos())
        try:
            run_id = engine.submit(wf)
            rows = {}
            for _ in range(150):
                rows = repos().step_reports.list_by_run(run_id)
                # Wait for the gate to actually be parked, not just for the report row:
                # the drive thread writes the report when `build` collects its artifact,
                # and creates the `approve` step row a beat later -- triggering inside
                # that window races the engine and loses on a loaded machine.
                parked = any(s["name"] == "approve" and s["status"] == "waiting"
                             for s in repos().steps.list_by_run(run_id))
                if rows and parked:
                    break
                time.sleep(0.1)
            stage = repos().stages.list_by_run(run_id)[0]
            self.assertIn(stage["id"], rows,
                          "build has finished but the gate is still parked, so the lights must already exist")
            self.assertEqual(rows[stage["id"]]["fields"][0]["value"], "v1")
            self.assertIn(repos().runs.get(run_id)["status"],
                          ("pending", "running", "waiting"),
                          "the run must still be in flight: the gate is holding it")
            with repos().pool.acquire() as conn:
                owners = [r["step_id"] for r in conn.execute(
                    "SELECT step_id FROM step_reports WHERE run_id=%s", (run_id,))]
            self.assertTrue(owners and all(owners), "must be a step-level row, not step_id=''")
            self.assertTrue(engine.trigger_step(run_id, "deploy", "approve"))
        finally:
            engine.shutdown()
            engine.pool.shutdown(wait=True)

    def test_fields_merge_in_step_order_and_later_wins(self):
        """Two steps report the same key; the ledger keeps one dot in the first position.

        Position stability is the point: "the third dot is the image" must not depend on
        which step happened to write last.
        """
        run_id = f"{(id(self) * 31337) & 0xFFFFFFFFFFFF:012x}"
        stage_id = f"{run_id}-0-deploy"
        r = repos()
        r.runs.delete(run_id)
        r.runs.create(run_id, "wf.yml", "/tmp/wf.yml", {}, "local")
        r.stages.create(stage_id, run_id, "deploy", "Deploy", 0)
        r.steps.create(f"{stage_id}-0-build", run_id, stage_id, "build", "shell", {}, 0)
        r.steps.create(f"{stage_id}-1-release", run_id, stage_id, "release", "shell", {}, 1)
        try:
            r.step_reports.upsert(run_id, stage_id, f"{stage_id}-0-build", "build ok", [
                {"key": "image", "label": "Image", "value": "v1", "status": "green"},
                {"key": "replicas", "label": "Replicas", "value": "1/3", "status": "amber"},
            ])
            r.step_reports.upsert(run_id, stage_id, f"{stage_id}-1-release", "", [
                {"key": "image", "label": "Image", "value": "v2", "status": "green"},
            ])
            got = r.step_reports.list_by_run(run_id)[stage_id]
            self.assertEqual([f["key"] for f in got["fields"]], ["image", "replicas"])
            self.assertEqual(got["fields"][0]["value"], "v2", "later step wins on the same key")
            self.assertEqual(got["summary"], "build ok")
        finally:
            r.runs.delete(run_id)

    def test_stage_level_row_is_ordered_last(self):
        """A report declared on `stage.artifacts` overrides what the steps said."""
        run_id = f"{(id(self) * 31337 + 7) & 0xFFFFFFFFFFFF:012x}"
        stage_id = f"{run_id}-0-deploy"
        r = repos()
        r.runs.delete(run_id)
        r.runs.create(run_id, "wf.yml", "/tmp/wf.yml", {}, "local")
        r.stages.create(stage_id, run_id, "deploy", "Deploy", 0)
        r.steps.create(f"{stage_id}-0-build", run_id, stage_id, "build", "shell", {}, 0)
        try:
            r.step_reports.upsert(run_id, stage_id, f"{stage_id}-0-build", "", [
                {"key": "image", "label": "Image", "value": "step"},
                {"key": "extra", "label": "Extra", "value": "only-in-step"},
            ])
            r.step_reports.upsert(run_id, stage_id, "", "", [
                {"key": "image", "label": "Image", "value": "stage"},
            ])
            got = r.step_reports.list_by_run(run_id)[stage_id]
            self.assertEqual(got["fields"][0]["value"], "stage")
            self.assertEqual([f["key"] for f in got["fields"]], ["image", "extra"])
        finally:
            r.runs.delete(run_id)

    def test_deleting_one_step_row_leaves_the_others(self):
        run_id = f"{(id(self) * 31337 + 11) & 0xFFFFFFFFFFFF:012x}"
        stage_id = f"{run_id}-0-deploy"
        r = repos()
        r.runs.delete(run_id)
        r.runs.create(run_id, "wf.yml", "/tmp/wf.yml", {}, "local")
        r.stages.create(stage_id, run_id, "deploy", "Deploy", 0)
        r.steps.create(f"{stage_id}-0-build", run_id, stage_id, "build", "shell", {}, 0)
        r.steps.create(f"{stage_id}-1-release", run_id, stage_id, "release", "shell", {}, 1)
        try:
            for step_id, key in ((f"{stage_id}-0-build", "a"), (f"{stage_id}-1-release", "b")):
                r.step_reports.upsert(run_id, stage_id, step_id, "", [
                    {"key": key, "label": key, "value": key}])
            r.step_reports.delete(run_id, stage_id, f"{stage_id}-0-build")
            got = r.step_reports.list_by_run(run_id)[stage_id]
            self.assertEqual([f["key"] for f in got["fields"]], ["b"],
                             "rerunning one step must not clear another step's light")
        finally:
            r.runs.delete(run_id)


if __name__ == "__main__":
    unittest.main()
