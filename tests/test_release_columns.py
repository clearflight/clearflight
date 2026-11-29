"""Configurable stage columns of the release ledger (2.10.0).

Before this the header was derived from **the page currently on screen**: page 2 could add a
column, and the order was hard-coded. These cases pin the replacement: a per-application layout
that is seeded from real history, never widens by itself, and is shared by everyone.

Two layers are covered on purpose:

* the service layer, with hand-written runs/stages, for the seeding rules (latest workflow's
  order, "no invented stages", "new stage appended hidden");
* the HTTP layer, for the contract (route not swallowed by `/{release_id}`, 422 on duplicates,
  403 for a non-admin, audit row written).
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from clearflight.api.app import create_app  # noqa: E402
from clearflight.services.releases import ReleaseService  # noqa: E402

PASSWORD = "LedgerCols9"
APP = "760000000000001"
APP_SEED = "760000000000002"
STANDARD = ["build", "deployment", "test", "release", "post-release"]

_SHARED = {}


def _clear_users() -> None:
    r = repos()
    for u in r.users.list():
        r.users.delete(u["id"])


def _drop_application(app_id: str) -> None:
    try:
        repos().applications.purge(app_id)
    except Exception:
        pass
    try:
        with repos().pool.transaction() as conn:
            conn.execute("DELETE FROM release_ledger_columns WHERE application_id=%s", (app_id,))
    except Exception:
        pass


def _shared():
    if _SHARED:
        return _SHARED
    _clear_users()
    for app_id in (APP, APP_SEED):
        _drop_application(app_id)
    app = create_app(SETTINGS)
    client = TestClient(app)
    client.__enter__()

    r = client.post("/api/v1/auth/register",
                    headers={"X-ClearFlight-Return-Token": "1"},
                    json={"username": "lc-admin", "password": PASSWORD})
    assert r.status_code == 201, r.text
    admin = {"token": r.json()["token"], "user": r.json()["user"]}

    r = client.post("/api/v1/auth/register",
                    headers={"X-ClearFlight-Return-Token": "1"},
                    json={"username": "lc-plain", "password": PASSWORD})
    assert r.status_code == 201, r.text
    plain = {"token": r.json()["token"], "user": r.json()["user"]}

    r = client.post("/api/v1/applications",
                    headers={"Authorization": f"Bearer {admin['token']}"},
                    json={"id": APP, "name": "Ledger columns"})
    assert r.status_code in (201, 409), r.text
    r = client.post(f"/api/v1/applications/{APP}/members",
                    headers={"Authorization": f"Bearer {admin['token']}"},
                    json={"username": "lc-plain", "role": "developer"})
    assert r.status_code in (200, 201, 409), r.text
    _SHARED.update(app=app, client=client, admin=admin, plain=plain)
    return _SHARED


def tearDownModule() -> None:
    for app_id in (APP, APP_SEED):
        _drop_application(app_id)
    _clear_users()


class _Api(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        shared = _shared()
        cls.client = shared["client"]
        cls.admin = shared["admin"]
        cls.plain = shared["plain"]

    def hdr(self, who="admin", **extra):
        token = (self.admin if who == "admin" else self.plain)["token"]
        return {"Authorization": f"Bearer {token}", "X-Application-ID": APP, **extra}

    def get_columns(self, who="admin"):
        r = self.client.get("/api/v1/releases/columns", headers=self.hdr(who))
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["columns"]

    def put_columns(self, columns, who="admin"):
        return self.client.put("/api/v1/releases/columns", headers=self.hdr(who),
                               json={"columns": columns})


class TestLedgerColumnsApi(_Api):
    def test_new_application_gets_the_built_in_flow(self):
        cols = self.get_columns()
        self.assertEqual([c["name"] for c in cols], STANDARD)
        for c in cols:
            self.assertTrue(c["visible"])
            self.assertTrue(c["standard"])
            self.assertFalse(c["seen"], "nothing released yet, so nothing has been seen")
            self.assertEqual(c["label"], "")

    def test_columns_route_is_not_treated_as_a_release_id(self):
        """`/releases/columns` is declared before `/{release_id}`; the other way round this is a 400."""
        self.assertEqual(self.client.get("/api/v1/releases/columns",
                                         headers=self.hdr()).status_code, 200)
        bad = self.client.get("/api/v1/releases/abcdefabcdef", headers=self.hdr())
        self.assertEqual(bad.status_code, 404)

    def test_admin_saves_order_label_and_visibility(self):
        try:
            layout = [
                {"name": "build", "label": "Compile", "visible": True},
                {"name": "security-scan", "label": "", "visible": True},
                {"name": "deployment", "label": "", "visible": False},
                {"name": "release", "label": "", "visible": True},
            ]
            r = self.put_columns(layout)
            self.assertEqual(r.status_code, 200, r.text)
            cols = r.json()["columns"]
            self.assertEqual([c["name"] for c in cols],
                             ["build", "security-scan", "deployment", "release"])
            self.assertEqual(cols[0]["label"], "Compile")
            self.assertFalse(cols[2]["visible"])
            # Not standard, and never released: still allowed, it is configuration ahead of the
            # first run rather than a mistake.
            self.assertFalse(cols[1]["standard"])
            self.assertFalse(cols[1]["seen"])

            self.assertEqual([c["name"] for c in self.get_columns()],
                             ["build", "security-scan", "deployment", "release"])

            with repos().pool.acquire() as conn:
                row = conn.execute(
                    "SELECT details_json FROM audit_logs WHERE action='release.columns.update'"
                    " AND application_id=%s ORDER BY created_at DESC LIMIT 1", (APP,)).fetchone()
            self.assertIsNotNone(row, "saving the layout is a governance action, it must be audited")
            self.assertIn('"columns": 4', row["details_json"])
        finally:
            self.put_columns([])

    def test_hidden_columns_stay_hidden(self):
        try:
            self.put_columns([{"name": "build", "visible": False},
                              {"name": "release", "visible": True}])
            cols = self.get_columns()
            self.assertEqual(len(cols), 2)
            self.assertFalse(cols[0]["visible"])
            self.assertTrue(cols[1]["visible"])
        finally:
            self.put_columns([])

    def test_empty_list_resets(self):
        self.put_columns([{"name": "build", "label": "x", "visible": False}])
        r = self.put_columns([])
        self.assertEqual(r.status_code, 200, r.text)
        cols = r.json()["columns"]
        self.assertEqual([c["name"] for c in cols], STANDARD)
        self.assertTrue(all(c["visible"] and not c["label"] for c in cols))

    def test_duplicate_names_are_a_validation_error(self):
        r = self.put_columns([{"name": "build"}, {"name": "build"}])
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(r.json()["error"]["code"], "validation_error")

    def test_unknown_field_rejected(self):
        r = self.put_columns([{"name": "build", "colour": "red"}])
        self.assertEqual(r.status_code, 422, r.text)

    def test_member_can_read_but_not_write(self):
        cols = self.get_columns("plain")
        self.assertEqual([c["name"] for c in cols], STANDARD)
        r = self.put_columns([{"name": "build"}], who="plain")
        self.assertEqual(r.status_code, 403, r.text)
        self.assertEqual(r.json()["error"]["code"], "forbidden")


class TestLedgerColumnSeeding(unittest.TestCase):
    """Service layer: the header must come from history, not from the page on screen."""

    APP = APP_SEED
    created: list[str] = []

    def setUp(self):
        self.created = []
        _drop_application(self.APP)
        self.svc = ReleaseService(repos(), SETTINGS, application_id=self.APP)

    def tearDown(self):
        with repos().pool.transaction() as conn:
            for run_id in self.created:
                conn.execute("DELETE FROM runs WHERE id=%s", (run_id,))
                conn.execute("DELETE FROM releases WHERE run_id=%s", (run_id,))
            conn.execute("DELETE FROM release_ledger_columns WHERE application_id=%s",
                         (self.APP,))

    def seed_release(self, run_id: str, stages: list[tuple[str, str]],
                     created_at: str) -> None:
        """One release + its stage rows, with an explicit timestamp (order matters here)."""
        self.created.append(run_id)
        with repos().pool.transaction() as conn:
            conn.execute(
                "INSERT INTO runs(id, application_id, workflow, workflow_path, status, backend,"
                " params_json, created_at, message)"
                " VALUES(%s,%s,'w','','success','local','{}',%s,'')",
                (run_id, self.APP, created_at))
            for i, (name, display) in enumerate(stages):
                conn.execute(
                    "INSERT INTO stage_runs(id, run_id, name, display, position, status)"
                    " VALUES(%s,%s,%s,%s,%s,'success')",
                    (f"{run_id}-s{i}", run_id, name, display, i))
            conn.execute(
                "INSERT INTO releases(id, application_id, component, version, env, workflow,"
                " run_id, status, created_at)"
                " VALUES(%s,%s,'c','1.0.0','default','w',%s,'success',%s)",
                (f"rel-{run_id}", self.APP, run_id, created_at))

    def names(self):
        return [c["name"] for c in self.svc.columns()["columns"]]

    def test_order_comes_from_the_latest_release(self):
        self.seed_release("lc1", [("build", "Build"), ("deployment", "Deploy"),
                                  ("release", "Release")], "2026-01-01T00:00:00+00:00")
        self.seed_release("lc2", [("build", "Build"), ("security-scan", "Security scan"),
                                  ("release", "Release")], "2026-02-01T00:00:00+00:00")
        # Standard stages that ever ran keep their canonical order; the newest workflow's extra
        # stage follows them (it is not promoted above the standard flow).
        self.assertEqual(self.names(), ["build", "deployment", "release", "security-scan"])

    def test_stages_that_never_ran_are_not_invented(self):
        self.seed_release("lc3", [("build", "Build"), ("release", "Release")],
                          "2026-03-01T00:00:00+00:00")
        self.assertEqual(self.names(), ["build", "release"])

    def test_a_new_stage_arrives_hidden(self):
        self.seed_release("lc4", [("build", "Build")], "2026-04-01T00:00:00+00:00")
        # Only what actually ran: a fresh application does not get four empty columns
        self.assertEqual(self.names(), ["build"])
        # A later workflow introduces a stage nobody configured: appended, but not shown.
        self.seed_release("lc5", [("build", "Build"), ("canary", "Canary")],
                          "2026-05-01T00:00:00+00:00")
        cols = self.svc.columns()["columns"]
        self.assertEqual([c["name"] for c in cols][-1], "canary")
        self.assertFalse(cols[-1]["visible"])
        self.assertTrue(cols[-1]["seen"])
        self.assertEqual(cols[-1]["display"], "Canary")

    def test_display_name_reaches_the_client(self):
        self.seed_release("lc6", [("build", "Compile and build")], "2026-06-01T00:00:00+00:00")
        cols = {c["name"]: c for c in self.svc.columns()["columns"]}
        self.assertEqual(cols["build"]["display"], "Compile and build")

    def test_layout_survives_a_new_page(self):
        """The whole point: paging must not change the header."""
        self.seed_release("lc7", [("build", "Build"), ("release", "Release")],
                          "2026-07-01T00:00:00+00:00")
        first = self.names()
        self.seed_release("lc8", [("build", "Build"), ("hotfix", "Hotfix")],
                          "2026-08-01T00:00:00+00:00")
        second = self.svc.columns()["columns"]
        # Only one append happened; the existing rows keep their order and the new one is last.
        self.assertEqual([c["name"] for c in second][:len(first)], first)
        self.assertEqual(second[-1]["name"], "hotfix")


if __name__ == "__main__":
    unittest.main(verbosity=2)
