"""2.9.3 review 🔴3: scrubbing the ansible private-data-dir must actually scrub.

`_scrub_pdd()` ran in the `finally` of the runner call, so two failures were both silent and
both plausible:

1. `cmd[i] = part.replace(s, MASK)` used `s` outside the generator that bound it. A generator
   expression's loop variable is local to the generator, so the line raised
   `NameError: name 's' is not defined` -- but only when a secret really was in the command
   line, i.e. exactly the case the function exists for.
2. `artifacts/*/stdout` was never read. The file header says it can hold plaintext; nothing did
   anything about it.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from clearflight.backend_ansible import _scrub_pdd  # noqa: E402
from clearflight.redact import MASK  # noqa: E402

SECRET = "s3cret-value-do-not-print"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class TestScrubPdd(unittest.TestCase):
    def setUp(self):
        self.pdd = Path(tempfile.mkdtemp(prefix="af-pdd-"))
        self.addCleanup(shutil.rmtree, self.pdd, True)

    def test_secret_in_the_command_line_is_masked(self):
        cmd = self.pdd / "artifacts" / "abc" / "command"
        _write(cmd, json.dumps({
            "command": ["ansible-playbook", "-e", f"token={SECRET}", "site.yml"],
            "env": {"CLEARFLIGHT_CRED_REF_registry": SECRET, "PATH": "/usr/bin"},
        }))
        _scrub_pdd(str(self.pdd), [SECRET])          # used to raise NameError here

        data = json.loads(cmd.read_text(encoding="utf-8"))
        self.assertIn(MASK, " ".join(data["command"]))
        self.assertNotIn(SECRET, cmd.read_text(encoding="utf-8"))
        self.assertNotIn("CLEARFLIGHT_CRED_REF_registry", data["env"])
        self.assertEqual(data["env"]["PATH"], "/usr/bin")

    def test_secret_in_stdout_and_stderr_is_masked(self):
        out = self.pdd / "artifacts" / "abc" / "stdout"
        err = self.pdd / "artifacts" / "abc" / "stderr"
        _write(out, f"TASK [debug] ok\npassword={SECRET}\n")
        _write(err, f"warning: {SECRET} is invalid\n")

        _scrub_pdd(str(self.pdd), [SECRET])

        self.assertNotIn(SECRET, out.read_text(encoding="utf-8"))
        self.assertNotIn(SECRET, err.read_text(encoding="utf-8"))
        self.assertIn("TASK [debug] ok", out.read_text(encoding="utf-8"))

    def test_plaintext_env_files_are_deleted(self):
        for name in ("envvars", "extravars", "passwords"):
            _write(self.pdd / "env" / name, f"TOKEN={SECRET}\n")
        _scrub_pdd(str(self.pdd), [SECRET])
        for name in ("envvars", "extravars", "passwords"):
            self.assertFalse((self.pdd / "env" / name).exists(), name)

    def test_every_secret_is_replaced_not_just_the_first(self):
        out = self.pdd / "artifacts" / "abc" / "stdout"
        _write(out, f"{SECRET} and second-secret and third-secret\n")
        _scrub_pdd(str(self.pdd), [SECRET, "second-secret", "third-secret"])
        text = out.read_text(encoding="utf-8")
        self.assertNotIn(SECRET, text)
        self.assertNotIn("second-secret", text)
        self.assertNotIn("third-secret", text)

    def test_a_broken_tree_does_not_raise(self):
        """It runs in a `finally`: an exception here would replace the real step result."""
        from unittest import mock

        from clearflight import backend_ansible

        with mock.patch.object(backend_ansible, "_scrub_pdd_inner",
                               side_effect=RuntimeError("boom")):
            with self.assertLogs("clearflight.backend_ansible", level="WARNING") as logs:
                _scrub_pdd(str(self.pdd), [SECRET])
        self.assertTrue(any("scrub" in line for line in logs.output), logs.output)

    def test_missing_directory_is_a_no_op(self):
        _scrub_pdd(str(self.pdd / "nope"), [SECRET])


if __name__ == "__main__":
    unittest.main()
