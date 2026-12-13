"""Personal (user-level) credentials: storage, isolation, resolution and the run identity.

The design in one sentence: a Jira or Jenkins token belongs to a **person**, so it is stored
against that person, resolved only for a run started by that person (or by a schedule they
own), and never falls back to the application's service account.

These cases are the boundary, not the happy path:

* another user's row is invisible by id and by name (no probing, no partial update);
* an application listing never contains a personal row, and vice versa;
* the same name may exist once per application and once per person (partial unique indexes);
* a run with no user identity (operator token / schedule without owner) is **refused**, not
  silently downgraded;
* a schedule whose owner left the application is disabled with a reason.
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("CLEARFLIGHT_SECRET_KEY", "test-user-credential-passphrase")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, wait_until, write_workflow  # noqa: E402

from clearflight import redact  # noqa: E402
from clearflight.engine import Engine  # noqa: E402
from clearflight.schema import Workflow, load_workflow_file  # noqa: E402
from clearflight.services.credentials import PLACEHOLDER, CredentialService  # noqa: E402
from clearflight.services.errors import BadRequest, Conflict, NotFound  # noqa: E402
from clearflight.services.schedules import ScheduleService  # noqa: E402
from clearflight.services.users import UserService  # noqa: E402

PASSWORD = "UserCred9x"

WF_USER_CRED = """
name: personal-cred
user_credentials: [jira]
stages:
  - name: call
    steps:
      - name: show
        module: debug
        args: {msg: "token={{ cred.jira.api_token }}"}
        register: shown
"""


def _service() -> CredentialService:
    svc = CredentialService(repos(), SETTINGS)
    svc.ensure_seeded()
    return svc


def _users() -> UserService:
    return UserService(repos(), SETTINGS)


def _make_user(username: str, system_admin: bool = False) -> dict:
    out = _users().create(username, PASSWORD, display_name=username)
    if system_admin:
        repos().users.update(out["id"], is_system_admin=True)
        out = repos().users.get(out["id"])
    return out


def _delete_users(*usernames: str) -> None:
    for name in usernames:
        row = repos().users.get_by_username(name)
        if row:
            repos().users.delete(row["id"])


class TestPersonalCredentialStorage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _delete_users("uc-alice", "uc-bob")
        cls.alice = _make_user("uc-alice")
        cls.bob = _make_user("uc-bob")
        cls.svc = _service()

    @classmethod
    def tearDownClass(cls):
        _delete_users("uc-alice", "uc-bob")

    def _create(self, user_id: str, name: str, token: str = "tok-1", **kw):
        return self.svc.create_for_user(
            user_id, name=name, type_name="api",
            inputs={"api_url": "https://jira.example.com", "api_token": token},
            **kw)

    def test_a_person_sees_only_their_own(self):
        self._create(self.alice["id"], "jira-a1")
        self._create(self.bob["id"], "jira-b1")
        alice_names = {c["name"] for c in self.svc.list_for_user(self.alice["id"])}
        bob_names = {c["name"] for c in self.svc.list_for_user(self.bob["id"])}
        self.assertIn("jira-a1", alice_names)
        self.assertNotIn("jira-b1", alice_names)
        self.assertIn("jira-b1", bob_names)
        self.assertNotIn("jira-a1", bob_names)

    def test_secret_never_comes_back(self):
        item = self._create(self.alice["id"], "jira-secret")
        self.assertEqual(item["inputs"]["api_token"], PLACEHOLDER)
        again = self.svc.list_for_user(self.alice["id"])
        self.assertTrue(all(c["inputs"].get("api_token") == PLACEHOLDER for c in again))

    def test_another_persons_row_is_not_found_by_name_or_id(self):
        item = self._create(self.alice["id"], "jira-private")
        with self.assertRaises(NotFound):
            self.svc.update_for_user(self.bob["id"], "jira-private", description="x")
        with self.assertRaises(NotFound):
            self.svc.delete_for_user(self.bob["id"], "jira-private")
        # ... and by primary key, which would otherwise leak "this id exists somewhere"
        with self.assertRaises(NotFound):
            self.svc.update_for_user(self.bob["id"], item["id"], description="x")

    def test_same_name_can_be_personal_to_two_people(self):
        self._create(self.alice["id"], "jenkins-shared")
        self._create(self.bob["id"], "jenkins-shared")
        self.assertEqual(
            len([c for c in self.svc.list_for_user(self.bob["id"])
                 if c["name"] == "jenkins-shared"]), 1)

    def test_duplicate_for_the_same_person_is_refused(self):
        self._create(self.alice["id"], "jira-dup")
        with self.assertRaises(Conflict):
            self._create(self.alice["id"], "jira-dup")

    def test_a_missing_name_defaults_to_the_type(self):
        """The API never sends a name: `api` is what makes user_credentials: [api] portable."""
        item = self.svc.create_for_user(
            self.bob["id"], type_name="api",
            inputs={"api_url": "https://jira.example.com", "api_token": "tok-default"})
        self.assertEqual(item["name"], "api")

    def test_upsert_updates_the_row_of_that_type(self):
        created = self.svc.create_for_user(self.bob["id"], type_name="basic",
                                           inputs={"user": "u", "password": "p"})
        row, was_created = self.svc.upsert_for_user(
            self.bob["id"], type_name="basic",
            inputs={"user": "u", "password": "p2"})
        self.assertFalse(was_created)
        self.assertEqual(created["id"], row["id"])
        resolved = self.svc.resolve([], user_names=["basic"], user_id=self.bob["id"])
        self.assertEqual(resolved.cred["basic"]["password"], "p2")

    def test_a_personal_credential_cannot_be_renamed(self):
        item = self._create(self.alice["id"], "jira-rename")
        with self.assertRaises(BadRequest):
            self.svc.update_for_user(self.alice["id"], item["id"], rename="jira-other")
        # Renaming to the type name is a no-op, not an error: the client may echo the name back.
        same = self.svc.update_for_user(self.alice["id"], item["id"], rename="api")
        self.assertEqual(same["name"], "api")

    def test_application_listing_never_contains_personal_rows(self):
        self._create(self.alice["id"], "jira-app-leak")
        names = {c["name"] for c in self.svc.list(limit=100)["items"]}
        self.assertNotIn("jira-app-leak", names)
        # The reverse: an application credential is not somebody's personal one.
        self.svc.create(name="team-jira", type_name="api",
                        inputs={"api_url": "https://jira.example.com", "api_token": "t"})
        personal = {c["name"] for c in self.svc.list_for_user(self.alice["id"])}
        self.assertNotIn("team-jira", personal)

    def test_expiry_is_stored_and_flagged(self):
        item = self._create(self.alice["id"], "jira-old", expires_at="2020-01-01")
        self.assertEqual(item["expires_at"], "2020-01-01")
        self.assertTrue(item["expired"])
        with self.assertRaises(BadRequest):
            self._create(self.alice["id"], "jira-bad-date", expires_at="not-a-date")

    def test_status_reports_missing_and_expired(self):
        self._create(self.alice["id"], "jira-live", expires_at="2999-01-01")
        self._create(self.alice["id"], "jira-dead", expires_at="2020-01-01")
        out = {row["name"]: row for row in self.svc.status_for_user(
            self.alice["id"], ["jira-live", "jira-dead", "jira-absent"])}
        self.assertTrue(out["jira-live"]["configured"])
        self.assertFalse(out["jira-live"]["expired"])
        self.assertTrue(out["jira-dead"]["expired"])
        self.assertFalse(out["jira-absent"]["configured"])


class TestPersonalCredentialResolution(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _delete_users("uc-resolver")
        cls.user = _make_user("uc-resolver")
        cls.svc = _service()
        cls.svc.create_for_user(
            cls.user["id"], name="jira", type_name="api",
            inputs={"api_url": "https://jira.example.com", "api_token": "personal-token"})

    @classmethod
    def tearDownClass(cls):
        _delete_users("uc-resolver")

    def test_resolves_only_with_that_user(self):
        out = self.svc.resolve([], user_names=["jira"], user_id=self.user["id"])
        self.assertEqual(out.cred["jira"]["api_token"], "personal-token")
        with self.assertRaises((NotFound, BadRequest)):
            self.svc.resolve([], user_names=["jira"], user_id="")

    def test_missing_names_the_owner(self):
        with self.assertRaises(NotFound) as ctx:
            self.svc.verify([], user_names=["jenkins"], user_id=self.user["id"],
                            user_label="uc-resolver")
        self.assertIn("jenkins", str(ctx.exception))
        self.assertIn("uc-resolver", str(ctx.exception))

    def test_no_user_identity_is_refused(self):
        with self.assertRaises(BadRequest) as ctx:
            self.svc.verify([], user_names=["jira"], user_id="")
        self.assertIn("no user identity", str(ctx.exception))

    def test_identity_comes_from_the_run_record(self):
        """A token-style run (no actor_id) fails before the first step, with a named reason."""
        path = write_workflow(WF_USER_CRED, name="personal-run")
        wf = load_workflow_file(path)
        eng = Engine(repos=repos(), settings=SETTINGS)

        anonymous = eng.run_sync(wf, {}, actor_source="token")
        self.assertEqual(anonymous["status"], "failed")
        self.assertIn("no user identity", anonymous.get("message") or "")

        # ... and the same workflow runs when the initiator is the person who owns the token.
        ok = eng.run_sync(wf, {}, actor=self.user["username"],
                          actor_id=self.user["id"], actor_source="session")
        self.assertEqual(ok["status"], "success", ok.get("message"))
        step = repos().steps.list_by_stage(f"{ok['id']}-0-call")[0]
        shown = str(step.get("stdout") or step.get("result") or "")
        self.assertIn(redact.MASK, shown, "the personal credential must reach the step")
        self.assertNotIn("personal-token", shown, "and must be redacted once there")


class TestWorkflowDeclaration(unittest.TestCase):
    def test_a_name_cannot_be_both_kinds(self):
        with self.assertRaises(Exception) as ctx:
            Workflow.model_validate({
                "name": "both", "credentials": ["jira"], "user_credentials": ["jira"],
                "stages": [{"name": "s", "steps": [
                    {"name": "a", "module": "debug", "args": {"msg": "x"}}]}]})
        self.assertIn("declared both", str(ctx.exception))

    def test_declared_at_different_levels_still_clashes(self):
        with self.assertRaises(Exception):
            Workflow.model_validate({
                "name": "both2", "credentials": ["jira"],
                "stages": [{"name": "s", "user_credentials": ["jira"], "steps": [
                    {"name": "a", "module": "debug", "args": {"msg": "x"}}]}]})

    def test_personal_only_is_valid(self):
        wf = Workflow.model_validate({
            "name": "personal", "user_credentials": ["jira"],
            "stages": [{"name": "s", "steps": [
                {"name": "a", "module": "debug", "user_credentials": ["jenkins"],
                 "args": {"msg": "x"}}]}]})
        self.assertEqual(wf.user_credentials, ["jira"])
        self.assertEqual(wf.stages[0].steps[0].user_credentials, ["jenkins"])


class TestScheduleOwner(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _delete_users("uc-sched")
        cls.user = _make_user("uc-sched")
        cls.svc = _service()
        cls.path = write_workflow("""
name: sched-owner-workflow
stages:
  - name: call
    steps:
      - {name: echo, module: debug, args: {msg: "hi"}}
""", name="sched-owner")

    @classmethod
    def tearDownClass(cls):
        for row in repos().schedules.list_by_app("default"):
            if row["name"].startswith("uc-sched"):
                repos().schedules.delete(row["id"])
        _delete_users("uc-sched")

    def test_owner_is_stored_and_used_by_the_run(self):
        sched = ScheduleService(repos(), SETTINGS, application_id="default").create(
            name="uc-sched-run", cron="0 3 * * *", kind="run",
            workflow="sched-owner-workflow", owner_user_id=self.user["id"],
            actor=self.user["username"])
        self.assertEqual(sched["owner"], "uc-sched")
        self.assertEqual(sched["owner_problem"], "")

        out = ScheduleService(repos(), SETTINGS, application_id="default").run_now(
            sched["id"], actor=self.user["username"])
        self.assertTrue(out["run_id"], out)
        run = repos().runs.get(out["run_id"])
        self.assertEqual(run["actor_id"], self.user["id"])
        self.assertEqual(run["actor_source"], "schedule")
        wait_until(lambda: repos().runs.get(out["run_id"])["status"] in ("success", "failed"))

    def test_owner_leaving_disables_the_schedule(self):
        sched = ScheduleService(repos(), SETTINGS, application_id="default").create(
            name="uc-sched-leaver", cron="0 3 * * *", kind="run",
            workflow="sched-owner-workflow", owner_user_id=self.user["id"],
            actor=self.user["username"])
        repos().members.remove("default", self.user["id"])
        try:
            with self.assertRaises(BadRequest) as ctx:
                ScheduleService(repos(), SETTINGS, application_id="default").run_now(
                    sched["id"], actor="admin")
            self.assertIn("no longer a member", str(ctx.exception))
            row = repos().schedules.get(sched["id"])
            self.assertEqual(row["enabled"], 0)
            self.assertIn("Disabled", row["last_error"])
        finally:
            repos().members.add("default", self.user["id"], "developer", created_by="test")


class TestPersonalCredentialAPI(unittest.TestCase):
    """HTTP boundary: the owner is the session, and there is no `?user=` to impersonate."""

    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient

        from clearflight.api.app import create_app

        _delete_users("uc-api-alice", "uc-api-bob", "uc-api-admin")
        cls.alice = _make_user("uc-api-alice")
        cls.bob = _make_user("uc-api-bob")
        cls.admin = _make_user("uc-api-admin", system_admin=True)
        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()
        cls.alice_t = _users().login("uc-api-alice", PASSWORD)["token"]
        cls.bob_t = _users().login("uc-api-bob", PASSWORD)["token"]
        cls.admin_t = _users().login("uc-api-admin", PASSWORD)["token"]

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        _delete_users("uc-api-alice", "uc-api-bob", "uc-api-admin")

    def _h(self, token: str) -> dict:
        return {"Authorization": f"Bearer {token}", "X-ClearFlight-CSRF": "1"}

    def _add(self, token: str, type_name: str = "api", expires_at: str = "",
             token_value: str = "tok", name: str = "") -> dict:
        body = {"type": type_name,
                "inputs": {"api_url": "https://jira.example.com", "api_token": token_value},
                "expires_at": expires_at}
        if name:                       # the API ignores it; only a legacy client sends one
            body["name"] = name
        r = self.client.post("/api/v1/me/credentials", headers=self._h(token), json=body)
        self.assertIn(r.status_code, (200, 201), r.text)
        return r.json()

    def _reset(self) -> None:
        """One row per type per person: a leftover from the previous test would be updated
        rather than created, so each test starts from an empty list."""
        for tok in (self.alice_t, self.bob_t, self.admin_t):
            for c in self.client.get("/api/v1/me/credentials",
                                     headers=self._h(tok)).json():
                self.client.delete(f"/api/v1/me/credentials/{c['name']}",
                                   headers=self._h(tok))

    def setUp(self):
        self._reset()

    def test_create_and_list_only_my_rows(self):
        mine = self._add(self.alice_t)
        self.assertEqual(mine["name"], "api")
        self._add(self.bob_t)
        rows = self.client.get("/api/v1/me/credentials",
                               headers=self._h(self.alice_t)).json()
        self.assertEqual([c["name"] for c in rows], ["api"])
        self.assertEqual({c["owner_id"] for c in rows}, {self.alice["id"]})
        self.assertEqual(rows[0]["inputs"]["api_token"], PLACEHOLDER)
        # Bob has his own row under the same name; neither response leaked the other's id.
        bob = self.client.get("/api/v1/me/credentials", headers=self._h(self.bob_t)).json()
        self.assertEqual({c["owner_id"] for c in bob}, {self.bob["id"]})
        self.assertNotEqual(mine["id"], bob[0]["id"])

    def test_the_name_is_the_type_whatever_the_client_sends(self):
        item = self._add(self.alice_t, name="my-private-jira")
        self.assertEqual(item["name"], "api")
        rows = self.client.get("/api/v1/me/credentials",
                               headers=self._h(self.alice_t)).json()
        self.assertEqual([c["name"] for c in rows], ["api"])

    def test_a_second_post_replaces_instead_of_duplicating(self):
        first = self._add(self.alice_t, token_value="old-token")
        r = self.client.post("/api/v1/me/credentials", headers=self._h(self.alice_t), json={
            "type": "api",
            "inputs": {"api_url": "https://jira.example.com", "api_token": "new-token"},
        })
        self.assertEqual(r.status_code, 200, r.text)
        second = r.json()
        self.assertEqual(first["id"], second["id"])
        rows = self.client.get("/api/v1/me/credentials",
                               headers=self._h(self.alice_t)).json()
        self.assertEqual(len(rows), 1)
        resolved = _service().resolve([], user_names=["api"], user_id=self.alice["id"])
        self.assertEqual(resolved.cred["api"]["api_token"], "new-token")

    def test_rename_is_ignored(self):
        self._add(self.alice_t)
        r = self.client.post("/api/v1/me/credentials/api",
                             headers=self._h(self.alice_t),
                             json={"name": "something-else", "description": "renamed"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["name"], "api")
        self.assertEqual(r.json()["description"], "renamed")

    def test_update_accepts_the_form_payload_with_type(self):
        """The credential form sends `type` on create and update alike (one shared payload);
        the update model must accept and ignore it instead of 422ing on extra=forbid."""
        self._add(self.alice_t)
        r = self.client.post("/api/v1/me/credentials/api",
                             headers=self._h(self.alice_t),
                             json={
                                 "name": "api",
                                 "type": "api",
                                 "description": "edited",
                                 "inputs": {"api_url": "https://jira.example.com",
                                            "api_token": PLACEHOLDER},
                                 "expires_at": "",
                             })
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["description"], "edited")
        self.assertEqual(r.json()["name"], "api")

    def test_cannot_edit_another_persons_row(self):
        item = self._add(self.alice_t)
        r = self.client.post("/api/v1/me/credentials/api",
                             headers=self._h(self.bob_t), json={"description": "mine now"})
        self.assertEqual(r.status_code, 404, r.text)
        r = self.client.delete("/api/v1/me/credentials/api",
                               headers=self._h(self.bob_t))
        self.assertEqual(r.status_code, 404, r.text)
        still = self.client.get("/api/v1/me/credentials", headers=self._h(self.alice_t)).json()
        self.assertIn(item["id"], [c["id"] for c in still])

    def test_application_credential_list_excludes_personal_rows(self):
        self._add(self.alice_t)
        r = self.client.get("/api/v1/credentials", headers=self._h(self.alice_t))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual({c["owner_type"] for c in r.json()["items"]}, {"application"})

    def test_status_endpoint(self):
        self._add(self.alice_t, expires_at="2999-01-01")
        r = self.client.get("/api/v1/me/credentials/status",
                            headers=self._h(self.alice_t),
                            params={"names": "api,api-none"})
        self.assertEqual(r.status_code, 200, r.text)
        got = {row["name"]: row for row in r.json()}
        self.assertTrue(got["api"]["configured"])
        self.assertFalse(got["api"]["expired"])
        self.assertFalse(got["api-none"]["configured"])
        # Replacing the token with an expired one flips the same row.
        self._add(self.alice_t, expires_at="2020-01-01")
        got = {row["name"]: row for row in self.client.get(
            "/api/v1/me/credentials/status", headers=self._h(self.alice_t),
            params={"names": "api"}).json()}
        self.assertTrue(got["api"]["expired"])

    def test_a_system_admin_deletes_but_never_reads(self):
        self._add(self.alice_t)
        r = self.client.delete("/api/v1/credentials/users/uc-api-alice/api",
                               headers=self._h(self.admin_t))
        self.assertEqual(r.status_code, 200, r.text)
        left = self.client.get("/api/v1/me/credentials", headers=self._h(self.alice_t)).json()
        self.assertNotIn("api", [c["name"] for c in left])
        # A developer cannot use the offboarding path.
        self._add(self.alice_t)
        r = self.client.delete("/api/v1/credentials/users/uc-api-alice/api",
                               headers=self._h(self.bob_t))
        self.assertEqual(r.status_code, 403, r.text)

    def test_personal_rows_are_not_visible_in_the_app_credential_detail(self):
        item = self._add(self.alice_t)
        # By primary key, an application endpoint must still answer "not found".
        r = self.client.get(f"/api/v1/credentials/{item['id']}",
                            headers=self._h(self.alice_t))
        self.assertEqual(r.status_code, 404, r.text)


if __name__ == "__main__":
    unittest.main()
