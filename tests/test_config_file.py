"""config.yaml loading, precedence and error behaviour."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import clearflight.core.config_file as cf
from clearflight.core.config import Settings


def _config_envs() -> list:
    """Every CLEARFLIGHT_* plus HOST/PORT.

        Hand-listing them is easy to miss, and one miss leaks across tests.
        """
    return [k for k in os.environ if k.startswith("CLEARFLIGHT_")] + ["HOST", "PORT"]


MOVE_ENVS: list = []


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="af-cfg-")).resolve()
        self.path = self.tmp / "config.yaml"
        names = set(MOVE_ENVS) | set(_config_envs())
        self._saved = {k: os.environ.get(k) for k in names}
        for k in names:
            os.environ.pop(k, None)
        os.environ["CLEARFLIGHT_CONFIG"] = str(self.path)
        cf.reset_cache()

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        cf.reset_cache()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, text: str) -> None:
        self.path.write_text(text, encoding="utf-8")
        cf.reset_cache()


class TestPriority(_Base):
    def test_no_file_uses_defaults(self):
        s = Settings()
        self.assertEqual(s.backend, "auto")
        self.assertEqual(s.max_active_runs, 8)
        self.assertEqual(s.data_dir, Path(s.root) / "var")

    def test_file_overrides_defaults(self):
        self.write("""
execution:
  backend: local
  max_active_runs: 3
server:
  port: 9001
""")
        s = Settings()
        self.assertEqual(s.backend, "local")
        self.assertEqual(s.max_active_runs, 3)
        self.assertEqual(s.port, 9001)

    def test_env_beats_file(self):
        self.write("execution:\n  backend: local\n")
        os.environ["CLEARFLIGHT_BACKEND"] = "ansible"
        self.assertEqual(Settings().backend, "ansible")

    def test_port_env_fallback_chain(self):
        self.write("server:\n  port: 9001\n")
        self.assertEqual(Settings().port, 9001)
        os.environ["PORT"] = "9002"                 # generic variable injected by the PaaS
        self.assertEqual(Settings().port, 9002)
        os.environ["CLEARFLIGHT_PORT"] = "9003"              # CLEARFLIGHT_PORT is more specific, so it wins
        self.assertEqual(Settings().port, 9003)

    def test_empty_string_env_is_ignored(self):
        self.write("server:\n  auth_token: from-file\n")
        os.environ["CLEARFLIGHT_AUTH_TOKEN"] = "   "          # whitespace only means not set
        self.assertEqual(Settings().auth_token, "from-file")


class TestPaths(_Base):
    def test_relative_paths_anchor_at_file_dir(self):
        self.write("""
paths:
  data_dir: ./data
  workflow_dirs:
    - ./wf
    - ./wf2
""")
        s = Settings()
        self.assertEqual(s.data_dir, self.tmp / "data")
        self.assertEqual([str(p) for p in s.workflow_dirs],
                         [str(self.tmp / "wf"), str(self.tmp / "wf2")])

    def test_absolute_path_kept(self):
        self.write("paths:\n  data_dir: /var/lib/af\n")
        self.assertEqual(Settings().data_dir, Path("/var/lib/af"))

    def test_log_dir_empty_means_data_dir(self):
        self.write("paths:\n  data_dir: ./d\nlogging:\n  log_dir: ''\n")
        s = Settings()
        self.assertEqual(s.logs_dir, self.tmp / "d" / "logs")

    def test_comma_separated_env_for_dirs(self):
        self.write("paths:\n  workflow_dirs:\n    - ./a\n")
        os.environ["CLEARFLIGHT_WORKFLOW_DIRS"] = f"{self.tmp}/x,{self.tmp}/y"
        s = Settings()
        self.assertEqual([p.name for p in s.workflow_dirs], ["x", "y"])


class TestErrors(_Base):
    def test_syntax_error_fails_loudly(self):
        self.write("execution: [\n")
        with self.assertRaises(cf.ConfigError) as ctx:
            Settings()
        self.assertIn("syntax error", str(ctx.exception))

    def test_non_mapping_top_level(self):
        self.write("- a\n- b\n")
        with self.assertRaises(cf.ConfigError):
            Settings()

    def test_unsupported_version(self):
        self.write("version: 99\n")
        with self.assertRaises(cf.ConfigError) as ctx:
            Settings()
        self.assertIn("version", str(ctx.exception))

    def test_bool_key_is_explained(self):
        # YAML 1.1 parses a bare on as True: an `unknown key notify.True` error gives no clue
        self.write("notify:\n  on: failure\n")
        with self.assertRaises(cf.ConfigError) as ctx:
            Settings()
        self.assertIn("booleans", str(ctx.exception))

    def test_wrong_type_reports_key(self):
        self.write("execution:\n  max_active_runs: many\n")
        with self.assertRaises(cf.ConfigError) as ctx:
            Settings()
        self.assertIn("execution.max_active_runs", str(ctx.exception))

    def test_bool_accepts_yaml_and_env_spellings(self):
        self.write("execution:\n  demote: false\n")
        self.assertFalse(Settings().demote)
        os.environ["CLEARFLIGHT_DEMOTE"] = "yes"
        self.assertTrue(Settings().demote)
        os.environ["CLEARFLIGHT_DEMOTE"] = "0"
        self.assertFalse(Settings().demote)

    def test_unknown_keys_reported(self):
        self.write("execution:\n  backend: auto\n  max_active_run: 3\n")
        self.assertEqual(cf.unknown_keys(), ["execution.max_active_run"])

    def test_server_port_is_known_even_when_the_env_var_short_circuits(self):
        """PORT in the environment used to hide `server.port` from the registry.

        The key is registered as a side effect of reading it, so `_port()` returning early on
        `PORT`/`CLEARFLIGHT_PORT` left it unregistered -- and the deployed service (which always
        sets PORT) warned "unrecognized settings: server.port" on every boot, pointing ops at a
        config file that was in fact correct.
        """
        self.write("server:\n  port: 9001\n")
        os.environ["PORT"] = "3000"
        # The registry is process-global and only ever grows, so start from empty to make the
        # assertion mean something regardless of test order.
        with mock.patch.object(cf, "_known", set()):
            settings = Settings()
            self.assertEqual(settings.port, 3000)          # env wins over the file
            self.assertNotIn("server.port", cf.unknown_keys())


class TestReload(_Base):
    def test_cache_invalidates_on_file_change(self):
        """No manual cache reset: mtime + size detect the change on their own."""
        self.write("execution:\n  max_active_runs: 1\n")
        self.assertEqual(Settings().max_active_runs, 1)
        self.path.write_text("execution:\n  max_active_runs: 42\n", encoding="utf-8")
        self.assertEqual(Settings().max_active_runs, 42)


class TestLegacyEnvWarning(_Base):
    """The AF_* variables are never read, but their presence must still be announced."""

    def test_warns_when_only_the_old_env_prefix_is_present(self):
        from unittest import mock

        from clearflight.core import config as cfg

        legacy = cfg.LEGACY_ENV_PREFIX          # the old prefix, defined in one place
        # `mock.patch.dict` restores every key it saw, including ones deleted inside the block,
        # so this cannot leak into (or break) test_credentials, which sets the master key at
        # import time and needs it to stay set.
        with mock.patch.dict(os.environ, {legacy + "DATA_DIR": "/tmp/some-2.8-site"}):
            os.environ.pop("CLEARFLIGHT_DATA_DIR", None)
            os.environ.pop("CLEARFLIGHT_SECRET_KEY", None)
            cfg._warned_legacy_env = False
            try:
                with self.assertLogs("clearflight.config", level="WARNING") as logs:
                    cfg._warn_legacy_env()
                self.assertTrue(any(legacy + "DATA_DIR" in line for line in logs.output))
                self.assertTrue(any("CLEARFLIGHT_*" in line for line in logs.output))
            finally:
                cfg._warned_legacy_env = False

    def test_a_partial_migration_still_warns(self):
        """Setting one CLEARFLIGHT_* variable is not a migration.

        The warning used to be suppressed as soon as `CLEARFLIGHT_DATA_DIR` or
        `CLEARFLIGHT_SECRET_KEY` existed. An operator who adds only the secret key -- the one line
        they were told to add -- got silence, while `AF_DATA_DIR` still pointed at the real data
        directory (2.9.3 review 🟡5).
        """
        from unittest import mock

        from clearflight.core import config as cfg

        legacy = cfg.LEGACY_ENV_PREFIX
        with mock.patch.dict(os.environ, {legacy + "DATA_DIR": "/tmp/some-2.8-site",
                                          "CLEARFLIGHT_SECRET_KEY": "k" * 40}):
            os.environ.pop("CLEARFLIGHT_DATA_DIR", None)
            cfg._warned_legacy_env = False
            try:
                with self.assertLogs("clearflight.config", level="WARNING") as logs:
                    cfg._warn_legacy_env()
                text = "\n".join(logs.output)
                self.assertIn(legacy + "DATA_DIR", text)
                self.assertIn("ignored under these names", text)
            finally:
                cfg._warned_legacy_env = False


if __name__ == "__main__":
    unittest.main()
