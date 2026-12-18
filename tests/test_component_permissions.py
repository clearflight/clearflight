"""Component write permissions: only an application admin may change the release definition.

Product rule: a component defines "how this application releases",
- read: application members
- create / edit metadata / edit pipeline bindings / set the default pipeline: **application admin**
- release, run: application members (unchanged)

A system administrator passes for every application, just like the ops token and the
anonymous access on an empty database.
"""
from __future__ import annotations

import csv
import io
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, write_component, write_workflow  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from clearflight.api.app import create_app  # noqa: E402

PASSWORD = "CorrectHorse9"

WORKFLOW = """
name: perm-wf
stages:
  - name: build
    steps:
      - {name: x, module: shell, args: {cmd: "echo x"}}
"""

# Note: the Component model is extra="forbid", one unknown key makes the whole file fail
# to load (discover_components skips it silently), so no custom fields here.
COMPONENT = """
# hand-written component: comments must survive an edit
name: perm-comp
display: permission test
owner: alice
default_version: "1.0.0"

# the bindings must not be touched by a metadata edit either
pipelines:
  - id: p1
    name: perm-wf
"""


def _clear_users() -> None:
    r = repos()
    for u in r.users.list():
        r.users.delete(u["id"])


class TestComponentWritePermission(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _clear_users()
        write_workflow(WORKFLOW, name="perm-wf")
        write_component(COMPONENT, name="perm-comp")
        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()
        # the first registrant becomes the admin of default (and a system administrator)
        cls.admin = cls._register("perm-admin")
        cls.dev = cls._register("perm-dev")

    @classmethod
    def tearDownClass(cls):
        try:
            cls.client.__exit__(None, None, None)
        finally:
            _clear_users()

    @classmethod
    def _register(cls, username: str) -> dict:
        r = cls.client.post("/api/v1/auth/register",
                            headers={"X-ClearFlight-Return-Token": "1"},
                            json={"username": username, "password": PASSWORD})
        assert r.status_code == 201, r.text
        body = r.json()
        return {"Authorization": f"Bearer {body['token']}"}

    def _new_component(self, who: dict, name: str):
        return self.client.post("/api/v1/components", headers=who, json={
            "name": name, "display": name, "pipelines": [{"name": "perm-wf"}],
        })

    # ---------------------------------------------------------------- denied

    def test_developer_cannot_create(self):
        r = self._new_component(self.dev, "dev-made")
        self.assertEqual(r.status_code, 403, r.text)
        self.assertEqual(r.json()["error"]["code"], "forbidden")

    def test_developer_cannot_update_metadata(self):
        r = self.client.put("/api/v1/components/perm-comp", headers=self.dev,
                            json={"display": "changed-by-dev"})
        self.assertEqual(r.status_code, 403, r.text)

    def test_developer_cannot_update_pipelines(self):
        r = self.client.put("/api/v1/components/perm-comp/pipelines", headers=self.dev,
                            json={"pipelines": [{"name": "perm-wf"}]})
        self.assertEqual(r.status_code, 403, r.text)

    def test_developer_cannot_set_default(self):
        r = self.client.put("/api/v1/components/perm-comp/default-pipeline",
                            headers=self.dev, json={"id": "p1"})
        self.assertEqual(r.status_code, 403, r.text)

    def test_developer_cannot_delete(self):
        r = self.client.delete("/api/v1/components/perm-comp", headers=self.dev)
        self.assertEqual(r.status_code, 403, r.text)

    def test_developer_cannot_bulk_label(self):
        """Labels are part of "how this application releases", so the bulk button is admin-only too."""
        r = self.client.post("/api/v1/components/tags", headers=self.dev,
                             json={"names": ["perm-comp"], "add": ["dev-only"]})
        self.assertEqual(r.status_code, 403, r.text)
        got = self.client.get("/api/v1/components/perm-comp", headers=self.admin)
        self.assertNotIn("dev-only", got.json()["tags"])

    def test_developer_can_still_read(self):
        r = self.client.get("/api/v1/components", headers=self.dev)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("perm-comp", [c["name"] for c in r.json()])

    def test_export_all_components_json(self):
        """Export is read-only, so a member may download every component with all its fields."""
        r = self.client.get("/api/v1/components/export", headers=self.dev)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.headers["content-type"].startswith("application/json"))
        self.assertIn("components-default.json", r.headers["content-disposition"])
        body = r.json()
        self.assertEqual(body["count"], len(body["components"]))
        self.assertEqual(body["application_id"], "default")
        self.assertIn("exported_at", body)
        row = next(c for c in body["components"] if c["name"] == "perm-comp")
        for key in ("display", "description", "repo", "branch", "owner", "tags",
                    "default_version", "last_version", "next_version", "build_file",
                    "template", "custom", "pipelines", "last_release"):
            self.assertIn(key, row)

    def test_export_all_components_csv(self):
        r = self.client.get("/api/v1/components/export?format=csv", headers=self.dev)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.headers["content-type"].startswith("text/csv"))
        self.assertIn("components-default.csv", r.headers["content-disposition"])
        text = r.text.lstrip("\ufeff")
        rows = list(csv.DictReader(io.StringIO(text)))
        self.assertIn("perm-comp", [row["name"] for row in rows])
        row = next(row for row in rows if row["name"] == "perm-comp")
        self.assertEqual(row["owner"], "alice")
        self.assertIn("name", row)
        self.assertIn("pipelines", row)
        self.assertIn("custom", row)

    def test_export_rejects_unknown_format(self):
        r = self.client.get("/api/v1/components/export?format=xml", headers=self.dev)
        self.assertEqual(r.status_code, 422, r.text)

    # ---------------------------------------------------------------- allowed

    def test_admin_can_create(self):
        r = self._new_component(self.admin, "admin-made")
        self.assertEqual(r.status_code, 201, r.text)

    def test_admin_can_update_metadata(self):
        r = self.client.put("/api/v1/components/perm-comp", headers=self.admin, json={
            "display": "permission test (edited)",
            "description": "one line",
            "default_version": "1.1.0",
        })
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["display"], "permission test (edited)")
        self.assertEqual(body["description"], "one line")
        self.assertEqual(body["default_version"], "1.1.0")
        # omitted fields keep their value
        self.assertEqual(body["owner"], "alice")
        # pipelines and custom fields must not be lost
        self.assertEqual([p["id"] for p in body["pipelines"]], ["p1"])

    def test_admin_can_bulk_label(self):
        r = self.client.post("/api/v1/components/tags", headers=self.admin,
                             json={"names": ["perm-comp"], "add": ["prod", "core"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["updated"], 1, r.text)
        got = self.client.get("/api/v1/components/perm-comp", headers=self.admin).json()
        self.assertEqual(sorted(got["tags"]), sorted(["prod", "core"]))

    def test_admin_can_update_pipelines(self):
        r = self.client.put("/api/v1/components/perm-comp/pipelines", headers=self.admin,
                            json={"pipelines": [{"name": "perm-wf", "env": "prod"}]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["pipelines"][0]["env"], "prod")

    # ---------------------------------------------------------------- semantics

    def test_noop_update_does_not_touch_mtime(self):
        got = self.client.get("/api/v1/components/perm-comp", headers=self.admin)
        self.assertEqual(got.status_code, 200, got.text)
        before = got.json()["mtime_ns"]
        r = self.client.put("/api/v1/components/perm-comp", headers=self.admin,
                            json={"display": "permission test (edited)"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["changed"])
        self.assertEqual(r.json()["mtime_ns"], before, "No change means no write")

    def test_stale_mtime_conflicts(self):
        r = self.client.put("/api/v1/components/perm-comp", headers=self.admin, json={
            "display": "concurrent", "expected_mtime_ns": "1",
        })
        self.assertEqual(r.status_code, 409, r.text)

    def test_name_is_not_updatable(self):
        r = self.client.put("/api/v1/components/perm-comp", headers=self.admin,
                            json={"name": "renamed"})
        self.assertEqual(r.status_code, 422, r.text)

    def test_empty_body_rejected(self):
        r = self.client.put("/api/v1/components/perm-comp", headers=self.admin, json={})
        self.assertEqual(r.status_code, 400, r.text)

    def test_missing_component_404(self):
        r = self.client.put("/api/v1/components/nope-nope", headers=self.admin,
                            json={"display": "x"})
        self.assertEqual(r.status_code, 404, r.text)

    # ---------------------------------------------------------------- templates

    def test_developer_cannot_create_template(self):
        """A template decides what every component in the application looks like, so it
        follows the component rule: read for members, write for admins."""
        r = self.client.post("/api/v1/component-templates", headers=self.dev,
                             json={"name": "dev-made-tpl", "fields": []})
        self.assertEqual(r.status_code, 403, r.text)
        self.assertEqual(r.json()["error"]["code"], "forbidden")

    def test_admin_creates_template_developer_reads_but_cannot_write(self):
        r = self.client.post("/api/v1/component-templates", headers=self.admin, json={
            "name": "perm-tpl", "display": "Permission template",
            "fields": [{"key": "runtime", "label": "Runtime", "type": "text"}],
        })
        self.assertEqual(r.status_code, 201, r.text)
        tid = r.json()["id"]

        listed = self.client.get("/api/v1/component-templates", headers=self.dev)
        self.assertEqual(listed.status_code, 200, r.text)
        self.assertIn(tid, [t["id"] for t in listed.json()])

        self.assertEqual(self.client.put(
            f"/api/v1/component-templates/{tid}", headers=self.dev,
            json={"display": "changed-by-dev"}).status_code, 403)
        self.assertEqual(self.client.delete(
            f"/api/v1/component-templates/{tid}", headers=self.dev).status_code, 403)
        self.assertEqual(self.client.post(
            f"/api/v1/component-templates/{tid}/check", headers=self.dev,
            json={"fields": []}).status_code, 403)

    def test_admin_can_bind_template_to_component(self):
        tpl = self.client.post("/api/v1/component-templates", headers=self.admin, json={
            "name": "perm-bind-tpl",
            "fields": [{"key": "runtime", "label": "Runtime", "type": "text",
                        "default": "jdk17", "show_on_card": True}],
        })
        self.assertEqual(tpl.status_code, 201, tpl.text)
        r = self.client.post("/api/v1/components", headers=self.admin, json={
            "name": "perm-templated", "template": "perm-bind-tpl",
            "pipelines": [{"name": "perm-wf"}],
        })
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(r.json()["custom"], {"runtime": "jdk17"})
        self.assertEqual(r.json()["template"]["name"], "perm-bind-tpl")


class TestAdminCheckHelpers(unittest.TestCase):
    """Pure-function behaviour of the permission checks, without HTTP."""

    def test_system_admin_passes_every_app(self):
        from clearflight.api.deps import check_app_admin
        from clearflight.core.security import Principal

        check_app_admin(Principal("root", is_system_admin=True), "some-other-app")

    def test_member_role_required(self):
        from clearflight.api.deps import check_app_admin
        from clearflight.core.security import Principal
        from clearflight.services.errors import Forbidden

        dev = Principal("bob", app_roles={"app1": "developer"})
        with self.assertRaises(Forbidden):
            check_app_admin(dev, "app1")
        check_app_admin(Principal("alice", app_roles={"app1": "admin"}), "app1")


if __name__ == "__main__":
    unittest.main()
