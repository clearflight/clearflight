"""Security hardening regressions: audit attribution, login rate limiting, password
strength, immutable ledger.

These are all "write it once, never regress" constraints, hence a dedicated file.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos  # noqa: E402

from clearflight.api import deps as api_deps  # noqa: E402
from clearflight.api.app import create_app  # noqa: E402
from clearflight.services.errors import BadRequest, TooManyRequests  # noqa: E402
from clearflight.services.users import UserService  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

STRONG = "CorrectHorse9"


def clear_users() -> None:
    r = repos()
    for u in r.users.list():
        r.users.delete(u["id"])


class TestPasswordPolicy(unittest.TestCase):
    def setUp(self):
        clear_users()
        self.svc = UserService()

    def tearDown(self):
        clear_users()

    def test_rejects_weak_passwords(self):
        for bad in ("12345678", "1234567890", "password", "aaaaaaaa", "alice1234"):
            with self.assertRaises(BadRequest, msg=f"should reject: {bad}"):
                self.svc.register("alice", bad)

    def test_accepts_reasonable_password(self):
        out = self.svc.register("alice", STRONG)
        self.assertEqual(out["user"]["username"], "alice")


class TestLoginRateLimit(unittest.TestCase):
    def setUp(self):
        api_deps._LOGIN_LIMITER.reset()
        api_deps._LOGIN_USER_LIMITER.reset()

    def tearDown(self):
        api_deps._LOGIN_LIMITER.reset()
        api_deps._LOGIN_USER_LIMITER.reset()

    def test_same_ip_different_users_do_not_share_the_tight_bucket(self):
        """A team shares one egress IP: someone else's login must not push you into a 429."""
        for i in range(20):
            api_deps.rate_limit_login("10.0.0.1", f"user{i}")   # 20 people, one attempt each

    def test_single_account_bruteforce_is_blocked(self):
        for _ in range(10):
            api_deps.rate_limit_login("10.0.0.2", "bob")
        with self.assertRaises(TooManyRequests):
            api_deps.rate_limit_login("10.0.0.2", "bob")

    def test_ip_level_limit_still_exists(self):
        with self.assertRaises(TooManyRequests):
            for i in range(61):
                api_deps.rate_limit_login("10.0.0.3", f"u{i}")


class TestRateLimitSweep(unittest.TestCase):
    """The per-client buckets must not live forever: the scheduler sweeps idle ones (N-08)."""

    def setUp(self):
        for limiter in api_deps._ALL_LIMITERS:
            limiter.reset()

    def tearDown(self):
        for limiter in api_deps._ALL_LIMITERS:
            limiter.reset()

    def test_sweep_rate_limiters_drops_idle_buckets(self):
        api_deps._WRITE_LIMITER.check("client-a")
        self.assertIn("client-a", api_deps._WRITE_LIMITER._hits)

        dropped = api_deps.sweep_rate_limiters(max_idle=0.0)
        self.assertGreaterEqual(dropped, 1)
        self.assertNotIn("client-a", api_deps._WRITE_LIMITER._hits)


class TestAuditActor(unittest.TestCase):
    """The audit actor must be the logged-in identity, not a client-supplied header."""

    @classmethod
    def setUpClass(cls):
        clear_users()
        api_deps._LOGIN_LIMITER.reset()
        cls.client = TestClient(create_app(SETTINGS))
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.client.__exit__(None, None, None)
        finally:
            clear_users()

    def test_write_operation_records_login_user(self):
        r = self.client.post("/api/v1/auth/register",
                             headers={"X-ClearFlight-Return-Token": "1"},
                             json={"username": "audituser", "password": STRONG})
        self.assertEqual(r.status_code, 201, r.text)
        token = r.json()["token"]
        h = {"Authorization": f"Bearer {token}"}
        # a forged actor header must have no effect
        h["X-AF-Actor"] = "someone-else"
        r = self.client.post("/api/v1/applications",
                             headers=h, json={"id": "888888888888888", "name": "audit-app"})
        self.assertEqual(r.status_code, 201, r.text)
        try:
            with repos().pool.acquire() as conn:
                row = conn.execute(
                    "SELECT actor FROM audit_logs WHERE action LIKE 'POST /api/v1/applications%'"
                    " ORDER BY id DESC LIMIT 1").fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["actor"], "audituser")
        finally:
            repos().applications.delete("888888888888888")


class TestReleaseLedgerIsImmutable(unittest.TestCase):
    def test_no_delete_route(self):
        client = TestClient(create_app(SETTINGS))
        client.__enter__()
        try:
            r = client.delete("/api/v1/releases/abcdefabcdef")
            self.assertEqual(r.status_code, 405, r.text)
        finally:
            client.__exit__(None, None, None)


if __name__ == "__main__":
    unittest.main()
