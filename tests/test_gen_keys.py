"""deploy/gen_keys.py: both keys come from one script, and writing them is idempotent.

The point is not "it produces random bytes" but the contract the installer relies on:
- `--write` fills in only what is missing, so `install.sh`/`install.bat` can call it every run;
- `--force` is the only way to rotate a key;
- unrelated lines in the env file survive;
- the file ends up 0600 and the values never appear on stdout in write mode.

The script is Python rather than shell so the Windows installer runs the same code, not a
translation of it: `os.name` only decides the default paths and whether a mode is meaningful.
"""
from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "deploy" / "gen_keys.py"

SECRET = "CLEARFLIGHT_SECRET_KEY"
TOKEN = "CLEARFLIGHT_CLIENT_TOKEN_KEY"

IS_WINDOWS = os.name == "nt"

#: Variables the script reads; the test process must not leak its own into the child.
_INHERITED = ("CLEARFLIGHT_DATA_DIR", "DATA_DIR", "PYTHON", "ENV_FILE")


def run(*args: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in _INHERITED}
    return subprocess.run([sys.executable, str(SCRIPT), *args],
                          capture_output=True, text=True, env=env)


def read_env(path: Path) -> dict:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
    return values


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


class TestGenKeys(unittest.TestCase):

    def test_print_emits_two_different_keys(self):
        result = run()
        self.assertEqual(0, result.returncode, result.stderr)
        values = {}
        for line in result.stdout.splitlines():
            key, value = line.split("=", 1)
            values[key] = value
        self.assertTrue(values[SECRET])
        self.assertTrue(values[TOKEN])
        self.assertNotEqual(values[SECRET], values[TOKEN],
                            "the credential key and the token key must not be the same secret")

    def test_print_can_target_cmd_and_powershell(self):
        # The Windows installer cannot source a POSIX line: `set KEY=value` is what cmd reads.
        cmd = run("--format", "cmd")
        self.assertEqual(0, cmd.returncode, cmd.stderr)
        self.assertIn(f"set {SECRET}=", cmd.stdout)
        ps = run("--format", "powershell")
        self.assertEqual(0, ps.returncode, ps.stderr)
        self.assertIn(f"$env:{SECRET}=", ps.stdout)

    def test_print_never_writes_a_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "env"
            self.assertEqual(0, run("--format", "posix").returncode)
            self.assertFalse(path.exists())

    def test_write_fills_missing_keys_and_is_0600(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "env"
            result = run("--write", str(path))
            self.assertEqual(0, result.returncode, result.stderr)
            values = read_env(path)
            self.assertTrue(values[SECRET])
            self.assertTrue(values[TOKEN])
            if not IS_WINDOWS:              # Windows has no 0600; the ACL is the equivalent
                self.assertEqual(0o600, mode(path))
            self.assertNotIn(values[SECRET], result.stdout,
                             "write mode must not echo the secret to stdout")

    def test_a_rerun_keeps_the_existing_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "env"
            self.assertEqual(0, run("--write", str(path)).returncode)
            first = read_env(path)
            second = run("--write", str(path))
            self.assertEqual(0, second.returncode, second.stderr)
            self.assertEqual(first, read_env(path),
                             "--write must never rotate a key that ciphertext depends on")
            self.assertIn("kept", second.stderr)

    def test_force_is_the_only_way_to_rotate(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "env"
            self.assertEqual(0, run("--write", str(path)).returncode)
            first = read_env(path)
            self.assertEqual(0, run("--write", "--force", str(path)).returncode)
            second = read_env(path)
            self.assertNotEqual(first[SECRET], second[SECRET])
            self.assertNotEqual(first[TOKEN], second[TOKEN])

    def test_force_without_write_rotates(self):
        # `--force` implies `--write`; a rotation flag that needs a second flag to take effect
        # is a flag that silently does nothing.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "env"
            self.assertEqual(0, run("--write", str(path)).returncode)
            first = read_env(path)
            self.assertEqual(0, run("--force", str(path)).returncode)
            self.assertNotEqual(first[SECRET], read_env(path)[SECRET])

    def test_other_configuration_survives(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "env"
            path.write_text("CLEARFLIGHT_DATA_DIR=/data/clearflight\n"
                            "# keep this comment\n", encoding="utf-8")
            self.assertEqual(0, run("--write", str(path)).returncode)
            text = path.read_text(encoding="utf-8")
            self.assertIn("CLEARFLIGHT_DATA_DIR=/data/clearflight", text)
            self.assertIn("# keep this comment", text)
            self.assertEqual(2, sum(1 for line in text.splitlines()
                                    if line.startswith((SECRET + "=", TOKEN + "="))))
            if not IS_WINDOWS:
                self.assertEqual(0o600, mode(path))

    def test_an_existing_assignment_is_replaced_not_duplicated(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "env"
            path.write_text(f"{SECRET}=placeholder\n{TOKEN}=placeholder\n", encoding="utf-8")
            self.assertEqual(0, run("--write", "--force", str(path)).returncode)
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("placeholder", text)
            self.assertEqual(1, text.count(SECRET + "="))
            self.assertEqual(1, text.count(TOKEN + "="))

    def test_a_path_without_write_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run(str(Path(tmp) / "env"))
            self.assertNotEqual(0, result.returncode)
            self.assertIn("--write", result.stderr)

    def test_a_key_on_disk_is_adopted_not_regenerated(self):
        """An older install keeps its keys under <data_dir>; naming new bytes in the environment
        would make every stored credential undecryptable."""
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            path = Path(tmp) / "env"
            path.write_text(f"CLEARFLIGHT_DATA_DIR={data}\n", encoding="utf-8")
            (data / "secret.key").write_text("FernetKeyOnDisk" + "A" * 28 + "\n", encoding="utf-8")
            (data / "client_token.key").write_text("TokenKeyOnDisk\n", encoding="utf-8")

            result = run("--write", str(path))
            self.assertEqual(0, result.returncode, result.stderr)
            values = read_env(path)
            self.assertEqual("FernetKeyOnDisk" + "A" * 28, values[SECRET])
            self.assertEqual("TokenKeyOnDisk", values[TOKEN])
            self.assertIn("adopted", result.stderr)

    def test_data_dir_from_the_environment_wins(self):
        # install.sh passes DATA_DIR explicitly; the key on disk there is the one in use.
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            (data / "secret.key").write_text("FromDataDirKey\n", encoding="utf-8")
            path = Path(tmp) / "env"
            env = {k: v for k, v in os.environ.items() if k not in _INHERITED}
            env["DATA_DIR"] = str(data)
            result = subprocess.run([sys.executable, str(SCRIPT), "--write", str(path)],
                                    capture_output=True, text=True, env=env)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual("FromDataDirKey", read_env(path)[SECRET])

    def test_force_ignores_the_key_on_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            path = Path(tmp) / "env"
            path.write_text(f"CLEARFLIGHT_DATA_DIR={data}\n", encoding="utf-8")
            (data / "secret.key").write_text("OldKeyOnDisk\n", encoding="utf-8")

            self.assertEqual(0, run("--write", "--force", str(path)).returncode)
            self.assertNotEqual("OldKeyOnDisk", read_env(path)[SECRET])

    def test_help_documents_both_keys_and_where_they_are_read(self):
        result = run("--help")
        self.assertEqual(0, result.returncode)
        self.assertIn(SECRET, result.stdout)
        self.assertIn(TOKEN, result.stdout)
        self.assertIn("secret.key", result.stdout)
        self.assertIn("client_token.key", result.stdout)


class TestKeyGeneration(unittest.TestCase):
    """Unit-level: the helpers the CLI is built on, without a subprocess."""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "deploy"))
        import gen_keys  # noqa: E402
        self.gen_keys = gen_keys

    def tearDown(self):
        sys.path.pop(0)

    def test_fingerprint_is_stable_and_short(self):
        one = self.gen_keys.fingerprint("value")
        self.assertEqual(one, self.gen_keys.fingerprint("value"))
        self.assertEqual(12, len(one))
        self.assertNotEqual(one, self.gen_keys.fingerprint("other"))

    def test_upsert_keeps_order_and_appends_once(self):
        lines = ["A=1", "B=2"]
        lines = self.gen_keys.upsert(lines, "C", "3")
        self.assertEqual(["A=1", "B=2", "", "C=3"], lines)
        lines = self.gen_keys.upsert(lines, "A", "9")
        self.assertEqual(["A=9", "B=2", "", "C=3"], lines)

    def test_current_value_takes_the_last_assignment(self):
        self.assertEqual("2", self.gen_keys.current_value(["K=1", "K=2"], "K"))
        self.assertEqual("", self.gen_keys.current_value(["#K=1"], "K"))

    def test_disk_key_trims_whitespace(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "secret.key"
            path.write_text("  key\n\n", encoding="utf-8")
            self.assertEqual("key", self.gen_keys.disk_key(Path(tmp), "secret.key"))

    def test_a_missing_or_empty_disk_key_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual("", self.gen_keys.disk_key(Path(tmp), "secret.key"))
            (Path(tmp) / "secret.key").write_text("   \n", encoding="utf-8")
            self.assertEqual("", self.gen_keys.disk_key(Path(tmp), "secret.key"))

    def test_new_secrets_differ(self):
        self.assertNotEqual(self.gen_keys.new_secret(), self.gen_keys.new_secret())
        self.assertNotEqual(self.gen_keys.new_token(), self.gen_keys.new_token())


class TestWindowsKeyDefaults(unittest.TestCase):
    """The key script chooses paths by platform; both answers must be sane and distinct."""

    def setUp(self):
        import sys
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "deploy"))
        import gen_keys  # noqa: E402
        self.gen_keys = gen_keys

    def tearDown(self):
        import sys
        sys.path.pop(0)

    def test_posix_default_is_the_systemd_environment_file(self):
        from unittest import mock

        with mock.patch.object(self.gen_keys, "IS_WINDOWS", False), \
                mock.patch.dict(os.environ, {"ENV_FILE": ""}, clear=False):
            self.assertEqual("/etc/clearflight/env", str(self.gen_keys.default_env_file()))

    def test_windows_default_is_programdata(self):
        from unittest import mock

        with mock.patch.object(self.gen_keys, "IS_WINDOWS", True), \
                mock.patch.dict(os.environ, {"ENV_FILE": "", "ProgramData": r"C:\ProgramData"}):
            # Compared with forward slashes: on a POSIX host `pathlib.Path` joins with `/`
            # even for a Windows-looking drive, while the real host produces `\`. The shape is
            # what matters here, not the separator the test process happens to use.
            self.assertEqual("C:/ProgramData/clearflight/env",
                             str(self.gen_keys.default_env_file()).replace("\\", "/"))

    def test_an_explicit_env_file_wins_on_both_platforms(self):
        from unittest import mock

        for windows in (True, False):
            with mock.patch.object(self.gen_keys, "IS_WINDOWS", windows), \
                    mock.patch.dict(os.environ, {"ENV_FILE": "/tmp/explicit-env"}):
                self.assertEqual("/tmp/explicit-env", str(self.gen_keys.default_env_file()))


if __name__ == "__main__":
    unittest.main()
