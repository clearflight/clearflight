"""An artifact that carries a credential value is refused, not copied.

The rule exists because artifacts are the one channel `redact` does not cover: the file is
copied byte for byte and downloaded as-is. A step whose declared artifact contains a
registered secret therefore fails, with the file named in the message, and no row is written.

What is deliberately **not** scanned: files above `SCAN_LIMIT`, binary files, and values
shorter than `SCAN_MIN_LEN` (a 4-digit PIN would match ports and years in honest files).
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, write_workflow  # noqa: E402

from clearflight import artifacts as artifacts_mod  # noqa: E402
from clearflight.engine import Engine  # noqa: E402
from clearflight.logstore import read_all  # noqa: E402
from clearflight.schema import load_workflow_file  # noqa: E402

SECRET = "SuperSecret-P@ssw0rd-2026"

STEP_LEVEL = f"""
name: secret-artifact
stages:
  - name: build
    steps:
      - name: leak
        module: shell
        args:
          cmd: 'printf "%s\\n" "{SECRET}" > out.txt'
        artifacts:
          - out.txt
"""

STAGE_LEVEL = f"""
name: secret-artifact-stage
stages:
  - name: build
    artifacts:
      - out.txt
    steps:
      - name: leak
        module: shell
        args:
          cmd: 'printf "%s\\n" "{SECRET}" > out.txt'
"""

CLEAN = """
name: clean-artifact
stages:
  - name: build
    steps:
      - name: build
        module: shell
        args:
          cmd: 'printf "%s\\n" "hello" > out.txt'
        artifacts:
          - out.txt
"""

BINARY = f"""
name: binary-artifact
stages:
  - name: build
    steps:
      - name: build
        module: shell
        args:
          cmd: "printf '\\\\000' > a.bin && printf '%s' '{SECRET}' >> a.bin"
        artifacts:
          - a.bin
"""

SHORT = """
name: short-value
stages:
  - name: build
    steps:
      - name: build
        module: shell
        args:
          cmd: 'printf "pin=1234\\n" > out.txt'
        artifacts:
          - out.txt
"""


class _Case(unittest.TestCase):
    def setUp(self):
        self.engine = Engine(backend="local", settings=SETTINGS, repos=repos())
        self._runs = []

    def tearDown(self):
        for rid in self._runs:
            try:
                self.engine.repos.runs.delete(rid)
            except Exception:  # noqa: BLE001 - cleanup must not mask a failure
                pass
        self.engine.shutdown()

    def _run(self, text, name="", values=(SECRET,)):
        wf = load_workflow_file(write_workflow(text, name=name))
        with mock.patch.object(artifacts_mod.redact, "values_of", return_value=list(values)):
            run = self.engine.run_sync(wf)
        self._runs.append(run["id"])
        return run

    def _logs(self, rid):
        return " ".join((r.get("message") or "") for r in read_all(rid))


class TestSecretArtifact(_Case):
    def test_step_artifact_with_a_credential_fails_the_step(self):
        run = self._run(STEP_LEVEL, name="secret-step")
        self.assertEqual(run["status"], "failed", run.get("message"))
        self.assertEqual(repos().artifacts.list_by_run(run["id"]), [])
        logs = self._logs(run["id"])
        self.assertIn("artifact content contains a credential value", logs)
        self.assertIn("out.txt", logs)

    def test_nothing_is_left_on_disk(self):
        """Refusal happens before the copy: no orphan file under the artifacts dir."""
        run = self._run(STEP_LEVEL, name="secret-nofile")
        root = Path(SETTINGS.artifacts_dir(run["id"]))
        files = [p for p in root.rglob("*") if p.is_file()] if root.exists() else []
        self.assertEqual(files, [])

    def test_clean_artifact_is_collected(self):
        run = self._run(CLEAN, name="clean")
        self.assertEqual(run["status"], "success", run.get("message"))
        self.assertEqual(len(repos().artifacts.list_by_run(run["id"])), 1)

    def test_binary_artifact_is_not_scanned(self):
        run = self._run(BINARY, name="binary")
        self.assertEqual(run["status"], "success", run.get("message"))
        self.assertEqual(len(repos().artifacts.list_by_run(run["id"])), 1)

    def test_short_values_are_not_matched(self):
        run = self._run(SHORT, name="short", values=("1234",))
        self.assertEqual(run["status"], "success", run.get("message"))
        self.assertEqual(len(repos().artifacts.list_by_run(run["id"])), 1)

    def test_stage_level_artifact_is_refused_without_flipping_the_stage(self):
        run = self._run(STAGE_LEVEL, name="secret-stage")
        self.assertEqual(run["status"], "success", run.get("message"))
        self.assertEqual(repos().artifacts.list_by_run(run["id"]), [])
        self.assertIn("artifact content contains a credential value", self._logs(run["id"]))


if __name__ == "__main__":
    unittest.main()
