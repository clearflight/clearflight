"""deploy/gen-keys.sh: both keys come from one script, and writing them is idempotent.

The point is not "it produces random bytes" but the contract the installer relies on:
- `--write` fills in only what is missing, so `install.sh` can call it on every run;
- `--force` is the only way to rotate a key;
- unrelated lines in the env file survive;
- the file ends up 0600 and the values never appear on stdout in write mode.
"""
from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "deploy" / "gen-keys.sh"

SECRET = "CLEARFLIGHT_SECRET_KEY"
TOKEN = "CLEARFLIGHT_CLIENT_TOKEN_KEY"

#: Variables the script reads; the test process must not leak its own into the child.
_INHERITED = ("CLEARFLIGHT_DATA_DIR", "DATA_DIR", "PYTHON", "ENV_FILE")


def run(*args: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in _INHERITED}
    return subprocess.run([str(SCRIPT), *args], capture_output=True, text=True, env=env)


def read_env(path: Path) -> dict:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
    return values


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

    def test_write_fills_missing_keys_and_is_0600(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "env"
            result = run("--write", str(path))
            self.assertEqual(0, result.returncode, result.stderr)
            values = read_env(path)
            self.assertTrue(values[SECRET])
            self.assertTrue(values[TOKEN])
            self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))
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
            self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))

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


if __name__ == "__main__":
    unittest.main()
