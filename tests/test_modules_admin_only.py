"""The module inventory is a system-level view: system administrators only (3.3.x).

Why the line sits there: a module is code that whoever runs this deployment drops into
`modules/`. The list exposes the directory layout, each file's source and its docs, and nothing on
the page changes any of it -- there is no action for a reader to take, which is exactly the case
docs/CONVENTIONS.md files under "system-level inventory". A workflow author calls a module by name
(`module: <name>`) and never needs the page; the engine reads the registry directly, so a run is
unaffected by this restriction (that half is covered by `tests/test_modules.py`).
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import MODULE_DIR, SETTINGS, repos, write_module  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from clearflight import modules as registry  # noqa: E402
from clearflight.api.app import create_app  # noqa: E402

PASSWORD = "ModAdmin9x"

MODULE_SRC = '''
DOCUMENTATION = """
module: mod_admin_probe
short_description: Probe for the administrator-only inventory test
description: Written by the test; never executed.
"""
EXAMPLES = ""
RETURN = ""
'''

_MODULE_NAME = "mod_admin_probe"

_SHARED = {}


def _clear_users() -> None:
    r = repos()
    for u in r.users.list():
        r.users.delete(u["id"])


def _shared():
    """One app and two identities for the whole module (shared database)."""
    if _SHARED:
        return _SHARED
    _clear_users()
    client = TestClient(create_app(SETTINGS))
    client.__enter__()

    def register(username: str) -> str:
        r = client.post("/api/v1/auth/register",
                        headers={"X-ClearFlight-Return-Token": "1"},
                        json={"username": username, "password": PASSWORD})
        assert r.status_code == 201, r.text
        return r.json()["token"]

    admin = register("mod-admin")     # first account -> system administrator
    plain = register("mod-plain")     # developer in the default application
    _SHARED.update(client=client, admin=admin, plain=plain)
    return _SHARED


def setUpModule() -> None:
    write_module(MODULE_SRC, name=_MODULE_NAME)
    registry.service(refresh=True)


def tearDownModule() -> None:
    """Leave the database and the module directory as found: other modules assume both are clean."""
    (MODULE_DIR / f"{_MODULE_NAME}.py").unlink(missing_ok=True)
    registry.service(refresh=True)
    _clear_users()


class TestModulesAreAdministratorOnly(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        shared = _shared()
        cls.client = shared["client"]
        cls.admin_token = shared["admin"]
        cls.plain_token = shared["plain"]

    def _admin(self) -> dict:
        return {"Authorization": f"Bearer {self.admin_token}"}

    def _developer(self) -> dict:
        return {"Authorization": f"Bearer {self.plain_token}"}

    def test_a_developer_cannot_list_modules(self):
        r = self.client.get("/api/v1/modules", headers=self._developer())
        self.assertEqual(r.status_code, 403, r.text)
        self.assertEqual(r.json()["error"]["code"], "forbidden")

    def test_a_developer_cannot_read_one_modules_source(self):
        """The detail endpoint returns the file body: the strongest reason to close it."""
        r = self.client.get(f"/api/v1/modules/{_MODULE_NAME}", headers=self._developer())
        self.assertEqual(r.status_code, 403, r.text)
        self.assertNotIn("source", r.text)

    def test_a_developer_cannot_rescan(self):
        r = self.client.post("/api/v1/modules/reload", headers=self._developer())
        self.assertEqual(r.status_code, 403, r.text)

    def test_an_administrator_still_gets_the_inventory(self):
        r = self.client.get("/api/v1/modules", headers=self._admin())
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertIn(_MODULE_NAME, [m["name"] for m in body["items"]])
        self.assertTrue(body["module_dirs"], "an administrator still sees where modules are read from")

    def test_the_restriction_is_on_the_inventory_not_on_using_a_module(self):
        """A developer's release keeps working: the engine resolves `module:` through the registry.

        If this ever needs the HTTP API to stay open, the API is the wrong place for the check --
        fix the engine's lookup instead of relaxing the endpoint.
        """
        self.assertEqual(self.client.get("/api/v1/modules", headers=self._developer()).status_code,
                         403)
        self.assertIsNotNone(registry.service(refresh=True).get(_MODULE_NAME))


if __name__ == "__main__":
    unittest.main()
