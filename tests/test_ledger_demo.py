"""The bundled demo ledger, exercised end to end against a CI/CD run the engine produced.

`examples/ledger-templates/springboot-cicd.json` is the template the demo application ships with:
one ledger for its CI/CD pipeline, meant to *show* the feature rather than to be a minimal sample.
That makes it a fixture with two jobs, and both are tested here:

* it must stay a complete demonstration -- every source, several formats, both fallbacks, an
  emphasised field -- or "the demo covers the feature" stops being true the first time somebody
  trims it;
* it must actually resolve against the records a CI/CD run leaves behind. A field list that reads
  well but points at a key nobody writes shows a page full of dashes, which is worse than no demo.

The run in `DemoRunTest` is a real one: the engine executes a workflow shaped like the demo
pipeline (a pinned commit, an approval gate with four input types, a collected `dist/`, a step
report), the gate is released through `submit_inputs`, and then the ledger is read through the
same service the API uses.
"""
from __future__ import annotations

import json
import sys
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, wait_until, write_workflow  # noqa: E402

from clearflight.engine import Engine  # noqa: E402
from clearflight.schema import load_workflow_file  # noqa: E402
from clearflight.services.ledger_templates import (  # noqa: E402
    SOURCES, LedgerTemplateService, validate_schema,
    )

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "examples" / "ledger-templates" / "springboot-cicd.json"


def _fixture() -> dict:
    return json.loads(DEMO.read_text(encoding="utf-8"))


# A CI/CD pipeline with the same shape as the demo one, small enough to run in a second: a pinned
# commit in `checkout`, a four-field approval gate, `dist/` produced and collected, one step report,
# one release note. The names are the ones the demo template refers to.
WORKFLOW = """
name: springboot-cicd
trigger: auto
description: CI/CD shape used by the demo ledger
vars:
  app_name: demo-service
stages:
  - name: checkout
    steps:
      - name: pin-rev
        module: set_fact
        args:
          git_rev: "e6874d8b2def12c546b6b86bda70b4672717a334"
  - name: approval
    needs: [checkout]
    steps:
      - name: release_approval
        module: debug
        trigger: manual
        inputs:
          - {key: change_ticket, label: Change ticket, type: string, required: true,
             default: "CHG-20261212"}
          - {key: strategy, label: Strategy, type: choice,
             choices: [rolling, blue-green], default: blue-green}
          - {key: canary_percent, label: Canary, type: number, default: 25}
          - {key: go_prod, label: Continue to production, type: bool, default: true}
        args: {msg: "approved"}
  - name: package-release
    needs: [approval]
    steps:
      - name: release-archive
        module: shell
        args:
          cmd: "mkdir -p dist && echo sums > dist/SHA256SUMS && echo banner > dist/BANNER.txt"
    artifacts: ["dist/*"]
  - name: report
    needs: [package-release]
    steps:
      - name: write-report
        module: copy
        args:
          dest: "clearflight.report.json"
          content: |
            {"schema": "clearflight.report/v1", "summary": "ready", "fields": [
              {"key": "version", "label": "Version", "value": "9.9.9", "status": "green",
               "format": "code"},
              {"key": "tests", "label": "Tests", "value": "13 passed", "status": "green"},
              {"key": "health", "label": "Health", "value": "HTTP 200 in 18ms", "status": "green"},
              {"key": "source", "label": "Source", "value": "2734B", "status": "green"},
              {"key": "image", "label": "Image", "value": "demo-service:9.9.9", "status": "green"},
              {"key": "endpoint", "label": "Endpoint", "value": "http://127.0.0.1:18091/",
               "status": "green", "format": "link"}]}
        artifacts: ["clearflight.report.json"]
  - name: release
    needs: [report]
    steps:
      - name: note
        module: copy
        args: {dest: "RELEASE.md", content: "# demo-service 9.9.9"}
    artifacts: ["RELEASE.md"]
"""


class DemoTemplateTest(unittest.TestCase):
    """The fixture itself: valid, and a full demonstration rather than a minimal one."""

    def test_it_validates(self) -> None:
        body = _fixture()
        sections, fields = validate_schema(body["sections"], body["fields"])
        self.assertEqual(len(sections), 4, "the demo shows four cards")
        self.assertGreaterEqual(len(fields), 20)
        self.assertEqual(body["workflow"], "springboot-cicd")

    def test_it_uses_every_source_a_release_sheet_needs(self) -> None:
        """Six of the seven sources. `literal` is deliberately absent: a footnote explaining the
        feature belongs in the docs, not in a sheet somebody reads at 3am."""
        body = _fixture()
        _, fields = validate_schema(body["sections"], body["fields"])
        self.assertEqual({f["source"] for f in fields}, set(SOURCES) - {"literal"},
                         "the demo ledger must touch every source it is meant to show")

    def test_it_shows_the_parts_of_the_feature_that_are_easy_to_miss(self) -> None:
        body = _fixture()
        _, fields = validate_schema(body["sections"], body["fields"])
        self.assertTrue(any(f.get("emphasis") for f in fields), "one field is drawn larger")
        self.assertTrue(any(f.get("width") == "full" for f in fields), "one field spans the card")
        fallbacks = {f.get("fallback") for f in fields}
        self.assertIn("hide", fallbacks, "a field that disappears when the run never wrote it")
        formats = {f["format"] for f in fields}
        self.assertTrue({"status", "duration", "bytes", "link", "code"} <= formats, formats)
        self.assertTrue(all(f.get("help") is None or len(f["help"]) <= 200 for f in fields))


class DemoRunTest(unittest.TestCase):
    """Every field of the demo template resolves on a run this engine actually executed."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = f"ledgerrun-{uuid.uuid4().hex[:8]}"
        cls.workflow = "springboot-cicd"      # the name the fixture is bound to
        Engine(settings=SETTINGS, repos=repos())
        wf = load_workflow_file(write_workflow(WORKFLOW, name="ledger-demo-ci"))
        engine = Engine(settings=SETTINGS, repos=repos())
        cls.run_id = engine.submit(wf, application_id=cls.app, auto_approve_manual=False,
                                   actor="release-bot")

        wait_until(lambda: cls._step_status("release_approval") == "manual", timeout=30)
        engine.submit_inputs(cls.run_id, "approval", "release_approval",
                             {"change_ticket": "CHG-20261212", "strategy": "blue-green",
                              "canary_percent": 25, "go_prod": True}, by="release-bot")
        wait_until(lambda: not engine.is_active(cls.run_id), timeout=60)

        body = _fixture()
        cls.svc = LedgerTemplateService(repos(), SETTINGS, cls.app)
        cls.svc.create("springboot-cicd-" + cls.app[-6:], cls.workflow,
                       display=body["display"], description=body["description"],
                       sections=body["sections"], fields=body["fields"])

    @classmethod
    def tearDownClass(cls) -> None:
        repos().runs.delete(cls.run_id)

    @staticmethod
    def _step_status(step: str) -> str:
        for row in repos().steps.list_by_run(DemoRunTest.run_id):
            if row["name"] == step:
                return row["status"]
        return ""

    def _fields(self) -> dict:
        data = self.svc.resolve(self.run_id)
        self.assertIsNotNone(data["template"], "the run lost its template")
        return {f["key"]: f for section in data["sections"] for f in section["fields"]}, data

    def test_the_run_finished_with_the_gate_approved(self) -> None:
        run = repos().runs.get(self.run_id)
        self.assertEqual(run["status"], "success", run.get("message"))

    def test_no_field_is_empty(self) -> None:
        fields, data = self._fields()
        self.assertEqual(len(fields), 23)
        missing = {k: f["status"] for k, f in fields.items() if f["status"] != "ok"}
        self.assertEqual(missing, {}, f"the demo would draw dashes for: {missing}")
        self.assertEqual(data["warnings"], [])

    def test_the_sections_are_the_cards_the_demo_declares(self) -> None:
        data = self.svc.resolve(self.run_id)
        self.assertEqual([s["label"] for s in data["sections"]],
                         ["Release", "Pipeline", "Quality", "Artifacts"])
        self.assertTrue(all(s["fields"] for s in data["sections"]))

    def test_an_input_field_reads_the_form_that_was_submitted(self) -> None:
        fields, _ = self._fields()
        self.assertEqual(fields["ticket"]["value"], "CHG-20261212")
        self.assertEqual(fields["strategy"]["value"], "blue-green")
        self.assertEqual(fields["canary"]["value"], 25)
        self.assertEqual(fields["go_prod"]["value"], True)
        self.assertIn("approval/release_approval", fields["ticket"]["origin"])

    def test_a_context_field_reads_the_step_that_pinned_it(self) -> None:
        fields, _ = self._fields()
        self.assertEqual(fields["commit"]["value"],
                         "e6874d8b2def12c546b6b86bda70b4672717a334")
        self.assertEqual(fields["commit"]["origin"], "checkout/pin-rev")

    def test_a_report_field_copies_the_value_and_the_light(self) -> None:
        fields, _ = self._fields()
        self.assertEqual(fields["version"]["display"], "9.9.9")
        self.assertEqual(fields["tests"]["display"], "13 passed")
        self.assertEqual(fields["tests_light"]["value"], "green")
        self.assertEqual(fields["tests_light"]["format"], "status",
                         "picking a report's status must force the status renderer")
        self.assertEqual(fields["endpoint"]["format"], "link")

    def test_artifact_fields_read_metadata_only(self) -> None:
        fields, _ = self._fields()
        self.assertIn("SHA256SUMS", fields["checksums"]["display"])
        self.assertGreater(fields["checksums_size"]["value"], 0)
        self.assertEqual(fields["dist_count"]["value"], 2)
        self.assertEqual(len(fields["dist_files"]["value"]), 2)
        self.assertTrue(all("path" in item and "size" in item
                            for item in fields["dist_files"]["value"]))
        self.assertIn("RELEASE.md", fields["release_note"]["display"])

    def test_run_and_var_fields_come_from_the_run_row(self) -> None:
        fields, _ = self._fields()
        self.assertEqual(fields["status"]["value"], "success")
        self.assertEqual(fields["actor"]["value"], "release-bot")
        self.assertGreater(fields["duration"]["value"], 0)
        self.assertEqual(fields["app"]["value"], "demo-service")
        self.assertEqual(fields["pipeline_name"]["value"], "springboot-cicd")

    def test_the_markdown_export_carries_the_same_values(self) -> None:
        md = self.svc.export_markdown(self.svc.resolve(self.run_id))
        self.assertIn("## Release", md)
        self.assertIn("| Version | 9.9.9 |", md)
        self.assertIn("CHG-20261212", md)

    def test_a_draft_preview_shows_the_declared_fallbacks(self) -> None:
        """A pipeline that has never run: every value is missing, which is when a fallback earns
        its keep. (With a run available the preview uses it as the sample, by design.)"""
        body = _fixture()
        data = self.svc.preview(self.workflow + "-never-ran", body["sections"], body["fields"])
        fields = {f["key"]: f for s in data["sections"] for f in s["fields"]}
        self.assertTrue(all(f["status"] == "missing" for f in fields.values()))
        self.assertEqual(fields["canary"]["fallback"], "pending approval")
        self.assertEqual(fields["release_note"]["fallback"], "hide")


if __name__ == "__main__":
    unittest.main()
