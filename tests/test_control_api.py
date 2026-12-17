"""HTTP-layer tests for Control (release policy).

Why a separate file
-------------------
`test_control.py` tests the evaluator and the service layer, and checks permissions by
calling the `check_*` functions directly. A route scan once showed that **none of the six
Control endpoints was ever really called by a test**. A working service layer does not
prove the endpoints work — dependency injection, the permission `Depends`, the request
body schema and the 422/409 status codes can only be verified over HTTP.

Covered here:
  - GET / PUT / PATCH / DELETE /control/template
  - GET /control/status, POST /control/preview
  - GET /workflows/{name}/compliance
  - block mode really stops a release with 422 (end to end, not just the evaluator
    reporting violations)

Note the template is a **global singleton**: cases must clean up, otherwise block mode
stops releases of other tests.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, wait_until, write_component, write_workflow  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from clearflight.api.app import create_app  # noqa: E402

PASSWORD = "CorrectHorse9"

WORKFLOW = """
name: ctl-wf
stages:
  - name: build
    steps:
      - {name: x, module: shell, args: {cmd: "echo x"}}
"""

# no test stage -> hits require_stage: test
COMPONENT = """
name: ctl-comp
default_version: "1.0.0"
pipelines:
  - id: p1
    name: ctl-wf
"""

RULES = [
    {"id": "has-build", "type": "require_stage", "name": "build", "severity": "error"},
    {"id": "has-test", "type": "require_stage", "name": "test", "severity": "error"},
]

# A declared approval gate: `require_step(trigger: manual)` must mean this step really waits.
GATED_WORKFLOW = """
name: ctl-gated
stages:
  - name: deploy
    steps:
      - name: sign-off
        module: shell
        args: {cmd: "echo approved"}
        trigger: manual
"""

POLICY_YAML = """\
name: platform baseline
description: from a file
enabled: true
enforcement: warn
rules:
  - id: has-build
    type: require_stage
    name: build
    severity: error
  - id: has-test
    type: require_stage
    name: test
    severity: error
"""


def _clear_users() -> None:
    r = repos()
    for u in r.users.list():
        r.users.delete(u["id"])


def _drop_template() -> None:
    """Remove the template and invalidate the cache."""
    from clearflight.services.control import ControlService

    try:
        ControlService(settings=SETTINGS, repos=repos()).remove(actor="test-cleanup")
    except Exception:
        pass


class TestControlApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _clear_users()
        _drop_template()
        write_workflow(WORKFLOW, name="ctl-wf")
        write_component(COMPONENT, name="ctl-comp")
        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()
        cls.admin = cls._register("ctl-admin")      # the first one -> system administrator
        cls.dev = cls._register("ctl-dev")

    @classmethod
    def tearDownClass(cls):
        try:
            cls.client.__exit__(None, None, None)
        finally:
            _drop_template()
            _clear_users()

    def setUp(self):
        _drop_template()

    def tearDown(self):
        _drop_template()

    @classmethod
    def _register(cls, username: str) -> dict:
        r = cls.client.post("/api/v1/auth/register",
                            headers={"X-ClearFlight-Return-Token": "1"},
                            json={"username": username, "password": PASSWORD})
        assert r.status_code == 201, r.text
        return {"Authorization": f"Bearer {r.json()['token']}"}

    # ------------------------------------------------------------------ read

    def test_template_is_null_before_configured(self):
        r = self.client.get("/api/v1/control/template", headers=self.dev)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNone(r.json()["template"])

    # ------------------------------------------------------------------ write

    def test_put_requires_system_admin(self):
        r = self.client.put("/api/v1/control/template", headers=self.dev,
                            json={"name": "x", "rules": []})
        self.assertEqual(r.status_code, 403, r.text)
        self.assertEqual(r.json()["error"]["code"], "forbidden")

    def test_put_creates_and_get_returns_it(self):
        r = self.client.put("/api/v1/control/template", headers=self.admin, json={
            "name": "platform baseline", "description": "demo", "rules": RULES,
            "enforcement": "warn",
        })
        self.assertEqual(r.status_code, 200, r.text)
        item = r.json()["template"]
        self.assertEqual(item["name"], "platform baseline")
        self.assertEqual(item["version"], 1)
        self.assertEqual(item["enforcement"], "warn")
        self.assertEqual([x["id"] for x in item["rules"]], ["has-build", "has-test"])

        got = self.client.get("/api/v1/control/template", headers=self.dev)
        self.assertEqual(got.json()["template"]["version"], 1)
        self.assertEqual(got.json()["template"]["updated_by"], "ctl-admin")

    def test_put_rejects_invalid_rule(self):
        # require_step without stage -> lint must reject it and nothing is persisted
        r = self.client.put("/api/v1/control/template", headers=self.admin, json={
            "name": "bad rule", "rules": [{"id": "x", "type": "require_step"}],
        })
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("Invalid rules", r.json()["error"]["message"])
        self.assertIsNone(self.client.get("/api/v1/control/template",
                                          headers=self.admin).json()["template"])

    def test_put_expected_version_conflict(self):
        self.client.put("/api/v1/control/template", headers=self.admin,
                        json={"name": "v1", "rules": RULES})
        # assumed to still be 0 (absent), but it is already 1
        r = self.client.put("/api/v1/control/template", headers=self.admin,
                            json={"name": "v2", "rules": RULES, "expected_version": 0})
        self.assertEqual(r.status_code, 409, r.text)

        r = self.client.put("/api/v1/control/template", headers=self.admin,
                            json={"name": "v2", "rules": RULES, "expected_version": 1})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["template"]["version"], 2)

    def test_patch_changes_enforcement_only(self):
        self.client.put("/api/v1/control/template", headers=self.admin,
                        json={"name": "baseline", "rules": RULES, "enforcement": "off"})
        r = self.client.patch("/api/v1/control/template", headers=self.admin,
                              json={"enforcement": "block"})
        self.assertEqual(r.status_code, 200, r.text)
        item = r.json()["template"]
        self.assertEqual(item["enforcement"], "block")
        self.assertEqual(len(item["rules"]), 2, "PATCH must not touch the rules")
        # The version only tracks the **rule content**: enforcement is an ops switch, and
        # bumping the version on every flip would make numbers like "platform baseline v17"
        # meaningless. Look in the audit log for the change history.
        self.assertEqual(item["version"], 1)

    def test_patch_requires_system_admin(self):
        self.client.put("/api/v1/control/template", headers=self.admin,
                        json={"name": "baseline", "rules": RULES})
        r = self.client.patch("/api/v1/control/template", headers=self.dev,
                              json={"enabled": False})
        self.assertEqual(r.status_code, 403, r.text)

    def test_delete_removes_template(self):
        self.client.put("/api/v1/control/template", headers=self.admin,
                        json={"name": "baseline", "rules": RULES})
        r = self.client.delete("/api/v1/control/template", headers=self.admin)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNone(self.client.get("/api/v1/control/template",
                                          headers=self.admin).json()["template"])

    def test_delete_requires_system_admin(self):
        r = self.client.delete("/api/v1/control/template", headers=self.dev)
        self.assertEqual(r.status_code, 403, r.text)

    # ------------------------------------------------------------------ impact

    def test_status_requires_system_admin(self):
        r = self.client.get("/api/v1/control/status", headers=self.dev)
        self.assertEqual(r.status_code, 403, r.text)

    def test_status_reports_violations_even_when_off(self):
        """off only means "do not block", not "do not evaluate".

        Otherwise a fresh template gives no way to judge whether to enable it.
        """
        self.client.put("/api/v1/control/template", headers=self.admin,
                        json={"name": "baseline", "rules": RULES, "enforcement": "off"})
        r = self.client.get("/api/v1/control/status?refresh=1", headers=self.admin)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        for key in ("applications", "workflows", "compliant", "violating", "items"):
            self.assertIn(key, body)
        bad = [x for x in body["items"] if not x["compliant"]]
        self.assertTrue(bad, "ctl-wf has no test stage, it must count as a violation")
        mine = next(x for x in bad if x["workflow"] == "ctl-wf")
        self.assertGreaterEqual(mine["errors"], 1)
        self.assertFalse(mine["blocked"], "off mode must not be marked blocked")

    def test_preview_does_not_persist(self):
        r = self.client.post("/api/v1/control/preview", headers=self.admin,
                             json={"rules": RULES})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("items", r.json())
        self.assertIsNone(self.client.get("/api/v1/control/template",
                                          headers=self.admin).json()["template"],
                          "A preview must not persist anything")

    def test_preview_requires_system_admin(self):
        r = self.client.post("/api/v1/control/preview", headers=self.dev,
                             json={"rules": RULES})
        self.assertEqual(r.status_code, 403, r.text)

    # ------------------------------------------------------------------ single workflow check

    def test_compliance_reports_not_enforced_when_no_template(self):
        r = self.client.get("/api/v1/workflows/ctl-wf/compliance", headers=self.dev)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertFalse(body["enforced"])
        self.assertEqual(body["reason"], "no_template")

    def test_compliance_evaluates_when_enforced(self):
        self.client.put("/api/v1/control/template", headers=self.admin,
                        json={"name": "baseline", "rules": RULES, "enforcement": "warn"})
        r = self.client.get("/api/v1/workflows/ctl-wf/compliance", headers=self.dev)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["enforced"])
        self.assertFalse(body["compliant"])
        self.assertEqual([v["rule_id"] for v in body["violations"]], ["has-test"])

    # ------------------------------------------------------------------ YAML transport

    def test_export_is_a_file_that_round_trips(self):
        self.client.put("/api/v1/control/template", headers=self.admin, json={
            "name": "platform baseline", "description": "demo", "rules": RULES,
            "enforcement": "warn",
        })
        r = self.client.get("/api/v1/control/template/yaml", headers=self.dev)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.headers["content-type"].startswith("text/yaml"), r.headers)
        self.assertIn("attachment;", r.headers["content-disposition"])
        # The policy name is free text; the file name has to survive a file system.
        self.assertIn('filename="platform-baseline.yml"', r.headers["content-disposition"])
        self.assertTrue(r.text.startswith("# ClearFlight release policy."), r.text)

        # Not a summary: the file is the whole policy, and reading it back gives the same thing.
        from clearflight.services.control import parse_yaml
        parsed = parse_yaml(r.text)
        self.assertEqual(parsed["name"], "platform baseline")
        self.assertEqual(parsed["description"], "demo")
        self.assertTrue(parsed["enabled"])
        self.assertEqual(parsed["enforcement"], "warn")
        self.assertEqual([x["id"] for x in parsed["rules"]], ["has-build", "has-test"])

    def test_export_without_a_policy_is_404(self):
        r = self.client.get("/api/v1/control/template/yaml", headers=self.admin)
        self.assertEqual(r.status_code, 404, r.text)

    def test_export_requires_login(self):
        # `self.client` already carries the cookie from registering, so a request without
        # headers would still be authenticated. A fresh client has an empty cookie jar.
        anon = TestClient(self.app)
        r = anon.get("/api/v1/control/template/yaml")
        self.assertEqual(r.status_code, 401, r.text)

    def test_import_creates_the_policy(self):
        r = self.client.post("/api/v1/control/template/import", headers=self.admin,
                             json={"yaml": POLICY_YAML})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["created"])
        item = body["template"]
        self.assertEqual(item["version"], 1)
        self.assertEqual(item["name"], "platform baseline")
        self.assertEqual(item["enforcement"], "warn")
        self.assertEqual(len(item["rules"]), 2)
        self.assertEqual(item["updated_by"], "ctl-admin")

        got = self.client.get("/api/v1/control/template", headers=self.dev).json()["template"]
        self.assertEqual(got["description"], "from a file")

    def test_import_replaces_and_bumps_the_version(self):
        self.client.put("/api/v1/control/template", headers=self.admin,
                        json={"name": "old", "rules": [], "enforcement": "off"})
        r = self.client.post("/api/v1/control/template/import", headers=self.admin,
                             json={"yaml": POLICY_YAML, "expected_version": 1})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertFalse(body["created"])
        self.assertEqual(body["template"]["version"], 2)
        self.assertEqual(body["template"]["name"], "platform baseline")

    def test_import_refuses_a_stale_expected_version(self):
        self.client.put("/api/v1/control/template", headers=self.admin,
                        json={"name": "v1", "rules": RULES})
        r = self.client.post("/api/v1/control/template/import", headers=self.admin,
                             json={"yaml": POLICY_YAML, "expected_version": 0})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["error"]["details"]["current_version"], 1)
        # the refused import changed nothing
        self.assertEqual(self.client.get("/api/v1/control/template",
                                         headers=self.admin).json()["template"]["name"], "v1")

    def test_import_requires_system_admin(self):
        r = self.client.post("/api/v1/control/template/import", headers=self.dev,
                             json={"yaml": POLICY_YAML})
        self.assertEqual(r.status_code, 403, r.text)
        self.assertIsNone(self.client.get("/api/v1/control/template",
                                          headers=self.dev).json()["template"])

    def test_import_rejects_an_unknown_key(self):
        # `enforce` instead of `enforcement`: silently ignoring it would leave the administrator
        # believing the policy is in force.
        r = self.client.post("/api/v1/control/template/import", headers=self.admin,
                             json={"yaml": "name: typo\nenforce: block\nrules: []\n"})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("Unknown keys: enforce", r.json()["error"]["message"])

    def test_import_rejects_invalid_rules_and_stores_nothing(self):
        r = self.client.post("/api/v1/control/template/import", headers=self.admin,
                             json={"yaml": "name: bad\nrules:\n  - id: x\n    type: require_step\n"})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("Invalid rules", r.json()["error"]["message"])
        self.assertIsNone(self.client.get("/api/v1/control/template",
                                          headers=self.admin).json()["template"])

    def test_import_of_a_partial_file_keeps_the_current_switch_and_level(self):
        self.client.put("/api/v1/control/template", headers=self.admin, json={
            "name": "kept name", "rules": RULES, "enabled": False, "enforcement": "block",
        })
        partial = ("rules:\n"
                   "  - id: has-build\n"
                   "    type: require_stage\n"
                   "    name: build\n")
        r = self.client.post("/api/v1/control/template/import", headers=self.admin,
                             json={"yaml": partial})
        self.assertEqual(r.status_code, 200, r.text)
        item = r.json()["template"]
        self.assertEqual(item["name"], "kept name")
        self.assertFalse(item["enabled"])
        self.assertEqual(item["enforcement"], "block")
        self.assertEqual([x["id"] for x in item["rules"]], ["has-build"])

    def test_import_is_recorded_as_coming_from_a_file(self):
        self.client.post("/api/v1/control/template/import", headers=self.admin,
                         json={"yaml": POLICY_YAML})
        rows = repos().audit.page(action="control.template.update", limit=1)["items"]
        self.assertTrue(rows)
        self.assertEqual(rows[0]["details"]["origin"], "yaml")
        self.assertEqual(rows[0]["actor"], "ctl-admin")

    def test_editor_saves_are_recorded_as_api(self):
        self.client.put("/api/v1/control/template", headers=self.admin,
                        json={"name": "baseline", "rules": RULES})
        rows = repos().audit.page(action="control.template.update", limit=1)["items"]
        self.assertEqual(rows[0]["details"]["origin"], "api")

    # ------------------------------------------------------------------ end-to-end gate

    def test_block_mode_stops_release_with_422(self):
        """The evaluator returning violations is not the same as a release being blocked.

        The gate lives in RunService, so only an HTTP call verifies it.
        """
        self.client.put("/api/v1/control/template", headers=self.admin,
                        json={"name": "baseline", "rules": RULES, "enforcement": "block"})
        r = self.client.post("/api/v1/releases", headers=self.dev,
                             json={"component": "ctl-comp", "version": "9.9.9"})
        self.assertEqual(r.status_code, 422, r.text)
        err = r.json()["error"]
        self.assertEqual(err["code"], "policy_violation")
        self.assertEqual([v["rule_id"] for v in err["details"]["violations"]], ["has-test"])

    def test_warn_mode_allows_release(self):
        self.client.put("/api/v1/control/template", headers=self.admin,
                        json={"name": "baseline", "rules": RULES, "enforcement": "warn"})
        r = self.client.post("/api/v1/releases", headers=self.dev,
                             json={"component": "ctl-comp", "version": "9.9.8"})
        self.assertIn(r.status_code, (200, 201), r.text)

    def test_required_approval_really_waits(self):
        """`require_step(trigger: manual)` used to be satisfied on paper only: the rule saw the
        declaration while the engine skipped it (the per-run auto-approve default). The run
        this gate lets through must now stop at that step."""
        write_workflow(GATED_WORKFLOW, name="ctl-gated")
        self.client.put("/api/v1/control/template", headers=self.admin, json={
            "name": "needs approval",
            "rules": [{"id": "sign-off", "type": "require_step", "stage": "deploy",
                       "trigger": "manual", "severity": "error"}],
            "enforcement": "block",
        })
        r = self.client.post("/api/v1/runs", headers=self.dev, json={"workflow": "ctl-gated"})
        self.assertEqual(r.status_code, 201, r.text)
        rid = r.json()["id"]
        self.addCleanup(lambda: repos().runs.delete(rid))

        wait_until(lambda: any(row["name"] == "sign-off" and row["status"] == "waiting"
                               for row in repos().steps.list_by_run(rid)), timeout=20)
        self.assertEqual((repos().runs.get(rid) or {}).get("status"), "waiting")


if __name__ == "__main__":
    unittest.main()
