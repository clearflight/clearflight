"""Tightening permissions when config.yaml contains a password (2.16.7).

Background: a step runs as `clearflight-runner` while config.yaml defaults to 0644. With the
service started as root, `var/secret.key` is 0600 and a script cannot read it -- but one line in
config.yaml, `url: postgresql://user:pass@host/db`, is one `cat` away. These cases pin three
things: recognising which values count as secrets, tightening when possible, and saying so
without blocking start-up when tightening is impossible.
"""

from __future__ import annotations

import os
import pwd
import stat
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clearflight.core import config_file as cf  # noqa: E402
from clearflight.core.config import Settings  # noqa: E402


class _ConfigCase(unittest.TestCase):
    """One config.yaml per case, so they cannot affect each other."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.path = self.dir / "config.yaml"
        self._env = mock.patch.dict(os.environ, {"CLEARFLIGHT_CONFIG": str(self.path)})
        self._env.start()
        cf.reset_cache()

    def tearDown(self) -> None:
        self._env.stop()
        cf.reset_cache()
        self._tmp.cleanup()

    def write(self, text: str, mode: int = 0o644) -> Path:
        self.path.write_text(textwrap.dedent(text), encoding="utf-8")
        os.chmod(self.path, mode)
        cf.reset_cache()
        return self.path

    def mode(self) -> int:
        return stat.S_IMODE(self.path.stat().st_mode)


class TestSecretDetection(_ConfigCase):
    def test_recognises_password_and_dsn_with_password(self):
        self.write("""
        database:
          url: postgresql://clearflight:s3cret@db:5432/clearflight
        notify:
          smtp:
            password: hunter2
          webhook: https://hooks.example.com/services/ABC
        """)
        self.assertEqual(cf.secret_keys(), ["database.url", "notify.smtp.password"])

    def test_plain_host_and_empty_values_are_not_secrets(self):
        self.write("""
        database:
          url: postgresql://db:5432/clearflight
        notify:
          smtp:
            password: ""
          webhook: https://hooks.example.com/services/ABC
        """)
        self.assertEqual(cf.secret_keys(), [])

    def test_auth_token_is_a_secret(self):
        self.write("""
        security:
          auth_token: ops-token-value
        """)
        self.assertEqual(cf.secret_keys(), ["security.auth_token"])


class TestHardening(_ConfigCase):
    def test_secret_in_a_world_readable_file_is_tightened(self):
        self.write("""
        notify:
          smtp:
            password: hunter2
        """, mode=0o644)
        self.assertEqual(cf.harden_secrets(), [])
        self.assertEqual(self.mode(), 0o600)

    def test_file_without_secrets_keeps_its_mode(self):
        self.write("""
        server:
          host: 127.0.0.1
        """, mode=0o644)
        self.assertEqual(cf.harden_secrets(), [])
        self.assertEqual(self.mode(), 0o644)

    def test_already_restricted_file_is_left_alone(self):
        self.write("""
        notify:
          smtp:
            password: hunter2
        """, mode=0o600)
        self.assertEqual(cf.harden_secrets(), [])
        self.assertEqual(self.mode(), 0o600)

    def test_repeated_checks_do_not_warn_twice(self):
        self.write("""
        notify:
          smtp:
            password: hunter2
        """, mode=0o644)
        self.assertEqual(cf.harden_secrets(), [])
        # The second time (reload_settings / constructing Settings again) must not report the issue again
        self.assertEqual(cf.harden_secrets(), [])
        self.assertEqual(self.mode(), 0o600)

    @unittest.skipIf(os.geteuid() != 0, "root is needed to chown the file to someone else")
    def test_foreign_owner_is_reported_instead_of_silently_ignored(self):
        self.write("""
        database:
          url: postgresql://clearflight:s3cret@db:5432/clearflight
        """, mode=0o644)
        os.chown(self.path, pwd.getpwnam("nobody").pw_uid, -1)
        try:
            problems = cf.harden_secrets()
            self.assertEqual(len(problems), 1, problems)
            self.assertIn("chmod 600", problems[0])
            self.assertIn("database.url", problems[0])
            # A failed chmod must not pretend it worked, and start-up must still continue
            self.assertEqual(self.mode(), 0o644)
        finally:
            os.chown(self.path, os.geteuid(), -1)


class TestSettingsIntegration(_ConfigCase):
    def test_settings_surfaces_the_problem_without_refusing_to_start(self):
        self.write("""
        notify:
          smtp:
            password: hunter2
        """, mode=0o644)
        settings = Settings()
        self.assertEqual(settings.config_warnings, [])
        public = settings.public_dict()
        self.assertEqual(public["config_file"], str(self.path))
        self.assertEqual(public["config_file_mode"], "0600")
        self.assertEqual(public["config_warnings"], [])

    @unittest.skipIf(os.geteuid() != 0, "root is needed to chown the file to someone else")
    def test_settings_reports_a_warning_that_an_operator_can_act_on(self):
        self.write("""
        notify:
          smtp:
            password: hunter2
        """, mode=0o644)
        os.chown(self.path, pwd.getpwnam("nobody").pw_uid, -1)
        try:
            settings = Settings()
            self.assertEqual(len(settings.config_warnings), 1)
            message = settings.config_warnings[0]
            self.assertIn("notify.smtp.password", message)
            # The warning itself must not write the secret into the log
            self.assertNotIn("hunter2", message)
        finally:
            os.chown(self.path, os.geteuid(), -1)


if __name__ == "__main__":
    unittest.main()
