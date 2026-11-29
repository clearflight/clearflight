"""Built-in credential catalog: never writes files.

- the `ssh` type is gone from the catalog (it wrote the PEM as a temp file, adding a
  path where it could be copied into the workspace and then collected as an artifact)
- `scm` keeps the `ssh_key_data` field (still stored encrypted) but no longer writes
  a file and no longer has `CLEARFLIGHT_SCM_KEY_FILE`
- custom types may still declare a `file` injector; the file is chowned to the
  privilege-dropped run user

The project is not released yet, so "an old database still has the ssh type" cannot
happen and no retirement / migration compatibility is needed.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos  # noqa: E402

from clearflight.credential_catalog import SEED_TYPES  # noqa: E402
from clearflight.repositories.credentials import Scope  # noqa: E402
from clearflight.services.credentials import CredentialService  # noqa: E402

STALE_ID = "af9999999999"


def _cleanup_stale() -> None:
    r = repos()
    for row in r.credential_types.list(limit=500):
        if row["id"] == STALE_ID or row["name"].startswith("p3r-"):
            try:
                r.credential_types.delete(row["id"])
            except Exception:
                pass
    for c in r.credentials.page(limit=200, scope=Scope.app("default"))["items"]:
        if c["name"].startswith("p3r-"):
            try:
                r.credentials.delete(c["id"])
            except Exception:
                pass


class TestCatalog(unittest.TestCase):
    def test_no_builtin_writes_files(self):
        offenders = {t["name"]: list((t.get("injectors") or {}).get("file") or {})
                     for t in SEED_TYPES if (t.get("injectors") or {}).get("file")}
        self.assertEqual(offenders, {}, f"Built-in types still write files: {offenders}")

    def test_ssh_type_is_gone(self):
        self.assertNotIn("ssh", [t["name"] for t in SEED_TYPES])

    def test_scm_keeps_key_field_but_no_file_injector(self):
        scm = next(t for t in SEED_TYPES if t["name"] == "scm")
        self.assertIn("ssh_key_data", [f["id"] for f in scm["inputs"]["fields"]])
        self.assertNotIn("file", scm["injectors"])
        env = scm["injectors"].get("env") or {}
        self.assertNotIn("CLEARFLIGHT_SCM_KEY_FILE", env)
        self.assertFalse(any("clearflight.filename." in str(v) for v in env.values()))


class TestCredentialFileOwnership(unittest.TestCase):
    """Under a privilege-dropped deployment the credential file must belong to the run user —
    otherwise CLEARFLIGHT_CRED_FILE_* points at a dead path.

    Built-in types no longer write files, but a custom type's `file` injector still does:
    the file is created by the service process (root), and without a chown clearflight-runner
    cannot read it (observed as `cat: Permission denied`).
    """

    def setUp(self):
        _cleanup_stale()
        self.svc = CredentialService(repos(), SETTINGS)

    def tearDown(self):
        _cleanup_stale()

    def test_credential_files_are_chowned_to_run_user(self):
        import os
        import pwd

        try:
            pwd.getpwnam("clearflight-runner")
        except KeyError:
            self.skipTest("no clearflight-runner user")
        if os.geteuid() != 0:
            self.skipTest("not root, cannot chown")

        self.svc.create_type(
            name="p3r-file-type", kind="custom", display="File injection",
            inputs={"fields": [{"id": "key", "label": "private key", "type": "string",
                                "secret": True}], "required": ["key"]},
            injectors={"file": {"template.key": "{{ key }}"}})
        self.svc.create(name="p3r-file-cred", type_name="p3r-file-type",
                        inputs={"key": "-----BEGIN-----\nAAAA\n-----END-----"})

        from clearflight.engine import Engine

        eng = Engine(settings=SETTINGS, repos=repos())
        eng._run_user, eng._run_group = "clearflight-runner", "clearflight-runner"
        rid = "p3rchown0001"
        try:
            resolved = eng._bind_credentials(rid, ["p3r-file-cred"])
            self.assertTrue(resolved and resolved.files, "No credential file was produced")
            for path in resolved.files.values():
                st = os.stat(path)
                self.assertEqual(pwd.getpwuid(st.st_uid).pw_name, "clearflight-runner",
                                 f"{path} is still owned by {pwd.getpwuid(st.st_uid).pw_name}")
                self.assertEqual(st.st_mode & 0o777, 0o600)
        finally:
            import shutil
            shutil.rmtree(Path(SETTINGS.run_dir(rid)), ignore_errors=True)
            from clearflight import redact
            redact.clear(rid)


if __name__ == "__main__":
    unittest.main()
