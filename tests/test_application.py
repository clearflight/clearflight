"""Application multi-tenant isolation: registration, same credential name across apps, resource isolation."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _pg import create_database  # noqa: E402
from test_workflow_repo import make_repo  # noqa: E402

from pydantic import ValidationError  # noqa: E402

from clearflight.api.schemas.applications import ApplicationCreateIn  # noqa: E402
from clearflight.core.config import Settings  # noqa: E402
from clearflight.core.db import ConnectionPool, migrate  # noqa: E402

from clearflight.repositories import Repositories, ensure_default_app  # noqa: E402
from clearflight.services.applications import ApplicationService  # noqa: E402
from clearflight.services.applications import _auto_credential_name, _token_username  # noqa: E402
from clearflight.services.credentials import CredentialService  # noqa: E402
from clearflight.services.errors import BadRequest, Conflict  # noqa: E402

APP_A = "111111111111111"
APP_B = "222222222222222"

# The smallest workflow the sync will accept: the point of these cases is the credential
# round-trip, but a repository with no workflows would make the sync fail for other reasons
WF_HELLO = """
name: scm-wf
stages:
  - name: build
    steps:
      - {name: echo, module: command, args: {cmd: "echo hi"}}
"""


def _setup():
    tmp = Path(tempfile.mkdtemp(prefix="af-app-"))
    s = Settings(
        data_dir=tmp / "var",
        workflow_dirs=[tmp / "wf"],
        module_dirs=[tmp / "mod"],
        log_dir=tmp / "logs",
        cleanup_enabled=False,
    )
    s.ensure_dirs()
    for d in (tmp / "wf", tmp / "comp", tmp / "mod"):
        d.mkdir(parents=True, exist_ok=True)
    pool = ConnectionPool(create_database(), pool_size=2)
    migrate(pool, s)
    repos = Repositories(pool)
    # bootstrap creates the default application on an empty database (it is not part
    # of the migration), so create it explicitly here
    ensure_default_app(repos)
    return s, repos


class TestApplicationIdSchema(unittest.TestCase):
    """The API request schema accepts 6-15 digit IDs (mirrors services/applications.py).

    Both layers guard the same rule; this pins the schema side so the two cannot drift.
    """

    def test_boundaries_accepted(self):
        for good in ("123456", "123456789012345"):   # 6 and 15 digits
            self.assertEqual(ApplicationCreateIn(id=good, name="x").id, good)

    def test_out_of_range_rejected(self):
        for bad in ("12345", "1234567890123456"):    # 5 and 16 digits
            with self.assertRaises(ValidationError):
                ApplicationCreateIn(id=bad, name="x")

    def test_non_digits_rejected(self):
        with self.assertRaises(ValidationError):
            ApplicationCreateIn(id="12345a", name="x")


class TestApplication(unittest.TestCase):
    def setUp(self):
        self.settings, self.repos = _setup()
        self.apps = ApplicationService(self.repos, self.settings)

    def test_register_and_list(self):
        a = self.apps.register(APP_A, "alpha")
        self.apps.register(APP_B, "beta")
        self.assertEqual(a["name"], "alpha")
        self.assertEqual(a["id"], APP_A)
        names = {x["name"] for x in self.apps.list()}
        self.assertIn("default", names, "An empty database should come with the default application")
        self.assertIn("alpha", names)
        self.assertIn("beta", names)
        # registration initialises the application directory
        self.assertTrue((self.settings.app_dir(a["id"]) / "workflows").exists())

    def test_register_invalid_id(self):
        for bad in ("", "abc", "123", "12345",  # fewer than 6 digits
                    "1234567890123456", "12345678901234a"):  # 16 digits / contains a letter
            with self.assertRaises(BadRequest):
                self.apps.register(bad, "x")

    def test_register_id_boundaries(self):
        """6 and 15 digits are both accepted; the ID stays a string (leading zeros survive)."""
        self.assertEqual(self.apps.register("123456", "six")["id"], "123456")
        self.assertEqual(self.apps.register("001234567890123", "fifteen")["id"],
                         "001234567890123")

    def test_register_duplicate_id_conflict(self):
        self.apps.register(APP_A, "alpha")
        with self.assertRaises(Conflict):
            self.apps.register(APP_A, "beta")  # a different name with the same id is rejected too

    def test_register_duplicate_name_conflict(self):
        self.apps.register(APP_A, "alpha")
        with self.assertRaises(Conflict):
            self.apps.register(APP_B, "alpha")

    def test_credential_isolation(self):
        a = self.apps.register(APP_A, "alpha")["id"]
        b = self.apps.register(APP_B, "beta")["id"]
        svc_a = CredentialService(self.repos, self.settings, application_id=a)
        svc_a.ensure_seeded()
        svc_b = CredentialService(self.repos, self.settings, application_id=b)
        svc_b.ensure_seeded()

        svc_a.create("demo-api", "api", {"api_url": "https://a", "api_token": "tok",
                                         "header_name": "Authorization"})
        self.assertEqual([c["name"] for c in svc_a.list()["items"]], ["demo-api"])
        # neither B nor default can see the credentials of A
        self.assertEqual(svc_b.list()["items"], [])
        svc_default = CredentialService(self.repos, self.settings, application_id="default")
        self.assertEqual(svc_default.list()["items"], [])

    def test_same_credential_name_across_apps(self):
        """The unique constraint moved from name to (application_id, name).

        Different applications may now share a credential name.
        """
        a = self.apps.register(APP_A, "alpha")["id"]
        b = self.apps.register(APP_B, "beta")["id"]
        svc_a = CredentialService(self.repos, self.settings, application_id=a)
        svc_a.ensure_seeded()
        svc_b = CredentialService(self.repos, self.settings, application_id=b)
        svc_b.ensure_seeded()

        svc_a.create("shared-token", "api", {"api_url": "x", "api_token": "a",
                                             "header_name": "Authorization"})
        svc_b.create("shared-token", "api", {"api_url": "x", "api_token": "b",
                                             "header_name": "Authorization"})
        self.assertEqual(svc_a.get("shared-token")["inputs"]["api_url"], "x")
        self.assertEqual(svc_b.get("shared-token")["inputs"]["api_url"], "x")

    def test_run_isolation(self):
        a = self.apps.register(APP_A, "alpha")["id"]
        b = self.apps.register(APP_B, "beta")["id"]
        self.repos.runs.create("run-a", "wf-a", "", {}, "local", application_id=a)
        self.repos.runs.create("run-b", "wf-b", "", {}, "local", application_id=b)

        page_a = self.repos.runs.page(application_id=a)["items"]
        page_b = self.repos.runs.page(application_id=b)["items"]
        self.assertEqual([r["id"] for r in page_a], ["run-a"])
        self.assertEqual([r["id"] for r in page_b], ["run-b"])
        self.assertEqual(self.repos.runs.count_active(a), 1)
        self.assertEqual(self.repos.runs.count_active(b), 1)

    # ------------------------------------------------------------ SCM token at registration
    # A new application has no credentials yet, so the register form takes the token itself
    # (scm_token): it is stored as an scm credential and bound to the application.

    def _local_repo(self):
        repo = Path(tempfile.mkdtemp(prefix="af-scm-repo-")) / "wf"
        make_repo(repo, {"hello.yml": WF_HELLO})
        return repo

    def test_register_with_a_token_creates_and_binds_an_scm_credential(self):
        repo = self._local_repo()
        token = "ghp_" + "A" * 36
        app = self.apps.register(APP_A, "alpha", workflow_repo=str(repo),
                                 scm_token=token, scm_username="scm-user")

        name = app["scm_credential"]
        self.assertTrue(name.startswith("scm-"), name)
        svc = CredentialService(self.repos, self.settings, application_id=APP_A)
        cred = svc.get(name)
        self.assertEqual(cred["type_name"], "scm")
        self.assertEqual(cred["inputs"]["username"], "scm-user")
        # Secret inputs are encrypted and never echoed back in any response
        self.assertNotIn(token, repr(cred))
        # The registration-time sync already used this config
        self.assertTrue(app["workflow_rev"], app.get("workflow_sync_error"))

    def test_register_derives_the_username_from_the_host(self):
        self.assertEqual(_token_username("https://github.com/acme/wf.git"), "x-access-token")
        self.assertEqual(_token_username("https://gitlab.com/acme/wf.git"), "oauth2")
        self.assertEqual(_token_username("ssh://git@example.com/acme/wf.git"), "git")
        self.assertEqual(_auto_credential_name("https://github.com/acme/wf.git"),
                         "scm-github-com")
        self.assertEqual(_auto_credential_name("/srv/git/wf"), "scm-token")

    def test_register_rejects_a_token_without_a_repository(self):
        with self.assertRaises(BadRequest):
            self.apps.register(APP_A, "alpha", scm_token="ghp_" + "C" * 36)
        self.assertIsNone(self.repos.applications.get(APP_A))


if __name__ == "__main__":
    unittest.main(verbosity=2)
