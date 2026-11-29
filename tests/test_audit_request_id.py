"""2.9.3 review 🟡9: the fallback audit row must not be suppressible by the client.

The middleware asked the table (`has_action_for_request(rid)`) whether the handler had already
described this request. `request_id` comes from `X-Request-Id`, which the client chooses and
which is not unique:

    POST /components   X-Request-Id: client-chosen-id   -> semantic row written
    POST /components   X-Request-Id: client-chosen-id   -> fallback row SKIPPED

So a rejected write could leave no trace at all, and the audit trail said the earlier request did
both things. The flag is now request-scoped (a contextvar), which the client cannot reach.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from clearflight.api.app import create_app  # noqa: E402
from clearflight.repositories import get_pool  # noqa: E402

RID = "client-chosen-id-42"
TOKEN = "audit-test-operator-token"


class TestRequestScopedAudit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()
        cls._saved = SETTINGS.auth_token
        # Operator token: the harness database already has users, so the zero-config anonymous
        # admin is not available here. The identity does not matter to the case.
        SETTINGS.auth_token = TOKEN

    @classmethod
    def tearDownClass(cls):
        SETTINGS.auth_token = cls._saved
        cls.client.__exit__(None, None, None)

    def _headers(self, rid: str) -> dict:
        return {"X-Request-Id": rid, "Authorization": f"Bearer {TOKEN}"}

    def _rows(self, request_id: str):
        pool = get_pool()
        with pool.acquire() as conn:
            return conn.execute(
                "SELECT action, target_type FROM audit_logs WHERE request_id=%s ORDER BY id",
                (request_id,)).fetchall()

    def test_reused_request_id_does_not_silence_the_second_request(self):
        first = self.client.post("/api/v1/users",
                                 json={"username": "auditprobe", "password": "pw-12345678"},
                                 headers=self._headers(RID))
        self.assertEqual(first.status_code, 201, first.text)
        # Same id, invalid body: rejected by validation, nothing semantic recorded for it
        second = self.client.post("/api/v1/users", json={},
                                  headers=self._headers(RID))
        self.assertEqual(second.status_code, 422, second.text)

        rows = self._rows(RID)
        semantic = [r for r in rows if r["target_type"] != "http"]
        fallback = [r for r in rows if r["target_type"] == "http"]
        self.assertEqual(len(semantic), 1, [tuple(r) for r in rows])
        self.assertEqual(len(fallback), 1,
                         f"the rejected write left no audit row: {[tuple(r) for r in rows]}")

    def test_a_reused_id_cannot_erase_the_fallback_entirely(self):
        """Only the second request should produce the path-shaped row, never zero of them."""
        rid = RID + "-second"
        self.client.post("/api/v1/users",
                         json={"username": "auditprobe2", "password": "pw-12345678"},
                         headers=self._headers(rid))
        self.client.post("/api/v1/users", json={"username": 42}, headers=self._headers(rid))
        rows = self._rows(rid)
        self.assertTrue(any(r["target_type"] == "http" for r in rows), [tuple(r) for r in rows])


if __name__ == "__main__":
    unittest.main()
