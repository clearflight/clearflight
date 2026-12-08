"""User / application member / session / role boundaries.

**A role is a property of "person x application"**, so most cases here revolve around
"the same user has different roles in different applications".

These cases write users into the shared database, and "the database has users" makes every
/api request require a login -- each case must clean up its users and test applications on
exit, or later test classes all get 401.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos  # noqa: E402

from clearflight.api import deps as api_deps  # noqa: E402
from clearflight.api.app import create_app  # noqa: E402
from clearflight.services.errors import Conflict, Forbidden, NotFound, Unauthorized  # noqa: E402
from clearflight.services.users import (ROLE_ADMIN, ROLE_DEVELOPER, UserService,  # noqa: E402
                                        hash_password, verify_password)
from fastapi.testclient import TestClient  # noqa: E402

APP_A = "111111111111111"
APP_B = "222222222222222"


def clear_users() -> None:
    r = repos()
    for u in r.users.list():
        r.users.delete(u["id"])
    for app_id in (APP_A, APP_B):
        if r.applications.get(app_id):
            r.applications.delete(app_id)   # membership rows cascade via foreign key


def make_app(app_id: str, name: str) -> None:
    r = repos()
    if not r.applications.get(app_id):
        r.applications.create(app_id, name, created_by="test")


class TestPasswordHash(unittest.TestCase):
    def test_roundtrip(self):
        h = hash_password("correct horse battery")
        self.assertTrue(h.startswith("pbkdf2_sha256$"))
        self.assertTrue(verify_password("correct horse battery", h))
        self.assertFalse(verify_password("wrong", h))

    def test_garbage_hash_rejected(self):
        for bad in ("", "x", "pbkdf2_sha256$1$!!$!!", "md5$1$a$b"):
            self.assertFalse(verify_password("whatever", bad))


class TestUserService(unittest.TestCase):
    def setUp(self):
        clear_users()
        self.svc = UserService()

    def tearDown(self):
        clear_users()

    # ---------------------------------------------------------------- registration

    def test_register_first_user_is_admin_rest_are_developers(self):
        out = self.svc.register("Alice", "CorrectHorse9", display_name="Alice A")
        self.assertTrue(out["token"])
        u = out["user"]
        self.assertEqual(u["username"], "alice")          # lower-cased
        self.assertNotIn("password_hash", u)
        # the role no longer hangs off the user
        self.assertNotIn("role", u)
        roles = {a["id"]: a["role"] for a in u["apps"]}
        self.assertEqual(roles.get("default"), ROLE_ADMIN)
        # the second registrant is only a developer: escalation must be done by an existing
        # administrator on the members page
        second = self.svc.register("Bob", "CorrectHorse9")["user"]
        roles2 = {a["id"]: a["role"] for a in second["apps"]}
        self.assertEqual(roles2.get("default"), ROLE_DEVELOPER)

    def test_duplicate_username(self):
        self.svc.register("bob", "CorrectHorse9")
        with self.assertRaises(Conflict):
            self.svc.register("BOB", "CorrectHorse9")

    def test_password_too_short(self):
        with self.assertRaises(Exception):
            self.svc.register("carol", "short")

    def test_login_returns_apps(self):
        self.svc.register("dave", "CorrectHorse9")
        out = self.svc.login("dave", "CorrectHorse9")
        self.assertTrue(out["token"])
        self.assertEqual(out["user"]["apps"][0]["id"], "default")
        who = self.svc.resolve(out["token"])
        self.assertEqual(who["username"], "dave")

    def test_login_wrong_password(self):
        self.svc.register("erin", "CorrectHorse9")
        with self.assertRaises(Unauthorized):
            self.svc.login("erin", "nope")

    def test_login_unknown_user_same_error(self):
        with self.assertRaises(Unauthorized):
            self.svc.login("nobody", "CorrectHorse9")

    def test_disabled_cannot_login(self):
        out = self.svc.register("frank", "CorrectHorse9")
        self.svc.update(out["user"]["id"], disabled=True)
        with self.assertRaises(Forbidden):
            self.svc.login("frank", "CorrectHorse9")

    def test_disabling_revokes_sessions(self):
        out = self.svc.register("gina", "CorrectHorse9")
        token = out["token"]
        self.assertIsNotNone(self.svc.resolve(token))
        self.svc.update(out["user"]["id"], disabled=True)
        self.assertIsNone(self.svc.resolve(token))

    def test_password_change_revokes_sessions(self):
        out = self.svc.register("hank", "CorrectHorse9")
        token = out["token"]
        self.svc.change_password(out["user"]["id"], "CorrectHorse9", "CorrectHorse8")
        self.assertIsNone(self.svc.resolve(token))
        self.assertTrue(self.svc.login("hank", "CorrectHorse8")["token"])

    def test_logout(self):
        out = self.svc.register("iris", "CorrectHorse9")
        self.svc.logout(out["token"])
        self.assertIsNone(self.svc.resolve(out["token"]))

    # ---------------------------------------------------------------- roles

    def test_same_person_different_roles_per_app(self):
        """Core assertion: the same person can be admin in A and developer in B."""
        make_app(APP_A, "alpha")
        make_app(APP_B, "beta")
        u = self.svc.register("kate", "CorrectHorse9")["user"]
        self.svc.add_member(APP_A, "kate", ROLE_ADMIN, actor="test")
        self.svc.add_member(APP_B, "kate", ROLE_DEVELOPER, actor="test")
        self.assertEqual(self.svc.app_role(u["id"], APP_A), ROLE_ADMIN)
        self.assertEqual(self.svc.app_role(u["id"], APP_B), ROLE_DEVELOPER)
        self.assertEqual(self.svc.app_role(u["id"], "default"), ROLE_ADMIN)

    def test_add_member_requires_existing_user(self):
        make_app(APP_A, "alpha")
        with self.assertRaises(NotFound):
            self.svc.add_member(APP_A, "ghost", ROLE_DEVELOPER)

    def test_add_member_twice_rejected(self):
        make_app(APP_A, "alpha")
        self.svc.register("lucy", "CorrectHorse9")
        self.svc.add_member(APP_A, "lucy")
        with self.assertRaises(Conflict):
            self.svc.add_member(APP_A, "lucy")

    def test_last_app_admin_protected(self):
        make_app(APP_A, "alpha")
        u = self.svc.register("root", "CorrectHorse9")["user"]
        self.svc.add_member(APP_A, "root", ROLE_ADMIN, actor="test")
        # root is the only admin in A: cannot be demoted or removed
        with self.assertRaises(Conflict):
            self.svc.update_member(APP_A, u["id"], ROLE_DEVELOPER)
        with self.assertRaises(Conflict):
            self.svc.remove_member(APP_A, u["id"])
        # with a second admin added, demotion is allowed
        self.svc.register("root2", "CorrectHorse9")
        self.svc.add_member(APP_A, "root2", ROLE_ADMIN, actor="test")
        self.svc.update_member(APP_A, u["id"], ROLE_DEVELOPER)
        self.assertEqual(self.svc.app_role(u["id"], APP_A), ROLE_DEVELOPER)

    def test_remove_self_rejected(self):
        make_app(APP_A, "alpha")
        u = self.svc.register("nina", "CorrectHorse9")["user"]
        self.svc.add_member(APP_A, "nina", ROLE_ADMIN, actor="test")
        self.svc.register("nina2", "CorrectHorse9")
        self.svc.add_member(APP_A, "nina2", ROLE_ADMIN, actor="test")
        with self.assertRaises(Conflict):
            self.svc.remove_member(APP_A, u["id"], actor_id=u["id"])

    def test_can_create_app(self):
        u = self.svc.register("olive", "CorrectHorse9")["user"]
        self.assertTrue(self.svc.can_create_app(u["id"]))
        # someone else is still admin in default, so olive can be demoted
        second = self.svc.register("olive2", "CorrectHorse9")["user"]
        self.svc.update_member("default", second["id"], ROLE_ADMIN, actor="test")
        self.svc.update_member("default", u["id"], ROLE_DEVELOPER, actor="test")
        # developer only -> can no longer create applications
        self.assertFalse(self.svc.can_create_app(u["id"]))

    def test_cannot_delete_self(self):
        u = self.svc.register("judy", "CorrectHorse9")["user"]
        with self.assertRaises(Conflict):
            self.svc.delete(u["id"], actor="judy")

    def test_delete_warns_when_only_admin(self):
        u = self.svc.register("pete", "CorrectHorse9")["user"]
        with self.assertRaises(Conflict):
            self.svc.delete(u["id"], force=False)
        self.svc.delete(u["id"], force=True)
        self.assertIsNone(self.svc.repos.users.get(u["id"]))


class TestUserApi(unittest.TestCase):
    """End to end: register -> login -> authenticated access -> per-application role
    boundaries."""

    @classmethod
    def setUpClass(cls):
        clear_users()
        cls.client = TestClient(create_app(SETTINGS))
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.client.__exit__(None, None, None)
        finally:
            clear_users()

    def setUp(self):
        clear_users()
        # the login limiter allows 10/min: one test class logs in a dozen times, so without
        # a reset it would all be blocked with 429
        api_deps._LOGIN_LIMITER.reset()
        make_app(APP_A, "alpha")
        self.svc = UserService()
        self.admin = self.svc.register("admin", "CorrectHorse9")["user"]
        # admin is the administrator of alpha (otherwise it has no application to manage and
        # every member case returns 403)
        self.svc.add_member(APP_A, "admin", ROLE_ADMIN, actor="test")
        # the second registrant is a developer by default (only the first is a default admin)
        self.dev = self.svc.register("dev", "CorrectHorse9")["user"]

    def tearDown(self):
        clear_users()

    def login(self, username: str, password: str = "CorrectHorse9") -> dict:
        r = self.client.post("/api/v1/auth/login",
                             headers={"X-ClearFlight-Return-Token": "1"},
                             json={"username": username, "password": password})
        self.assertEqual(r.status_code, 200, r.text)
        return {"Authorization": f"Bearer {r.json()['token']}"}

    def test_anonymous_rejected_once_users_exist(self):
        self.assertEqual(self.client.get("/api/v1/runs").status_code, 401)

    def test_unknown_bearer_rejected_with_users(self):
        """Once users exist, a forged token must not slip in through the zero-config
        anonymous channel."""
        r = self.client.get("/api/v1/runs",
                            headers={"Authorization": "Bearer proxy-injected-token"})
        self.assertEqual(r.status_code, 401, r.text)

    def test_register_endpoint(self):
        r = self.client.post("/api/v1/auth/register",
                             headers={"X-ClearFlight-Return-Token": "1"},
                             json={"username": "newbie", "password": "CorrectHorse9"})
        self.assertEqual(r.status_code, 201, r.text)
        body = r.json()
        self.assertTrue(body["token"])
        self.assertEqual(body["user"]["username"], "newbie")
        self.assertEqual(body["user"]["apps"][0]["id"], "default")
        # setUp already registered admin, so this is the second registrant -> developer
        self.assertEqual(body["user"]["apps"][0]["role"], ROLE_DEVELOPER)
        # registering logs you in: the returned token works immediately
        h = {"Authorization": f"Bearer {body['token']}"}
        self.assertEqual(self.client.get("/api/v1/runs", headers=h).status_code, 200)

    def test_me_lists_apps_with_roles(self):
        me = self.client.get("/api/v1/auth/me", headers=self.login("admin")).json()
        # the role no longer hangs off the user, only on the membership
        self.assertNotIn("role", me)
        roles = {a["id"]: a["role"] for a in me["apps"]}
        self.assertEqual(roles.get("default"), ROLE_ADMIN)
        self.assertEqual(roles.get(APP_A), ROLE_ADMIN)

    def test_bad_password(self):
        r = self.client.post("/api/v1/auth/login",
                             headers={"X-ClearFlight-Return-Token": "1"},
                             json={"username": "admin", "password": "nope"})
        self.assertEqual(r.status_code, 401)

    def test_logout_invalidates(self):
        h = self.login("admin")
        self.assertEqual(self.client.post("/api/v1/auth/logout", headers=h).status_code, 200)
        self.assertEqual(self.client.get("/api/v1/runs", headers=h).status_code, 401)

    def test_developer_cannot_manage_members(self):
        h = self.login("dev")
        # the list itself is admin-only too: one boundary for reads and writes, one less
        # enumerable surface
        self.assertEqual(
            self.client.get("/api/v1/applications/default/members", headers=h).status_code, 403)
        r = self.client.post("/api/v1/applications/default/members", headers=h,
                             json={"username": "admin"})
        self.assertEqual(r.status_code, 403, r.text)

    def test_developer_cannot_list_user_directory(self):
        h = self.login("dev")
        self.assertEqual(self.client.get("/api/v1/users", headers=h).status_code, 403)

    def test_developer_cannot_cleanup(self):
        r = self.client.post("/api/v1/system/cleanup", headers=self.login("dev"))
        self.assertEqual(r.status_code, 403, r.text)

    def test_developer_can_read_and_run(self):
        h = self.login("dev")
        for path in ("/api/v1/runs", "/api/v1/releases", "/api/v1/components"):
            self.assertEqual(self.client.get(path, headers=h).status_code, 200, path)

    def test_admin_manages_members(self):
        h = self.login("admin")
        # the directory lists existing users (to pick from when inviting)
        listed = self.client.get("/api/v1/users", headers=h).json()
        self.assertIn("dev", {u["username"] for u in listed})

        r = self.client.post(f"/api/v1/applications/{APP_A}/members", headers=h,
                             json={"username": "dev", "role": "developer"})
        self.assertEqual(r.status_code, 201, r.text)
        uid = r.json()["user_id"]

        r = self.client.patch(f"/api/v1/applications/{APP_A}/members/{uid}", headers=h,
                              json={"role": "admin"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["role"], "admin")

        r = self.client.delete(f"/api/v1/applications/{APP_A}/members/{uid}", headers=h)
        self.assertEqual(r.status_code, 200, r.text)
        # only admin is left (he is the creator/administrator of alpha)
        rest = self.client.get(f"/api/v1/applications/{APP_A}/members", headers=h).json()
        self.assertEqual([m["username"] for m in rest], ["admin"])

    def test_member_promotion_is_audited_as_escalation(self):
        """Granting admin is a privilege escalation and the audit row must say so (N-09)."""
        h = self.login("admin")
        # `make_app` seeds the application at the repository layer, which does not create the
        # built-in admin/developer role rows; the real ApplicationService.create does.
        repos().roles.ensure_builtin(APP_A)
        r = self.client.post(f"/api/v1/applications/{APP_A}/members", headers=h,
                             json={"username": "dev", "role": "developer"})
        self.assertEqual(r.status_code, 201, r.text)
        uid = r.json()["user_id"]

        r = self.client.put(f"/api/v1/applications/{APP_A}/members/{uid}/roles", headers=h,
                            json={"roles": ["admin"]})
        self.assertEqual(r.status_code, 200, r.text)

        rows = repos().audit.page(limit=20, action="member.roles")["items"]
        self.assertTrue(rows, "setting member roles must leave an audit entry")
        details = rows[0]["details"]
        self.assertTrue(details.get("escalated"), details)
        self.assertEqual(details.get("previous"), ROLE_DEVELOPER)
        self.assertIn(ROLE_ADMIN, details.get("roles", []))

    def test_cannot_add_unknown_user(self):
        h = self.login("admin")
        r = self.client.post(f"/api/v1/applications/{APP_A}/members", headers=h,
                             json={"username": "nobody-here"})
        self.assertEqual(r.status_code, 404, r.text)

    def test_non_member_cannot_see_app(self):
        """dev is not a member of alpha -> accessing alpha resources returns 403."""
        h = self.login("dev")
        r = self.client.get("/api/v1/runs", headers={**h, "X-Application-ID": APP_A})
        self.assertEqual(r.status_code, 403, r.text)
        self.assertEqual(r.json()["error"]["code"], "not_member")

    def test_app_list_only_mine(self):
        h = self.login("dev")
        ids = {a["id"] for a in self.client.get("/api/v1/applications", headers=h).json()}
        self.assertEqual(ids, {"default"})
        admin_ids = {a["id"] for a in
                     self.client.get("/api/v1/applications", headers=self.login("admin")).json()}
        self.assertIn("default", admin_ids)

    def test_only_admin_can_create_app(self):
        r = self.client.post("/api/v1/applications", headers=self.login("dev"),
                             json={"id": "666666666666666", "name": "gamma"})
        self.assertEqual(r.status_code, 403, r.text)

        r = self.client.post("/api/v1/applications", headers=self.login("admin"),
                             json={"id": "666666666666666", "name": "gamma"})
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(r.json()["role"], "admin")
        # the creator automatically becomes a member
        roles = {a["id"]: a["role"] for a in
                 self.client.get("/api/v1/auth/me", headers=self.login("admin")).json()["apps"]}
        self.assertEqual(roles.get("666666666666666"), "admin")
        repos().applications.delete("666666666666666")

    def test_change_own_password(self):
        h = self.login("dev")
        r = self.client.post("/api/v1/auth/password", headers=h,
                             json={"old_password": "CorrectHorse9",
                                   "new_password": "CorrectHorse8"})
        self.assertEqual(r.status_code, 200, r.text)
        # the old session has been revoked
        self.assertEqual(self.client.get("/api/v1/runs", headers=h).status_code, 401)
        self.login("dev", "CorrectHorse8")


class TestAnonymousMode(unittest.TestCase):
    """With no users at all, keep zero-config: usable without logging in (local / POC)."""

    @classmethod
    def setUpClass(cls):
        clear_users()
        cls.client = TestClient(create_app(SETTINGS))
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        clear_users()

    def test_anonymous_allowed_without_users(self):
        self.assertEqual(self.client.get("/api/v1/runs").status_code, 200)
        me = self.client.get("/api/v1/auth/me")
        self.assertEqual(me.status_code, 200)
        # anonymous has no role field, but sees every application (otherwise the UI could not
        # render the switcher)
        self.assertNotIn("role", me.json())
        self.assertIn("default", {a["id"] for a in me.json()["apps"]})

    def test_unknown_bearer_from_proxy_is_ignored(self):
        """A reverse proxy injects its own Authorization header (the platform auth token) and
        the browser knows nothing about it.

        An unrecognised token must be treated as "no identity": anonymous access stays open
        when there are no users, otherwise any deployment behind a proxy would be locked out
        with 401.
        """
        r = self.client.get("/api/v1/runs",
                            headers={"Authorization": "Bearer proxy-injected-token"})
        self.assertEqual(r.status_code, 200, r.text)


if __name__ == "__main__":
    unittest.main()
