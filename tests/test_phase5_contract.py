"""Error contract, artifact cap, paging cursor and schedule CAS.

Eight cases, one per clause of the API contract that a client depends on.
"""
from __future__ import annotations

import logging
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from _harness import SETTINGS, repos, write_workflow  # noqa: E402

from clearflight.api.app import create_app  # noqa: E402
from clearflight.repositories.runs import RunRepository  # noqa: E402
from clearflight.services.errors import Conflict  # noqa: E402
from clearflight.services.schedules import ScheduleService  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

#: A module-level `logging.disable()` is global and permanent: every test module collected after
#: this one lost its logs too, which is why `assertLogs` elsewhere captured nothing. Scope it to
#: this file's cases instead.
_DISABLED_AT_IMPORT = logging.root.manager.disable


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(_DISABLED_AT_IMPORT)


WF = """
name: p5-test
stages:
  - name: s
    steps:
      - name: x
        module: shell
        args: {cmd: "echo p5"}
"""


class TestErrorContract(unittest.TestCase):
    """#1 / #2 / #3 / #4: four error paths must share one envelope."""

    @classmethod
    def setUpClass(cls):
        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app, raise_server_exceptions=False)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def _assert_envelope(self, r, code: str):
        body = r.json()
        self.assertIn("error", body, f"not a unified envelope: {body}")
        self.assertEqual(body["error"]["code"], code, body)
        self.assertIsInstance(body["error"]["details"], dict)
        self.assertTrue(body["request_id"], "every error response must carry a request_id")

    def test_unknown_path_uses_envelope(self):
        r = self.client.get("/api/v1/definitely-not-a-route")
        self.assertEqual(r.status_code, 404)
        self._assert_envelope(r, "not_found")

    def test_wrong_method_uses_envelope(self):
        r = self.client.request("DELETE", "/api/v1/system/health")
        self.assertEqual(r.status_code, 405)
        self._assert_envelope(r, "method_not_allowed")

    def test_validation_uses_envelope(self):
        r = self.client.get("/api/v1/runs?limit=abc")
        self.assertEqual(r.status_code, 422)
        self._assert_envelope(r, "validation_error")

    def test_internal_error_hides_details_but_keeps_request_id(self):
        original = RunRepository.page

        def boom(self, **kw):
            raise RuntimeError("no such column: password — /opt/af/var/a.db")

        RunRepository.page = boom
        try:
            r = self.client.get("/api/v1/runs")
        finally:
            RunRepository.page = original

        self.assertEqual(r.status_code, 500)
        self._assert_envelope(r, "internal_error")
        text = r.text
        self.assertNotIn("no such column", text,
                         "internal exception text must not appear in the response")
        self.assertNotIn("/opt/af/var", text,
                         "deployment paths must not appear in the response")
        self.assertEqual(r.json()["error"]["details"], {},
                         "non-debug mode must not carry details")

    def test_details_is_empty_object_not_null(self):
        # 405 goes down the "no details passed" path (framework-level HTTPException),
        # which conveniently covers the error_payload(details=None) branch
        r = self.client.request("DELETE", "/api/v1/system/health")
        body = r.json()
        self.assertEqual(body["error"]["details"], {})
        self.assertNotIn("detail", body["error"]["details"])


class TestPagingCursor(unittest.TestCase):
    """#7: the cursor uses rowid, so paging neither duplicates nor drops rows."""

    def setUp(self):
        self.ids = []

    def tearDown(self):
        for rid in self.ids:
            try:
                repos().runs.delete(rid)
            except Exception:  # noqa: BLE001
                pass

    def test_cursor_walks_all_rows_without_duplicates(self):
        for i in range(5):
            rid = f"p5pg{uuid.uuid4().hex[:8]}"
            repos().runs.create(rid, f"p5-wf-{i}", "", {}, "local")
            self.ids.append(rid)

        seen = []
        cursor = ""
        for _ in range(10):
            page = repos().runs.page(limit=2, cursor=cursor,
                                     application_id="default")
            seen += [r["id"] for r in page["items"]]
            if not page["has_more"]:
                break
            cursor = page["next_cursor"]
            self.assertTrue(cursor.isdigit(), f"cursor should be a rowid: {cursor!r}")

        self.assertEqual(len(seen), len(set(seen)), f"paging produced duplicates: {seen}")
        for rid in self.ids:
            self.assertIn(rid, seen, f"{rid} was skipped")

    def test_internal_rowid_not_exposed(self):
        rid = f"p5pg{uuid.uuid4().hex[:8]}"
        repos().runs.create(rid, "p5-wf", "", {}, "local")
        self.ids.append(rid)
        page = repos().runs.page(limit=5, application_id="default")
        for item in page["items"]:
            self.assertNotIn("_rowid", item)


class TestArtifactListLimit(unittest.TestCase):
    """#6: the artifact list has a row cap."""

    def test_limit_is_respected(self):
        from clearflight.repositories.artifacts import MAX_LIST_ROWS

        rid = f"p5art{uuid.uuid4().hex[:8]}"
        repos().runs.create(rid, "p5-wf", "", {}, "local")
        try:
            for i in range(3):
                repos().artifacts.add(
                    run_id=rid, rel_path=f"f{i}.txt", name=f"f{i}.txt",
                    size=1, sha256="x" * 64, kind="text")
            self.assertEqual(len(repos().artifacts.list_by_run(rid)), 3)
            self.assertEqual(len(repos().artifacts.list_by_run(rid, limit=2)), 2)
            self.assertGreater(MAX_LIST_ROWS, 0)
        finally:
            repos().runs.delete(rid)


class TestScheduleUpdateCas(unittest.TestCase):
    """#8: on concurrent cron updates the later writer must not compute next_run_at from the old
expression."""

    def setUp(self):
        write_workflow(WF, name="p5-test")
        self.svc = ScheduleService(repos(), SETTINGS, application_id="default")
        self.sid = self.svc.create(name="p5-cas", cron="*/5 * * * *",
                                   kind="run", workflow="p5-test")["id"]

    def tearDown(self):
        try:
            repos().schedules.delete(self.sid)
        except Exception:  # noqa: BLE001
            pass

    def test_conflict_when_cron_changed_between_read_and_write(self):
        # Precisely simulate the race: after the service reads the row and before it writes
        # back, someone else changes the cron
        real_require = self.svc._require

        def stale_read(schedule_id):
            row = real_require(schedule_id)          # still holds the old cron
            repos().schedules.update(schedule_id, cron="0 3 * * *")   # someone else jumps in
            return row

        self.svc._require = stale_read
        with self.assertRaises(Conflict):
            self.svc.update(self.sid, cron="0 4 * * *")

    def test_normal_update_still_works(self):
        out = self.svc.update(self.sid, name="p5-cas-renamed")
        self.assertEqual(out["name"], "p5-cas-renamed")
        out2 = self.svc.update(self.sid, cron="0 6 * * *")
        self.assertEqual(out2["cron"], "0 6 * * *")
        self.assertTrue(out2["next_run_at"], "changing the cron should recompute the next time")


if __name__ == "__main__":
    unittest.main()
