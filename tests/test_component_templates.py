"""Component templates: schema validation, value validation, and schema evolution.

The contract under test:

* a template is a list of typed fields, validated as a whole (duplicate keys, options for a
  select, defaults that match the type);
* a component's values are checked against its template, with 422 errors pointing at the
  field (`loc=["body","custom","<key>"]`), never a single opaque 400;
* editing a schema in place cannot silently lose data: removing or retyping a field that has
  values returns 409 with the affected components, and `force` keeps removed values / clears
  retyped ones;
* `check()` answers the same question without writing.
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
from clearflight.services.component_templates import (  # noqa: E402
    ComponentTemplateService, diff_fields, parse_yaml, validate_custom, validate_fields,
    )
from clearflight.services.components import ComponentService  # noqa: E402
from clearflight.services.errors import (  # noqa: E402
    BadRequest, Conflict, FieldValidation, NotFound,
    )

WORKFLOW = """
name: tpl-wf
stages:
  - name: build
    steps:
      - {name: x, module: shell, args: {cmd: "echo x"}}
"""


def field(key: str, kind: str = "text", **kw):
    """A valid definition, with options for the types that require them."""
    item = {"key": key, "label": key.replace("_", " ").title(), "type": kind}
    if kind in ("select", "radio", "multiselect"):
        item["options"] = [{"value": "a", "label": "A"}, {"value": "b", "label": "B"}]
    item.update(kw)
    return item


# A schema that uses every attribute the editor can set, so "the export dropped something" has
# something to drop.
RICH_FIELDS = [
    field("runtime", "select", required=True, show_on_card=True, width="half", group="Build",
          default="jdk21", help="Base image", placeholder="pick one",
          options=[{"value": "jdk21", "label": "JDK 21"}, {"value": "node", "label": "node"}]),
    field("replicas", "number", min=1, max=40, step=1, default=2, unit="pods"),
    field("oncall", "text", max_length=40, pattern="^[a-z]+$", default="platform"),
    field("public", "checkbox", default=False),
    field("zones", "multiselect", max_items=3, default=["a", "b"],
          options=[{"value": "a", "label": "a"}, {"value": "b", "label": "b"}]),
]


class TemplateSchemaTest(unittest.TestCase):
    """Pure definition validation; no database, no component."""

    def test_normalises_and_keeps_order(self):
        out = validate_fields([field("runtime", "select"), field("replicas", "number")])
        self.assertEqual([f["key"] for f in out], ["runtime", "replicas"])
        self.assertEqual(out[0]["options"][0]["label"], "A")
        self.assertFalse(out[0]["required"])

    def test_duplicate_key_is_rejected(self):
        with self.assertRaises(FieldValidation) as ctx:
            validate_fields([field("runtime"), field("runtime")])
        self.assertIn("Duplicate field key", ctx.exception.details["errors"][0]["msg"])
        self.assertEqual(ctx.exception.details["errors"][0]["loc"],
                         ["body", "fields", 1, "key"])

    def test_select_needs_options(self):
        with self.assertRaises(FieldValidation):
            validate_fields([field("runtime", "select", options=[])])

    def test_default_must_match_the_type(self):
        with self.assertRaises(FieldValidation) as ctx:
            validate_fields([field("replicas", "number", default="three")])
        self.assertIn("Default value is invalid",
                      ctx.exception.details["errors"][0]["msg"])

    def test_default_is_checked_against_options(self):
        with self.assertRaises(FieldValidation):
            validate_fields([field("runtime", "select", default="jdk99")])

    def test_invalid_pattern_is_rejected(self):
        with self.assertRaises(FieldValidation):
            validate_fields([field("code", "text", pattern="([")])

    def test_attributes_that_do_not_apply_are_cleared(self):
        out = validate_fields([field("code", "number", max_length=10, pattern="x*")])
        self.assertIsNone(out[0]["max_length"])
        self.assertEqual(out[0]["pattern"], "")

    def test_too_many_fields(self):
        with self.assertRaises(FieldValidation):
            validate_fields([field(f"f{i}") for i in range(41)])

    def test_diff_reports_added_removed_retyped(self):
        old = validate_fields([field("a"), field("b", "number"), field("c")])
        new = validate_fields([field("a"), field("b", "text"), field("d")])
        diff = diff_fields(old, new)
        self.assertEqual(diff["added"], ["d"])
        self.assertEqual(diff["removed"], ["c"])
        self.assertEqual(diff["retyped"], ["b"])


class TemplateValueTest(unittest.TestCase):
    """Value validation with a fixed schema; no database."""

    FIELDS = validate_fields([
        field("runtime", "select", required=True, default="a"),
        field("replicas", "number", min=1, max=10),
        field("public", "checkbox"),
        field("zones", "multiselect"),
        field("note", "textarea", max_length=10),
        field("released", "date"),
        field("labels", "tags", max_items=3),
        field("extra", "json"),
    ])

    def test_valid_values_are_normalised(self):
        out = validate_custom(self.FIELDS, {
            "runtime": "b", "replicas": 3, "public": True,
            "zones": ["a", "a", "b"], "note": "hi", "released": "2026-01-31",
            "labels": ["x", "y"], "extra": {"k": "v"},
        })
        self.assertEqual(out["zones"], ["a", "b"])        # de-duplicated
        self.assertEqual(out["replicas"], 3)

    def test_string_is_not_a_number(self):
        with self.assertRaises(FieldValidation) as ctx:
            validate_custom(self.FIELDS, {"runtime": "a", "replicas": "3"})
        self.assertEqual(ctx.exception.details["errors"][0]["loc"],
                         ["body", "custom", "replicas"])

    def test_option_must_exist(self):
        with self.assertRaises(FieldValidation):
            validate_custom(self.FIELDS, {"runtime": "jdk99"})

    def test_required_rejects_empty_but_not_zero_or_false(self):
        with self.assertRaises(FieldValidation):
            validate_custom(self.FIELDS, {"runtime": "  "})
        # `0` and `false` are values, not "missing": an explicit "no" must be storable
        flags = validate_fields([field("enabled", "checkbox", required=True),
                                 field("count", "number", required=True)])
        out = validate_custom(flags, {"enabled": False, "count": 0})
        self.assertFalse(out["enabled"])
        self.assertEqual(out["count"], 0)

    def test_unknown_key_is_rejected(self):
        with self.assertRaises(FieldValidation) as ctx:
            validate_custom(self.FIELDS, {"runtime": "a", "typo": 1})
        self.assertIn("Unknown field", ctx.exception.details["errors"][0]["msg"])

    def test_historical_key_from_previous_row_is_kept(self):
        out = validate_custom(self.FIELDS, {"runtime": "a", "gone": "kept"},
                              previous={"runtime": "a", "gone": "kept"})
        self.assertEqual(out["gone"], "kept")

    def test_defaults_only_on_create(self):
        out = validate_custom(self.FIELDS, {}, fill_defaults=True)
        self.assertEqual(out["runtime"], "a")
        with self.assertRaises(FieldValidation):        # required, no default filled
            validate_custom(self.FIELDS, {})

    def test_bounds_and_pattern(self):
        with self.assertRaises(FieldValidation):
            validate_custom(self.FIELDS, {"runtime": "a", "replicas": 11})
        with self.assertRaises(FieldValidation):
            validate_custom(self.FIELDS, {"runtime": "a", "note": "x" * 11})
        with self.assertRaises(FieldValidation):
            validate_custom(self.FIELDS, {"runtime": "a", "released": "31/01/2026"})
        with self.assertRaises(FieldValidation):
            validate_custom(self.FIELDS, {"runtime": "a", "labels": ["1", "2", "3", "4"]})

    def test_url_must_actually_be_a_link(self):
        """A `url` field is for a clickable link, so length alone is not a check (3.2.0 review)."""
        fields = validate_fields([field("dashboard", "url")])
        for bad in ("not a link", "../../pwn", "https://", "ftp://host/x",
                    "https://exa mple.com", "git@github.com:a/b.git"):
            with self.subTest(value=bad):
                with self.assertRaises(FieldValidation) as ctx:
                    validate_custom(fields, {"dashboard": bad})
                self.assertEqual(ctx.exception.details["errors"][0]["loc"],
                                 ["body", "custom", "dashboard"])
        for good in ("https://grafana.example.com/d/abc", "http://10.0.0.2:9090"):
            with self.subTest(value=good):
                self.assertEqual(validate_custom(fields, {"dashboard": good})["dashboard"], good)


class TemplateServiceTest(unittest.TestCase):
    """CRUD, usage guards and in-place schema evolution, against the real database."""

    @classmethod
    def setUpClass(cls):
        write_workflow(WORKFLOW, name="tpl-wf")

    def setUp(self):
        self.suffix = uuid.uuid4().hex[:6]
        self.svc = ComponentTemplateService(repos=repos(), application_id="default")
        self.components = ComponentService(repos=repos(), application_id="default")

    def _template(self, **kw):
        name = f"tpl-{self.suffix}"
        return self.svc.create(name, fields=kw.pop("fields", [field("runtime", "text")]),
                               **kw)

    def _component(self, template: str, custom=None, name: str = ""):
        name = name or f"comp-{self.suffix}"
        return self.components.create(
            name, template=template, custom=custom or {},
            pipelines=[{"name": "tpl-wf"}])

    def test_create_and_usage_count(self):
        tpl = self._template()
        self.assertEqual(len(tpl["fields"]), 1)
        mine = {t["id"]: t for t in self.svc.list()}[tpl["id"]]
        self.assertEqual(mine["usage"], 0)
        self._component(tpl["name"])
        listed = {t["id"]: t for t in self.svc.list()}
        self.assertEqual(listed[tpl["id"]]["usage"], 1)

    def test_duplicate_name_conflicts(self):
        tpl = self._template()
        with self.assertRaises(Conflict):
            self.svc.create(tpl["name"], fields=[])

    def test_unknown_template_on_component_is_a_field_error(self):
        with self.assertRaises(FieldValidation):
            self.components.create(f"comp-{self.suffix}", template="nope",
                                   pipelines=[{"name": "tpl-wf"}])

    def test_component_gets_template_defaults(self):
        tpl = self._template(fields=[field("runtime", "select", required=True, default="a")])
        comp = self._component(tpl["name"])
        self.assertEqual(comp["template"]["name"], tpl["name"])
        self.assertEqual(comp["custom"], {"runtime": "a"})

    def test_missing_required_blocks_save_not_release(self):
        tpl = self._template(fields=[field("runtime", "text", required=True)])
        with self.assertRaises(FieldValidation):
            self._component(tpl["name"])

    def test_custom_issues_are_reported(self):
        tpl = self._template(fields=[field("runtime", "text", required=True)])
        comp = self._component(tpl["name"], custom={"runtime": "x"})
        self.assertEqual(comp["custom_issues"], [])
        # the same component after the field became required
        self.svc.update(tpl["id"], fields=[field("runtime", "text", required=True),
                                           field("oncall", "text", required=True)])
        got = self.components.get(comp["name"])
        self.assertEqual([i["key"] for i in got["custom_issues"]], ["oncall"])

    def test_metadata_edit_keeps_values(self):
        tpl = self._template()
        comp = self._component(tpl["name"], custom={"runtime": "x"})
        self.svc.update(tpl["id"], display="Renamed",
                        fields=[field("runtime", "text", label="Run time")])
        got = self.components.get(comp["name"])
        self.assertEqual(got["custom"], {"runtime": "x"})
        self.assertEqual(got["template"]["display"], "Renamed")

    def test_repeating_the_same_values_is_a_noop_not_an_error(self):
        """`PUT display: <unchanged>` answers 200 changed=false; `PUT custom: <unchanged>` used to
        answer 400, i.e. one endpoint with two meanings for "nothing to do" (3.2.0 review)."""
        tpl = self._template(fields=[field("runtime", "text")])
        comp = self._component(tpl["name"], custom={"runtime": "jdk21"}, name=f"c-{self.suffix}")
        before = self.components.get(comp["name"])["mtime_ns"]

        same_custom = self.components.update(comp["name"], custom={"runtime": "jdk21"})
        self.assertFalse(same_custom["changed"])
        self.assertEqual(same_custom["custom"], {"runtime": "jdk21"})

        same_template = self.components.update(comp["name"], template=tpl["name"])
        self.assertFalse(same_template["changed"])

        # Nothing was written: a bumped mtime would make the other tabs reload for no reason
        self.assertEqual(self.components.get(comp["name"])["mtime_ns"], before)

    def test_a_request_with_no_fields_is_still_a_bad_request(self):
        tpl = self._template()
        comp = self._component(tpl["name"])
        with self.assertRaises(BadRequest):
            self.components.update(comp["name"])

    def test_removing_a_field_with_values_needs_force(self):
        tpl = self._template(fields=[field("runtime"), field("oncall")])
        comp = self._component(tpl["name"], custom={"runtime": "x", "oncall": "y"})
        with self.assertRaises(Conflict) as ctx:
            self.svc.update(tpl["id"], fields=[field("runtime")])
        blocking = ctx.exception.details["blocking"]
        self.assertEqual([(b["component"], b["field"], b["reason"]) for b in blocking],
                         [(comp["name"], "oncall", "removed")])

        self.svc.update(tpl["id"], fields=[field("runtime")], force=True)
        # the value survives the schema edit: adding the key back restores it
        self.assertEqual(self.components.get(comp["name"])["custom"]["oncall"], "y")

    def test_removing_an_empty_field_needs_no_force(self):
        tpl = self._template(fields=[field("runtime"), field("oncall")])
        self._component(tpl["name"], custom={"runtime": "x"})
        self.svc.update(tpl["id"], fields=[field("runtime")])

    def test_retyping_with_values_needs_force_and_clears(self):
        tpl = self._template(fields=[field("replicas", "number")])
        comp = self._component(tpl["name"], custom={"replicas": 3})
        with self.assertRaises(Conflict) as ctx:
            self.svc.update(tpl["id"], fields=[field("replicas", "text")])
        self.assertEqual(ctx.exception.details["blocking"][0]["reason"], "type_changed")

        self.svc.update(tpl["id"], fields=[field("replicas", "text")], force=True)
        got = self.components.get(comp["name"])
        self.assertNotIn("replicas", got["custom"])

    def test_check_is_a_dry_run(self):
        tpl = self._template(fields=[field("runtime"), field("oncall")])
        self._component(tpl["name"], custom={"runtime": "x", "oncall": "y"})
        out = self.svc.check(tpl["id"], [field("runtime")])
        self.assertFalse(out["safe"])
        self.assertEqual(out["components_total"], 1)
        # nothing written
        self.assertEqual(len(self.svc.require(tpl["id"])["fields"]), 2)

    def test_delete_requires_detach(self):
        tpl = self._template()
        comp = self._component(tpl["name"], custom={"runtime": "x"})
        with self.assertRaises(Conflict) as ctx:
            self.svc.delete(tpl["id"])
        self.assertEqual(ctx.exception.details["components"], 1)

        out = self.svc.delete(tpl["id"], detach=True)
        self.assertEqual(out["detached"], 1)
        got = self.components.get(comp["name"])
        self.assertIsNone(got["template"])
        self.assertEqual(got["custom"], {"runtime": "x"})
        with self.assertRaises(NotFound):
            self.svc.require(tpl["id"])

    def test_export_includes_template_and_values(self):
        tpl = self._template(fields=[field("runtime", "text")])
        comp = self._component(tpl["name"], custom={"runtime": "jdk17"})
        text = self.components.export_yaml(comp["name"])
        self.assertIn(f"template: {tpl['name']}", text)
        self.assertIn("custom:", text)
        self.assertIn("runtime: jdk17", text)

    def test_components_can_be_filtered_by_template(self):
        tpl = self._template()
        comp = self._component(tpl["name"])
        self._component(tpl["name"], name=f"other-{self.suffix}")
        names = [c["name"] for c in self.components.list(template=tpl["name"])]
        self.assertEqual(sorted(names), sorted([comp["name"], f"other-{self.suffix}"]))
        self.assertEqual(self.components.list(template="no-such"), [])

    def test_template_is_application_scoped(self):
        tpl = self._template()
        other = ComponentTemplateService(repos=repos(), application_id="other-app")
        self.assertIsNone(other.resolve(tpl["name"]))
        other.create(tpl["name"], fields=[])       # same name, different application
        self.assertEqual(len(other.list()), 1)


class TemplateYamlTest(unittest.TestCase):
    """YAML is a transport for the schema, never a second source of truth.

    What the editor can express must survive export -> import unchanged, and an import must obey
    the same rules the form does: a name exists once, `validate_fields` checks the schema, and a
    schema edit that would drop values still needs `force`.
    """

    @classmethod
    def setUpClass(cls):
        write_workflow(WORKFLOW, name="tpl-wf")

    def setUp(self):
        self.suffix = uuid.uuid4().hex[:6]
        self.svc = ComponentTemplateService(repos=repos(), application_id="default")
        self.components = ComponentService(repos=repos(), application_id="default")
        self.templates = []
        self.comps = []

    def tearDown(self):
        for name in self.comps:
            try:
                repos().components.delete("default", name)
            except Exception:                     # pragma: no cover
                pass
        for tid in self.templates:
            try:
                repos().component_templates.delete("default", tid)
            except Exception:                     # pragma: no cover
                pass

    def _create(self, **kw):
        name = kw.pop("name", f"yaml-{self.suffix}-{len(self.templates)}")
        row = self.svc.create(name, fields=kw.pop("fields", RICH_FIELDS), **kw)
        self.templates.append(row["id"])
        return row

    def _copy(self, text: str, row, name: str = "") -> str:
        """The exported text, retargeted at a name that is still free."""
        return text.replace(f"name: {row['name']}", f"name: {name or 'copy-' + self.suffix}", 1)

    def _component(self, template: str, custom: dict):
        name = f"ycomp-{self.suffix}-{len(self.comps)}"
        self.comps.append(name)
        return self.components.create(name, template=template, custom=custom,
                                      pipelines=[{"name": "tpl-wf"}])

    def test_export_round_trips_every_attribute(self):
        src = self._create(display="Micro service", description="What we record")
        out = self.svc.import_yaml(self._copy(self.svc.export_yaml(src["id"]), src))
        self.templates.append(out["template"]["id"])
        self.assertTrue(out["created"])
        self.assertEqual(out["template"]["display"], "Micro service")
        self.assertEqual(out["template"]["description"], "What we record")
        self.assertEqual(out["template"]["fields"], src["fields"])

    def test_export_omits_defaults_but_keeps_the_order(self):
        row = self._create()
        text = self.svc.export_yaml(row["id"])
        self.assertIn("name: " + row["name"], text)
        # Defaults are not written down; the import puts them back
        self.assertNotIn("required: false", text)
        self.assertNotIn("width: full", text)
        self.assertNotIn("show_on_card: false", text)
        keys = [line.split(":", 1)[1].strip() for line in text.splitlines()
                if line.startswith("  - key: ")]
        self.assertEqual(keys, [f["key"] for f in row["fields"]])

    def test_import_creates_and_fills_back_the_defaults(self):
        name = f"from-yaml-{self.suffix}"
        out = self.svc.import_yaml(
            f"name: {name}\n"
            f"display: Imported\n"
            "fields:\n"
            "  - key: runtime\n"
            "    label: Runtime\n"
            "    type: text\n")
        self.templates.append(out["template"]["id"])
        self.assertTrue(out["created"])
        field_row = out["template"]["fields"][0]
        self.assertEqual(field_row["placeholder"], "")
        self.assertEqual(field_row["width"], "full")
        self.assertFalse(field_row["required"])
        self.assertEqual(field_row["options"], [])

    def test_import_over_an_existing_name_names_the_owner(self):
        src = self._create()
        self._component(src["name"], {"runtime": "jdk21"})
        with self.assertRaises(Conflict) as ctx:
            self.svc.import_yaml(self.svc.export_yaml(src["id"]))
        details = ctx.exception.details
        self.assertEqual(details["template_id"], src["id"])
        self.assertEqual(details["template_display"], src["display"])
        # The dialog says "N components use it", so the count has to be in the 409 already
        self.assertEqual(details["usage"], 1)

    def test_replace_by_id_keeps_the_name_and_takes_the_fields(self):
        src = self._create(fields=[field("runtime", "text")])
        text = self.svc.export_yaml(src["id"]).replace("key: runtime", "key: owner")
        out = self.svc.import_yaml(text, template_id=src["id"])
        self.assertFalse(out["created"])
        self.assertEqual(out["template"]["name"], src["name"])     # name is an id, not a label
        self.assertEqual([f["key"] for f in out["template"]["fields"]], ["owner"])

    def test_importing_a_dropped_field_needs_force(self):
        src = self._create(fields=[field("runtime", "text"), field("owner", "text")])
        self._component(src["name"], {"runtime": "jdk21", "owner": "platform"})
        text = self.svc.export_yaml(src["id"])
        text = text.split("  - key: owner")[0]        # drop the second field from the document

        with self.assertRaises(Conflict) as ctx:
            self.svc.import_yaml(text, template_id=src["id"])
        self.assertEqual(ctx.exception.details["blocking"][0]["field"], "owner")

        out = self.svc.import_yaml(text, template_id=src["id"], force=True)
        self.assertEqual([f["key"] for f in out["template"]["fields"]], ["runtime"])
        # A removed field keeps the value it had: the schema edit is not a delete
        comp = self.components.require(self.comps[-1])
        self.assertEqual(comp["custom"]["owner"], "platform")

    def test_yaml_types_are_refused_rather_than_coerced(self):
        cases = [
            ("name: t\nfields:\n  - {key: k, label: K, type: text, default: true}", "default"),
            ("name: t\nfields:\n  - {key: k, label: K, type: text, required: 'no'}", "required"),
            ("name: t\nfields:\n  - {key: k, label: 2024, type: text}", "label"),
        ]
        for text, key in cases:
            with self.assertRaises(FieldValidation) as ctx:
                parse_yaml(text)
            loc = ctx.exception.details["errors"][0]["loc"]
            self.assertEqual(loc[-1], key, loc)

    def test_a_broken_document_says_which_key_is_wrong(self):
        with self.assertRaises(FieldValidation) as ctx:
            parse_yaml("name: t\nfields: []\nbogus: 1")
        self.assertIn("bogus", ctx.exception.details["errors"][0]["msg"])
        with self.assertRaises(FieldValidation) as ctx:
            parse_yaml("- just\n- a list\n")
        self.assertEqual(ctx.exception.details["errors"][0]["loc"], ["body", "yaml"])
        with self.assertRaises(FieldValidation) as ctx:
            parse_yaml("   ")
        self.assertIn("empty", ctx.exception.details["errors"][0]["msg"])

    def test_options_written_as_plain_strings_come_back_as_options(self):
        out = self.svc.import_yaml(
            f"name: opts-{self.suffix}\n"
            "fields:\n"
            "  - key: runtime\n"
            "    label: Runtime\n"
            "    type: select\n"
            "    options:\n"
            "      - jdk21\n"
            "      - {value: node, label: Node.js}\n")
        self.templates.append(out["template"]["id"])
        self.assertEqual(out["template"]["fields"][0]["options"],
                         [{"value": "jdk21", "label": "jdk21"},
                          {"value": "node", "label": "Node.js"}])

    def test_a_json_default_may_not_smuggle_yaml_types(self):
        """`json` accepts a mapping without looking inside it, so a date reached json.dumps.

        `when: 2024-11-14` is parsed by YAML as a `date`; the top-level check passed, then the
        repository's `json.dumps` raised TypeError and the import answered 500. Refused here
        instead, with the same "put it in quotes" answer the other types get -- and the quoted
        form must still work, or the message would be useless advice.
        """
        bad = ("name: t\nfields:\n  - key: j\n    label: J\n    type: json\n"
               "    default:\n      when: 2024-11-14\n")
        with self.assertRaises(FieldValidation) as ctx:
            parse_yaml(bad)
        error = ctx.exception.details["errors"][0]
        self.assertEqual(error["loc"], ["body", "fields", 0, "default", "when"])
        self.assertIn("quotes", error["msg"])

        # A timestamp nested inside a list is the same hole, one level down
        with self.assertRaises(FieldValidation) as ctx:
            parse_yaml("name: t\nfields:\n  - key: j\n    label: J\n    type: json\n"
                       "    default:\n      - 2024-11-14\n")
        self.assertEqual(ctx.exception.details["errors"][0]["loc"],
                         ["body", "fields", 0, "default", 0])

        # What JSON can carry goes through, including a number that looks like a year
        out = self.svc.import_yaml(
            f"name: json-{self.suffix}\n"
            "fields:\n"
            "  - key: j\n"
            "    label: J\n"
            "    type: json\n"
            "    default:\n"
            "      when: '2024-11-14'\n"
            "      replicas: 3\n"
            "      tags: [a, b]\n"
            "      nested: {ok: true}\n")
        self.templates.append(out["template"]["id"])
        self.assertEqual(out["template"]["fields"][0]["default"],
                         {"when": "2024-11-14", "replicas": 3, "tags": ["a", "b"],
                          "nested": {"ok": True}})

    def test_a_document_nested_too_deeply_is_a_422_not_a_500(self):
        """The composer's own RecursionError used to escape the YAMLError handler."""
        with self.assertRaises(FieldValidation) as ctx:
            parse_yaml("name: t\nfields:\n  - key: j\n    label: J\n    type: json\n"
                       "    default: " + "[" * 20000 + "]" * 20000 + "\n")
        error = ctx.exception.details["errors"][0]
        self.assertEqual(error["loc"], ["body", "yaml"])
        self.assertIn("nested too deeply", error["msg"])


class TemplateApiTest(unittest.TestCase):
    """The HTTP shape: routes, status codes and the 422 envelope the front end maps."""

    @classmethod
    def setUpClass(cls):
        write_workflow(WORKFLOW, name="tpl-wf")
        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.client.__exit__(None, None, None)
        finally:
            from clearflight.repositories import bootstrap

            bootstrap(SETTINGS)

    def _name(self) -> str:
        return f"api-tpl-{uuid.uuid4().hex[:6]}"

    def test_create_read_update_delete(self):
        name = self._name()
        r = self.client.post("/api/v1/component-templates", json={
            "name": name, "display": "Micro service",
            "fields": [field("runtime", "select", required=True, show_on_card=True)],
        })
        self.assertEqual(r.status_code, 201, r.text)
        tpl = r.json()
        self.assertEqual(tpl["fields"][0]["key"], "runtime")

        r = self.client.get(f"/api/v1/component-templates/{tpl['id']}")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(tpl["id"], r.json()["id"])

        r = self.client.put(f"/api/v1/component-templates/{tpl['id']}",
                            json={"display": "Renamed"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["display"], "Renamed")
        self.assertEqual(len(r.json()["fields"]), 1)     # fields omitted = unchanged

        r = self.client.delete(f"/api/v1/component-templates/{tpl['id']}")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.client.get(
            f"/api/v1/component-templates/{tpl['id']}").status_code, 404)

    def test_duplicate_name_is_409(self):
        name = self._name()
        body = {"name": name, "fields": []}
        self.assertEqual(self.client.post("/api/v1/component-templates", json=body).status_code,
                         201)
        r = self.client.post("/api/v1/component-templates", json=body)
        self.assertEqual(r.status_code, 409, r.text)

    def test_field_errors_point_at_the_field(self):
        r = self.client.post("/api/v1/component-templates", json={
            "name": self._name(),
            "fields": [field("runtime", "select", options=[])],
        })
        self.assertEqual(r.status_code, 422, r.text)
        errors = r.json()["error"]["details"]["errors"]
        self.assertEqual(errors[0]["loc"], ["body", "fields", 0, "options"])

    def test_component_value_error_points_at_the_key(self):
        name = self._name()
        tpl = self.client.post("/api/v1/component-templates", json={
            "name": name, "fields": [field("replicas", "number")],
        }).json()
        r = self.client.post("/api/v1/components", json={
            "name": f"api-comp-{uuid.uuid4().hex[:6]}", "template": name,
            "custom": {"replicas": "three"}, "pipelines": [{"name": "tpl-wf"}],
        })
        self.assertEqual(r.status_code, 422, r.text)
        errors = r.json()["error"]["details"]["errors"]
        self.assertEqual(errors[0]["loc"], ["body", "custom", "replicas"])
        self.assertEqual(tpl["name"], name)

    def test_custom_without_a_template_is_refused(self):
        """Documented precondition: the server cannot know which keys are legal."""
        comp_name = f"api-comp-{uuid.uuid4().hex[:6]}"
        r = self.client.post("/api/v1/components", json={
            "name": comp_name, "pipelines": [{"name": "tpl-wf"}],
        })
        self.assertEqual(r.status_code, 201, r.text)
        r = self.client.put(f"/api/v1/components/{comp_name}", json={"custom": {"x": "1"}})
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(r.json()["error"]["details"]["errors"][0]["loc"], ["body", "custom"])

    def test_resubmitting_the_same_values_is_200_not_400(self):
        """`PUT display: <unchanged>` answered 200 changed=false; `PUT custom: <unchanged>` used
        to answer 400 in the same endpoint (3.2.0 review)."""
        name = self._name()
        tpl = self.client.post("/api/v1/component-templates", json={
            "name": name, "fields": [field("runtime")],
        }).json()
        comp_name = f"api-comp-{uuid.uuid4().hex[:6]}"
        created = self.client.post("/api/v1/components", json={
            "name": comp_name, "template": name, "custom": {"runtime": "jdk21"},
            "pipelines": [{"name": "tpl-wf"}],
        })
        self.assertEqual(created.status_code, 201, created.text)
        before = created.json()["mtime_ns"]

        r = self.client.put(f"/api/v1/components/{comp_name}", json={"custom": {"runtime": "jdk21"}})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["changed"])
        self.assertEqual(r.json()["mtime_ns"], before, "a no-op still bumped the revision")
        self.assertTrue(tpl["id"])

    def test_check_endpoint_does_not_write(self):
        name = self._name()
        tpl = self.client.post("/api/v1/component-templates", json={
            "name": name, "fields": [field("runtime"), field("oncall")],
        }).json()
        r = self.client.post(f"/api/v1/component-templates/{tpl['id']}/check",
                             json={"fields": [field("runtime")]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["safe"])
        self.assertEqual(len(self.client.get(
            f"/api/v1/component-templates/{tpl['id']}").json()["fields"]), 2)

    def test_missing_template_is_404(self):
        r = self.client.get("/api/v1/component-templates/no-such-id")
        self.assertEqual(r.status_code, 404, r.text)

    def test_export_is_a_yaml_download_named_after_the_template(self):
        name = self._name()
        tpl = self.client.post("/api/v1/component-templates", json={
            "name": name, "display": "Micro service",
            "fields": [field("runtime", "select", required=True)],
        }).json()
        r = self.client.get(f"/api/v1/component-templates/{tpl['id']}/yaml")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("text/yaml", r.headers["content-type"])
        self.assertIn(f'filename="{name}.yml"', r.headers["content-disposition"])
        self.assertIn(f"name: {name}", r.text)
        self.assertIn("key: runtime", r.text)

    def test_import_creates_then_names_the_owner_then_replaces(self):
        name = self._name()
        body = {"yaml": f"name: {name}\nfields:\n  - {{key: runtime, label: Runtime, type: text}}\n"}
        r = self.client.post("/api/v1/component-templates/import", json=body)
        self.assertEqual(r.status_code, 200, r.text)
        created = r.json()
        self.assertTrue(created["created"])
        self.assertEqual(created["template"]["fields"][0]["key"], "runtime")

        # The same document again cannot silently win: the 409 names the template that owns it,
        # which is what the dialog turns into "Replace it".
        r = self.client.post("/api/v1/component-templates/import", json=body)
        self.assertEqual(r.status_code, 409, r.text)
        details = r.json()["error"]["details"]
        self.assertEqual(details["template_id"], created["template"]["id"])
        self.assertEqual(details["name"], name)

        r = self.client.post("/api/v1/component-templates/import", json={
            **body, "template_id": details["template_id"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["created"])
        self.assertEqual(r.json()["template"]["name"], name)

    def test_import_reports_a_bad_document_as_422(self):
        r = self.client.post("/api/v1/component-templates/import", json={
            "yaml": "name: x\nfields:\n  - {key: k, label: K, type: text, default: true}\n"})
        self.assertEqual(r.status_code, 422, r.text)
        error = r.json()["error"]["details"]["errors"][0]
        self.assertEqual(error["loc"], ["body", "fields", 0, "default"])
        self.assertIn("quotes", error["msg"])
