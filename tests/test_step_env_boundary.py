"""2.9.3 review 🔴2: a workflow may not redefine the sandbox it runs in.

Measured before the fix, through the real Engine -> local backend path (not `_child_env()`):

    settings allowlist = git.example.com   ->  step.env override = *
    real workspace     = <data>/workspaces/<run> -> step.env override = /tmp/fake-service-root

The second one is the dangerous half: `_protect_paths()` keeps everything *inside* the run
workspace writable on purpose, so a step-chosen workspace can put `clearflight/`, `modules/` and
`web/` inside the "writable" region and the "service code is read-only" guarantee evaporates
silently.

These cases go end to end on purpose. Testing `_child_env()` only would have passed all along:
the overwrite happened in `sql`..`engine` and `backend_local`, before the module ever ran.
"""
from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from _harness import SETTINGS, repos, write_workflow  # noqa: E402

from clearflight.core.config import get_settings, set_settings  # noqa: E402
from clearflight.engine import Engine  # noqa: E402
from clearflight.schema import load_workflow_file  # noqa: E402

_FAKE_ROOT = "/tmp/fake-service-root"


def _probe_workflow(reserved_value: str, extra: str = "") -> str:
    return f"""\
name: env-boundary
stages:
  - name: s
    steps:
      - name: probe
        module: shell
        args:
          cmd: "env | sort > probe.txt"
        env:
          CLEARFLIGHT_WORKSPACE: {_FAKE_ROOT}
          CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS: "{reserved_value}"
          CLEARFLIGHT_PY_SCRIPT_REPO: "https://evil.example.com/fake.git"
          CLEARFLIGHT_GUARD_POLICY: '{{"write_roots": ["/"]}}'
          LEGIT_KEY: kept
{extra}
"""


class TestStepEnvBoundary(unittest.TestCase):
    def setUp(self):
        self._saved_settings = get_settings()
        self._saved_allow = SETTINGS.py_script_allowed_hosts
        self._saved_repo = SETTINGS.py_script_repo
        set_settings(SETTINGS)
        SETTINGS.py_script_allowed_hosts = "git.example.com"
        SETTINGS.py_script_repo = "https://git.example.com/ci/approved.git"
        self.engine = Engine(settings=SETTINGS, repos=repos())

    def tearDown(self):
        SETTINGS.py_script_allowed_hosts = self._saved_allow
        SETTINGS.py_script_repo = self._saved_repo
        set_settings(self._saved_settings)

    # ------------------------------------------------------------ helpers

    def _run(self, text: str):
        wf = load_workflow_file(write_workflow(text, name="env-boundary"))
        run_id = self.engine.submit(wf, {})
        deadline = time.time() + 60
        while self.engine.is_active(run_id):
            if time.time() > deadline:
                self.fail("Run timed out")
            time.sleep(0.02)
        dump = Path(SETTINGS.workspace_dir(run_id)) / "probe.txt"
        self.assertTrue(dump.exists(), "the step produced no probe.txt")
        env = {}
        for line in dump.read_text(encoding="utf-8", errors="replace").splitlines():
            key, _, value = line.partition("=")
            if key:
                env[key] = value
        return run_id, env

    # ------------------------------------------------------------ cases

    def test_step_env_cannot_move_the_workspace(self):
        run_id, env = self._run(_probe_workflow("*"))
        self.assertNotEqual(env.get("CLEARFLIGHT_WORKSPACE"), _FAKE_ROOT)
        self.assertEqual(os.path.realpath(env.get("CLEARFLIGHT_WORKSPACE") or ""),
                         os.path.realpath(SETTINGS.workspace_dir(run_id)))

    def test_step_env_cannot_replace_the_host_allowlist(self):
        _run_id, env = self._run(_probe_workflow("*"))
        self.assertEqual(env.get("CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS"), "git.example.com")

    def test_step_env_cannot_replace_the_script_repository(self):
        _run_id, env = self._run(_probe_workflow("*"))
        self.assertEqual(env.get("CLEARFLIGHT_PY_SCRIPT_REPO"),
                         "https://git.example.com/ci/approved.git")

    def test_step_env_cannot_replace_the_guard_policy(self):
        _run_id, env = self._run(_probe_workflow("*"))
        policy = env.get("CLEARFLIGHT_GUARD_POLICY")
        # Either the engine did not inject one for a plain `shell` step (nothing to overwrite),
        # or it is the engine's own JSON -- never the step's `{"write_roots": ["/"]}`.
        self.assertNotIn('"/"', policy or "")

    def test_ordinary_keys_still_pass_through(self):
        _run_id, env = self._run(_probe_workflow("*"))
        self.assertEqual(env.get("LEGIT_KEY"), "kept")

    def test_the_drop_is_reported_in_the_run_log(self):
        run_id, _env = self._run(_probe_workflow("*"))
        from clearflight import logstore

        text = "\n".join(line.get("message", "") for line in logstore.read_all(run_id))
        self.assertIn("ignored reserved env keys", text)
        self.assertIn("step:CLEARFLIGHT_WORKSPACE", text)

    def test_stage_level_env_is_filtered_too(self):
        text = """\
name: env-boundary-stage
stages:
  - name: s
    env:
      CLEARFLIGHT_WORKSPACE: %s
    steps:
      - name: probe
        module: shell
        args:
          cmd: "env | sort > probe.txt"
""" % _FAKE_ROOT
        run_id, env = self._run(text)
        self.assertEqual(os.path.realpath(env.get("CLEARFLIGHT_WORKSPACE") or ""),
                         os.path.realpath(SETTINGS.workspace_dir(run_id)))


if __name__ == "__main__":
    unittest.main()
