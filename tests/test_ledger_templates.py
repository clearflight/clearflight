"""Run ledger templates: schema validation, matching, resolution and export.

The contract under test:

* a template is one schema per (application, workflow) -- a second one is a 409, never a
  silent "which one wins";
* validation is structural and semantic: an unknown `run` field, a `pick` on a source that
  does not use one, an `input` without its gate, a `..` in a ref -- all 422 with a `loc`;
* resolution reads records that already exist (run row, `run_contexts`, `artifacts`,
  `step_reports`) and never writes;
* a missing value is a normal state: `status=missing` plus a warning, not a failed page;
* the Markdown export is the audit-trail form and escapes table syntax.
"""
from __future__ import annotations

import sys
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, write_workflow  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from clearflight.api.app import create_app  # noqa: E402
from clearflight.services.errors import Conflict, FieldValidation, NotFound  # noqa: E402
from clearflight.services.ledger_templates import (  # noqa: E402
    LedgerTemplateService, parse_yaml, validate_schema,
    )

WORKFLOW = """
name: ledger-wf
vars:
  app_name: pay
  channel: stable
stages:
  - name: build
    steps:
      - {name: bump, module: shell, args: {cmd: "echo 1.4.2"}}
      - {name: image, module: shell, args: {cmd: "echo image"}}
  - name: release
    needs: [build]
    steps:
      - {name: approve, module: shell, args: {cmd: "echo ok"}, trigger: manual}
    artifacts: ["dist/**"]
"""

PASSWORD = "CorrectHorse9"


def field(key: str, source: str = "context", **kw):
    item = {"key": key, "label": key.replace("_", " ").title(), "source": source,
            "ref": kw.pop("ref", key), "format": "text"}
    item.update(kw)
    return item


def section(key: str, label: str = "", **kw):
    return {"key": key, "label": label or key.title(), **kw}


class SchemaTest(unittest.TestCase):
    """Pure definition validation: no database, no run."""

    def test_normalises_and_keeps_order(self):
        sections, fields = validate_schema(
            [section("release"), section("build")],
            [field("version", stage="build", step="bump", emphasis=True),
             field("sha", source="artifact", ref="dist/*.tar.gz", pick="sha256",
                   section="release")])
        self.assertEqual([s["key"] for s in sections], ["release", "build"])
        self.assertEqual([f["key"] for f in fields], ["version", "sha"])
        self.assertTrue(fields[0]["emphasis"])
        self.assertEqual(fields[1]["pick"], "sha256")

    def test_duplicate_key_is_rejected(self):
        with self.assertRaises(FieldValidation) as ctx:
            validate_schema([], [field("version"), field("version")])
        self.assertEqual(ctx.exception.details["errors"][0]["loc"], ["body", "fields", 1, "key"])

    def test_unknown_source(self):
        with self.assertRaises(FieldValidation) as ctx:
            validate_schema([], [field("x", source="expr")])
        self.assertIn("Unknown source", ctx.exception.details["errors"][0]["msg"])

    def test_run_field_is_whitelisted(self):
        with self.assertRaises(FieldValidation) as ctx:
            validate_schema([], [field("secret", source="run", ref="secret_key")])
        self.assertIn("Unknown run field", ctx.exception.details["errors"][0]["msg"])
        _, ok = validate_schema([], [field("who", source="run", ref="actor"),
                                     field("ticket", source="run", ref="params.ticket")])
        self.assertEqual(len(ok), 2)

    def test_input_needs_both_stage_and_step(self):
        with self.assertRaises(FieldValidation) as ctx:
            validate_schema([], [field("ticket", source="input", stage="release")])
        self.assertIn("both stage and step", ctx.exception.details["errors"][0]["msg"])

    def test_step_without_stage(self):
        with self.assertRaises(FieldValidation) as ctx:
            validate_schema([], [field("v", step="bump")])
        self.assertIn("needs its stage", ctx.exception.details["errors"][0]["msg"])

    def test_pick_only_where_it_applies(self):
        with self.assertRaises(FieldValidation):
            validate_schema([], [field("v", pick="path")])
        with self.assertRaises(FieldValidation):
            validate_schema([], [field("a", source="artifact", pick="nope")])
        with self.assertRaises(FieldValidation):
            validate_schema([], [field("r", source="report", pick="nope")])

    def test_unknown_section(self):
        with self.assertRaises(FieldValidation) as ctx:
            validate_schema([section("release")], [field("v", section="nope")])
        self.assertIn("Unknown section", ctx.exception.details["errors"][0]["msg"])

    def test_ref_cannot_escape(self):
        with self.assertRaises(FieldValidation) as ctx:
            validate_schema([], [field("a", source="artifact", ref="../../etc/passwd")])
        self.assertIn("..", ctx.exception.details["errors"][0]["msg"])

    def test_literal_needs_no_ref(self):
        _, fields = validate_schema([], [field("note", source="literal", ref="")])
        self.assertEqual(fields[0]["source"], "literal")

    def test_caps(self):
        with self.assertRaises(FieldValidation):
            validate_schema([], [field(f"f{i}") for i in range(41)])


class ServiceTest(unittest.TestCase):
    """CRUD, matching and the document rule "one template per workflow"."""

    def setUp(self):
        self.suffix = uuid.uuid4().hex[:6]
        self.svc = LedgerTemplateService(repos=repos(), application_id="default")
        self.created = []

    def tearDown(self):
        for tid in self.created:
            try:
                repos().ledger_templates.delete("default", tid)
            except Exception:
                pass

    def _create(self, workflow: str = "", **kw):
        workflow = workflow or f"wf-{self.suffix}"
        name = kw.pop("name", f"tpl-{self.suffix}-{len(self.created)}")
        row = self.svc.create(name, workflow, fields=[field("version")], **kw)
        self.created.append(row["id"])
        return row

    def test_create_list_get(self):
        row = self._create(display="Payment API")
        self.assertEqual(row["workflow"], f"wf-{self.suffix}")
        self.assertEqual(len(row["fields"]), 1)
        self.assertIn(row["id"], [r["id"] for r in self.svc.list()])
        self.assertEqual(self.svc.require(row["id"])["display"], "Payment API")

    def test_one_template_per_workflow(self):
        self._create(workflow=f"dup-{self.suffix}")
        with self.assertRaises(Conflict) as ctx:
            self.svc.create(f"other-{self.suffix}", f"dup-{self.suffix}", fields=[])
        self.assertEqual(ctx.exception.details["workflow"], f"dup-{self.suffix}")

    def test_duplicate_name(self):
        row = self._create()
        with self.assertRaises(Conflict):
            self.svc.create(row["name"], f"another-{self.suffix}", fields=[])

    def test_workflow_is_required(self):
        from clearflight.services.errors import BadRequest
        with self.assertRaises(BadRequest):
            self.svc.create(f"nw-{self.suffix}", "", fields=[])

    def test_update_is_in_place_and_noop_does_not_bump(self):
        row = self._create()
        again = self.svc.update(row["id"], fields=row["fields"])
        self.assertFalse(again["changed"])
        self.assertEqual(again["mtime_ns"], row["mtime_ns"])

        changed = self.svc.update(row["id"], fields=[field("version"), field("sha",
                                  source="artifact", ref="dist/*.tar.gz", pick="sha256")])
        self.assertTrue(changed["changed"])
        self.assertEqual(len(changed["fields"]), 2)

    def test_update_rejects_stale_token(self):
        row = self._create()
        with self.assertRaises(Conflict):
            self.svc.update(row["id"], fields=row["fields"] + [field("v2")],
                            expected_mtime_ns="1")

    def test_update_cannot_steal_a_workflow(self):
        self._create(workflow=f"a-{self.suffix}")
        other = self._create(workflow=f"b-{self.suffix}")
        with self.assertRaises(Conflict):
            self.svc.update(other["id"], workflow=f"a-{self.suffix}")

    def test_delete(self):
        row = self._create()
        self.svc.delete(row["id"])
        with self.assertRaises(NotFound):
            self.svc.require(row["id"])
        self.created.remove(row["id"])

    def test_application_isolation(self):
        row = self._create()
        other = LedgerTemplateService(repos=repos(), application_id="other-app")
        self.assertIsNone(other.get(row["id"]))
        self.assertIsNone(other.for_workflow(row["workflow"]))


class YamlTest(unittest.TestCase):
    """YAML is a transport for the schema, never a second source of truth.

    What the editor can express must survive export -> import unchanged, and an import must obey
    the same rules: one template per pipeline, the same validation, the same audit trail.
    """

    def setUp(self):
        self.suffix = uuid.uuid4().hex[:6]
        self.svc = LedgerTemplateService(repos=repos(), application_id="default")
        self.created = []

    def tearDown(self):
        for tid in self.created:
            try:
                repos().ledger_templates.delete("default", tid)
            except Exception:
                pass

    def _create(self, **kw):
        workflow = kw.pop("workflow", f"yaml-wf-{self.suffix}")
        name = kw.pop("name", f"yaml-{self.suffix}-{len(self.created)}")
        row = self.svc.create(name, workflow,
                              sections=[section("release", "Release"),
                                        section("build", "Build", columns=1)],
                              fields=[
                                  field("version", stage="build", step="bump",
                                        section="release", width="full", emphasis=True,
                                        help="Tag that was built"),
                                  field("package", source="artifact",
                                        ref="dist/**/*.tar.gz", pick="size", format="bytes",
                                        fallback="hide", section="build"),
                                  field("note", source="literal", ref="see the ticket"),
                              ], **kw)
        self.created.append(row["id"])
        return row

    def _copy(self, text: str, row) -> str:
        """The exported text, retargeted at a template name + pipeline that are still free."""
        out = text.replace(f"name: {row['name']}", f"name: copy-{self.suffix}", 1)
        return out.replace(f"workflow: {row['workflow']}", f"workflow: copy-{row['workflow']}", 1)

    def test_export_round_trips_every_attribute(self):
        src = self._create(display="Payment API", description="What we record")
        out = self.svc.import_yaml(self._copy(self.svc.export_yaml(src["id"]), src))
        self.created.append(out["template"]["id"])
        self.assertTrue(out["created"])
        copy = out["template"]
        self.assertEqual(copy["display"], "Payment API")
        self.assertEqual(copy["description"], "What we record")
        self.assertEqual(copy["sections"], src["sections"])
        self.assertEqual(copy["fields"], src["fields"])

    def test_export_omits_defaults_but_keeps_the_order(self):
        row = self._create()
        text = self.svc.export_yaml(row["id"])
        self.assertIn("name: " + row["name"], text)
        self.assertIn("workflow: " + row["workflow"], text)
        # A default is not written down; the import puts it back
        self.assertNotIn("fallback: dash", text)
        self.assertNotIn("width: half", text)
        self.assertIn("width: full", text)
        self.assertIn("emphasis: true", text)
        self.assertLess(text.index("key: version"), text.index("key: package"))

    def test_import_names_the_template_that_owns_the_pipeline(self):
        owner = self._create()
        text = self.svc.export_yaml(owner["id"])
        with self.assertRaises(Conflict) as ctx:
            self.svc.import_yaml(text)
        details = ctx.exception.details
        self.assertEqual(details["template_id"], owner["id"])
        self.assertEqual(details["template_name"], owner["name"])

    def test_import_replaces_the_schema_of_a_given_template(self):
        row = self._create()
        text = f"""
name: {row['name']}
workflow: {row['workflow']}
fields:
  - key: approver
    label: Approver
    source: input
    ref: approver
    stage: release
    step: approve
"""
        out = self.svc.import_yaml(text, template_id=row["id"])
        self.assertFalse(out["created"])
        self.assertEqual([f["key"] for f in out["template"]["fields"]], ["approver"])
        self.assertEqual(out["template"]["name"], row["name"])
        self.assertEqual(out["template"]["workflow"], row["workflow"])

    def test_a_blank_or_unknown_document_is_422_with_a_loc(self):
        cases = [
            ("", ["body"], "empty"),
            ("name: x", ["body", "workflow"], "workflow"),
            ("name: x\nworkflow: w\nnope: 1", ["body"], "Unknown key"),
            ("name: x\nworkflow: w\nfields:\n  - key: k\n    label: K\n"
             "    source: literal\n    ref: true", ["body", "fields", 0, "ref"], "quotes"),
            ("name: x\nworkflow: w\n:\n  - 1", ["body"], "empty"),
        ]
        for text, loc, hint in cases:
            with self.assertRaises(FieldValidation) as ctx:
                parse_yaml(text)
            first = ctx.exception.details["errors"][0]
            self.assertEqual(first["loc"], loc, text)
            self.assertIn(hint, first["msg"], text)

    def test_a_yaml_body_is_capped(self):
        with self.assertRaises(FieldValidation) as ctx:
            parse_yaml("name: x\nworkflow: w\n# " + "x" * 200_001)
        self.assertIn("at most", ctx.exception.details["errors"][0]["msg"])


class ResolveTest(unittest.TestCase):
    """Resolution over records that already exist. Nothing is written by a read."""

    @classmethod
    def setUpClass(cls):
        write_workflow(WORKFLOW, name="ledger-wf")
        cls.svc = LedgerTemplateService(repos=repos(), application_id="default")
        cls.suffix = uuid.uuid4().hex[:6]
        cls.workflow = f"ledger-wf-{cls.suffix}"
        r = repos()
        cls.run_id = uuid.uuid4().hex[:12]
        cls.stage_id = uuid.uuid4().hex[:12]
        r.runs.create(cls.run_id, cls.workflow, "/tmp/ledger.yml", {"ticket": "REL-1"},
                      "local", application_id="default", actor="alice")
        r.stages.create(cls.stage_id, cls.run_id, "build", "Build", 0)
        r.contexts.init(cls.run_id, {"run_id": cls.run_id, "workflow": cls.workflow,
                                     "app_name": "pay", "channel": "stable", "user": "alice"})
        r.contexts.upsert(cls.run_id, "step", "build", "bump", "success", 10, "version",
                          "1.4.2")
        r.contexts.upsert(cls.run_id, "step", "build", "image", "success", 11, "image",
                          "registry/pay:1.4.2")
        # A second write of the same key must win (highest seq)
        r.contexts.upsert(cls.run_id, "step", "build", "bump", "success", 12, "version",
                          "1.4.3")
        r.contexts.save_inputs(cls.run_id, "release", "approve", {"approver": "bob"}, 20)
        r.artifacts.add(run_id=cls.run_id, rel_path="dist/pay-1.4.2.tar.gz",
                        stage_id=cls.stage_id, size=1024, sha256="a" * 64, kind="archive")
        r.artifacts.add(run_id=cls.run_id, rel_path="dist/SHA256SUMS",
                        stage_id=cls.stage_id, size=64, sha256="b" * 64, kind="text")
        r.step_reports.upsert(cls.run_id, cls.stage_id, "", "", [
            {"key": "replicas", "label": "Replicas", "value": "3/6", "status": "amber"}])

        cls.template = cls.svc.create(
            f"tpl-{cls.suffix}", cls.workflow, display="Payment API",
            sections=[section("release", "Release"), section("build", "Build", columns=1)],
            fields=[
                field("version", stage="build", step="bump", emphasis=True,
                      section="release"),
                field("package", source="artifact", ref="dist/*.tar.gz", pick="path",
                      format="link", section="release"),
                field("package_sha", source="artifact", ref="dist/*.tar.gz", pick="sha256",
                      format="code", section="release"),
                field("artifacts", source="artifact", ref="dist/**", pick="all",
                      section="build"),
                field("has_package", source="artifact", ref="dist/*.tar.gz", pick="exists",
                      format="status", section="build"),
                field("app", source="var", ref="app_name", section="build"),
                field("approver", source="input", stage="release", step="approve",
                      ref="approver", section="build"),
                field("replicas", source="report", ref="replicas", section="build"),
                field("replicas_state", source="report", ref="replicas", pick="status",
                      section="build"),
                field("who", source="run", ref="actor", section="build"),
                field("ticket", source="run", ref="params.ticket", section="build"),
                field("ticket_var", source="var", ref="ticket_id", section="build"),
                field("note", source="literal", ref="see the release ticket",
                      section="build"),
            ])

    @classmethod
    def tearDownClass(cls):
        repos().ledger_templates.delete("default", cls.template["id"])

    def _field(self, key: str):
        resolved = self.svc.resolve(self.run_id)
        for sec in resolved["sections"]:
            for item in sec["fields"]:
                if item["key"] == key:
                    return item
        raise AssertionError(f"field not rendered: {key}")

    def test_sections_and_order(self):
        resolved = self.svc.resolve(self.run_id)
        self.assertEqual([s["key"] for s in resolved["sections"]], ["release", "build"])
        self.assertEqual(resolved["sections"][0]["label"], "Release")
        self.assertEqual(resolved["sections"][1]["columns"], 1)
        self.assertEqual([f["key"] for f in resolved["sections"][0]["fields"]],
                         ["version", "package", "package_sha"])

    def test_context_value_is_the_latest_write(self):
        item = self._field("version")
        self.assertEqual(item["value"], "1.4.3")
        self.assertEqual(item["status"], "ok")
        self.assertEqual(item["origin"], "build/bump")
        self.assertTrue(item["emphasis"])

    def test_artifact_picks(self):
        self.assertEqual(self._field("package")["value"], "dist/pay-1.4.2.tar.gz")
        self.assertEqual(self._field("package_sha")["value"], "a" * 64)
        self.assertTrue(self._field("has_package")["value"])
        all_ = self._field("artifacts")
        self.assertEqual(len(all_["value"]), 2)
        self.assertIn("2 files", all_["display"])

    def test_var_input_run_and_literal(self):
        self.assertEqual(self._field("app")["value"], "pay")
        self.assertEqual(self._field("approver")["value"], "bob")
        self.assertEqual(self._field("who")["value"], "alice")
        self.assertEqual(self._field("ticket")["value"], "REL-1")
        self.assertEqual(self._field("note")["value"], "see the release ticket")

    def test_report_source(self):
        self.assertEqual(self._field("replicas")["value"], "3/6")
        self.assertEqual(self._field("replicas_state")["value"], "amber")
        self.assertEqual(self._field("replicas_state")["format"], "status")

    def test_missing_is_reported_not_thrown(self):
        item = self._field("ticket_var")
        self.assertEqual(item["status"], "missing")
        self.assertIsNone(item["value"])
        resolved = self.svc.resolve(self.run_id)
        self.assertEqual(resolved["stats"]["missing"], 1)
        self.assertTrue(any("ticket_id" in w for w in resolved["warnings"]))

    def test_reports_missing_is_a_warning(self):
        resolved = self.svc.resolve(self.run_id)
        self.assertEqual(resolved["template"]["workflow"], self.workflow)
        self.assertEqual(resolved["template"]["display"], "Payment API")

    def test_two_fields_on_one_missing_source_are_one_warning(self):
        """A value and its light read the same place; counting fields instead of causes reads as
        noise. The `missing` stat still counts fields — those really are two dashes on the page."""
        data = self.svc.preview(self.workflow, [section("s", "S")], [
            field("sha", source="artifact", ref="nope/*.jar", pick="path", section="s"),
            field("size", source="artifact", ref="nope/*.jar", pick="size", section="s"),
            field("ver", source="report", ref="absent", section="s"),
            field("ver_state", source="report", ref="absent", pick="status", section="s"),
        ])
        self.assertEqual(data["warnings"],
                         ["artifact nope/*.jar matched nothing",
                          "report absent has no value in this run"])
        self.assertEqual(data["stats"]["missing"], 4)

    def test_no_template_means_no_tab(self):
        r = repos()
        other = uuid.uuid4().hex[:12]
        r.runs.create(other, f"unbound-{self.suffix}", "/tmp/x.yml", {}, "local",
                      application_id="default")
        resolved = self.svc.resolve(other)
        self.assertIsNone(resolved["template"])
        self.assertEqual(resolved["sections"], [])

    def test_foreign_run_is_not_found(self):
        other = LedgerTemplateService(repos=repos(), application_id="other-app")
        with self.assertRaises(NotFound):
            other.resolve(self.run_id)

    def test_markdown_export(self):
        text = self.svc.export_markdown(self.svc.resolve(self.run_id))
        self.assertIn("# Payment API", text)
        self.assertIn("## Release", text)
        self.assertIn("| Field | Value | Source |", text)
        self.assertIn("1.4.3", text)
        self.assertIn("context · build/bump", text)
        # A `run` field resolves from `run.<key>`, so the column says "run · actor" rather than
        # repeating the source it already printed: "run · run.actor".
        self.assertIn("run · actor", text)
        self.assertNotIn("run · run.", text)
        self.assertIn("1 field(s) without a value", text)

    def test_truncation(self):
        r = repos()
        long_value = "x" * 2500
        r.contexts.upsert(self.run_id, "step", "build", "bump", "success", 30, "long",
                          long_value)
        tpl = self.svc.create(f"trunc-{self.suffix}", f"trunc-wf-{self.suffix}", fields=[
            field("long", stage="build", step="bump")])
        try:
            rid = uuid.uuid4().hex[:12]
            r.runs.create(rid, f"trunc-wf-{self.suffix}", "/tmp/x.yml", {}, "local",
                          application_id="default")
            r.contexts.upsert(rid, "step", "build", "bump", "success", 1, "long", long_value)
            item = [f for s in self.svc.resolve(rid)["sections"] for f in s["fields"]][0]
            self.assertEqual(item["status"], "truncated")
            self.assertEqual(len(item["value"]), 2001)
        finally:
            repos().ledger_templates.delete("default", tpl["id"])

    def test_read_writes_nothing(self):
        before = len(repos().contexts.list_by_run(self.run_id, limit=1000))
        self.svc.resolve(self.run_id)
        self.assertEqual(len(repos().contexts.list_by_run(self.run_id, limit=1000)), before)


class SuggestTest(unittest.TestCase):
    def test_suggest_lists_what_the_workflow_and_its_run_provide(self):
        write_workflow(WORKFLOW, name="ledger-wf")
        svc = LedgerTemplateService(repos=repos(), application_id="default")
        out = svc.suggest("ledger-wf")
        self.assertIn("app_name", out["vars"])
        self.assertIn("actor", out["run_fields"])
        # The workflow fixture itself has probably never run in this process, so a suggestion
        # with no sample run must still answer rather than raise.
        self.assertIsInstance(out["context"], list)

    def test_unknown_workflow_answers_empty(self):
        svc = LedgerTemplateService(repos=repos(), application_id="default")
        out = svc.suggest("no-such-workflow")
        self.assertEqual(out["vars"], [])
        self.assertEqual(out["sample_run_id"], "")


class ApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        write_workflow(WORKFLOW, name="ledger-wf")
        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()
        cls.suffix = uuid.uuid4().hex[:6]

    @classmethod
    def tearDownClass(cls):
        try:
            cls.client.__exit__(None, None, None)
        finally:
            from clearflight.repositories import bootstrap

            bootstrap(SETTINGS)

    def test_crud_and_conflicts(self):
        workflow = f"api-wf-{self.suffix}"
        r = self.client.post("/api/v1/ledger-templates", json={
            "name": f"api-{self.suffix}", "workflow": workflow, "display": "API ledger",
            "sections": [section("release")],
            "fields": [field("version", stage="build", step="bump", section="release")]})
        self.assertEqual(r.status_code, 201, r.text)
        tpl = r.json()
        self.assertEqual(tpl["field_count"], 1)

        again = self.client.post("/api/v1/ledger-templates", json={
            "name": f"api-other-{self.suffix}", "workflow": workflow})
        self.assertEqual(again.status_code, 409, again.text)

        listed = self.client.get("/api/v1/ledger-templates").json()
        self.assertIn(tpl["id"], [x["id"] for x in listed])

        r = self.client.put(f"/api/v1/ledger-templates/{tpl['id']}",
                            json={"display": "Renamed"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["display"], "Renamed")

        r = self.client.delete(f"/api/v1/ledger-templates/{tpl['id']}")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.client.get(
            f"/api/v1/ledger-templates/{tpl['id']}").status_code, 404)

    def test_invalid_field_is_422_with_a_loc(self):
        r = self.client.post("/api/v1/ledger-templates", json={
            "name": f"bad-{self.suffix}", "workflow": f"bad-wf-{self.suffix}",
            "fields": [{"key": "x", "label": "X", "source": "run", "ref": "secret"}]})
        self.assertEqual(r.status_code, 422, r.text)
        errors = r.json()["error"]["details"]["errors"]
        self.assertEqual(errors[0]["loc"], ["body", "fields", 0, "ref"])

    def test_suggest(self):
        r = self.client.get("/api/v1/ledger-templates/suggest?workflow=ledger-wf")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("app_name", r.json()["vars"])

    def test_ledger_of_an_unbound_run_is_200_with_null_template(self):
        rid = uuid.uuid4().hex[:12]
        repos().runs.create(rid, f"unbound-api-{self.suffix}", "/tmp/x.yml", {}, "local",
                            application_id="default")
        r = self.client.get(f"/api/v1/runs/{rid}/ledger")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNone(r.json()["template"])

    def test_markdown_download(self):
        workflow = f"md-wf-{self.suffix}"
        tpl = self.client.post("/api/v1/ledger-templates", json={
            "name": f"md-{self.suffix}", "workflow": workflow,
            "fields": [field("who", source="run", ref="actor")]}).json()
        rid = uuid.uuid4().hex[:12]
        repos().runs.create(rid, workflow, "/tmp/x.yml", {}, "local",
                            application_id="default", actor="alice")
        r = self.client.get(f"/api/v1/runs/{rid}/ledger.md")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("text/markdown", r.headers["content-type"])
        self.assertIn(".md", r.headers["content-disposition"])
        self.assertIn("alice", r.text)
        self.client.delete(f"/api/v1/ledger-templates/{tpl['id']}")

    def test_yaml_export_is_a_file_and_imports_back(self):
        workflow = f"yaml-wf-{self.suffix}"
        tpl = self.client.post("/api/v1/ledger-templates", json={
            "name": f"yaml-{self.suffix}", "workflow": workflow, "display": "YAML ledger",
            "fields": [field("who", source="run", ref="actor")]}).json()

        r = self.client.get(f"/api/v1/ledger-templates/{tpl['id']}/yaml")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("text/yaml", r.headers["content-type"])
        self.assertIn(f"{tpl['name']}.yml", r.headers["content-disposition"])
        self.assertIn(f"workflow: {workflow}", r.text)

        # The same document under a new name and a free pipeline creates a second template
        copied = (r.text.replace(f"name: {tpl['name']}", f"name: copy-{self.suffix}", 1)
                  .replace(f"workflow: {workflow}", f"workflow: copy-{workflow}", 1))
        r = self.client.post("/api/v1/ledger-templates/import", json={"yaml": copied})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["created"])
        self.assertEqual(body["template"]["field_count"], 1)
        self.assertEqual(body["template"]["display"], "YAML ledger")

        # A second import for a pipeline that already has a template names the owner
        again = self.client.post("/api/v1/ledger-templates/import", json={"yaml": copied})
        self.assertEqual(again.status_code, 409, again.text)
        details = again.json()["error"]["details"]
        self.assertEqual(details["template_id"], body["template"]["id"])
        self.assertEqual(details["workflow"], f"copy-{workflow}")

        # And replacing by id rewrites that one in place
        replaced = self.client.post("/api/v1/ledger-templates/import", json={
            "yaml": copied, "template_id": body["template"]["id"]})
        self.assertEqual(replaced.status_code, 200, replaced.text)
        self.assertFalse(replaced.json()["created"])
        self.assertEqual(replaced.json()["template"]["id"], body["template"]["id"])

        for row in (tpl, body["template"]):
            self.client.delete(f"/api/v1/ledger-templates/{row['id']}")

    def test_a_broken_yaml_is_422_with_a_loc(self):
        r = self.client.post("/api/v1/ledger-templates/import",
                             json={"yaml": "name: x\nworkflow: w\nfields: [{key: k}]"})
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(r.json()["error"]["details"]["errors"][0]["loc"],
                         ["body", "fields", 0, "label"])


class PermissionTest(unittest.TestCase):
    """Read: any member. Write: an application administrator."""

    @classmethod
    def setUpClass(cls):
        write_workflow(WORKFLOW, name="ledger-wf")
        for user in repos().users.list():
            repos().users.delete(user["id"])
        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()
        cls.admin = cls._register("ledger-admin")
        cls.dev = cls._register("ledger-dev")

    @classmethod
    def tearDownClass(cls):
        try:
            cls.client.__exit__(None, None, None)
        finally:
            for user in repos().users.list():
                repos().users.delete(user["id"])

    @classmethod
    def _register(cls, username: str) -> dict:
        r = cls.client.post("/api/v1/auth/register",
                            headers={"X-ClearFlight-Return-Token": "1"},
                            json={"username": username, "password": PASSWORD})
        assert r.status_code == 201, r.text
        return {"Authorization": f"Bearer {r.json()['token']}"}

    def test_developer_can_read_but_not_write(self):
        r = self.client.post("/api/v1/ledger-templates", headers=self.dev, json={
            "name": "dev-ledger", "workflow": "dev-wf"})
        self.assertEqual(r.status_code, 403, r.text)
        self.assertEqual(r.json()["error"]["code"], "forbidden")
        self.assertEqual(self.client.get("/api/v1/ledger-templates",
                                         headers=self.dev).status_code, 200)

    def test_import_is_admin_only(self):
        yaml_text = "name: dev-import\nworkflow: dev-import-wf\nfields: []"
        r = self.client.post("/api/v1/ledger-templates/import", headers=self.dev,
                             json={"yaml": yaml_text})
        self.assertEqual(r.status_code, 403, r.text)
        r = self.client.post("/api/v1/ledger-templates/import", headers=self.admin,
                             json={"yaml": yaml_text})
        self.assertEqual(r.status_code, 200, r.text)
        self.client.delete(f"/api/v1/ledger-templates/{r.json()['template']['id']}")

    def test_admin_can_write(self):
        r = self.client.post("/api/v1/ledger-templates", headers=self.admin, json={
            "name": "admin-ledger", "workflow": "admin-wf",
            "fields": [field("who", source="run", ref="actor")]})
        self.assertEqual(r.status_code, 201, r.text)
        self.client.delete(f"/api/v1/ledger-templates/{r.json()['id']}", headers=self.admin)


if __name__ == "__main__":
    unittest.main()
