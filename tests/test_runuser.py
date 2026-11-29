"""Privilege drop specifics: create clearflight-runner automatically, force the privilege drop, and
forbid root and sudo escalation.

Requires root + useradd; environments that are non-root / lack useradd skip automatically (a
minimal CI environment is unaffected). This file builds its own Settings object instead of
using the _harness global settings (where the privilege drop is disabled).
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _pg import create_database  # noqa: E402

from clearflight.core.config import Settings  # noqa: E402
from clearflight.core.db import ConnectionPool, migrate  # noqa: E402
from clearflight.core.runuser import ensure_run_user  # noqa: E402
from clearflight.engine import Engine  # noqa: E402
from clearflight.repositories import Repositories  # noqa: E402
from clearflight.schema import load_workflow_dict  # noqa: E402

RUN_USER = "clearflight-runner"

ROOT_AND_USERADD = os.geteuid() == 0 and shutil.which("useradd") is not None


def _settings(run_user: str, backend: str = "local") -> Settings:
    tmp = Path(tempfile.mkdtemp(prefix="clearflight-demote-"))
    s = Settings(
        data_dir=tmp / "var",
        workflow_dirs=[tmp / "wf"],
        module_dirs=[tmp / "mod"],
        log_dir=tmp / "logs",
        demote=True,  # overrides CLEARFLIGHT_DEMOTE=false from _harness
        run_user=run_user,
        configure_sudo=False,  # sudo escalation forbidden by default
        backend=backend,
        cleanup_enabled=False,
    )
    s.ensure_dirs()
    for d in (tmp / "wf", tmp / "comp", tmp / "mod"):
        d.mkdir(parents=True, exist_ok=True)
    return s


def _step(repos, run_id: str, name: str):
    for r in repos.steps.list_by_run(run_id):
        if r["name"] == name:
            return r
    return None


def _local_repos(s: Settings) -> Repositories:
    """Local repositories that leave the global singleton alone (so _harness REPOS is not
    polluted)."""
    pool = ConnectionPool(create_database(), pool_size=2)
    migrate(pool, s)
    return Repositories(pool)


@unittest.skipUnless(ROOT_AND_USERADD, "requires root + useradd to run privilege drop tests")
class TestRunUser(unittest.TestCase):
    def test_ensure_run_user_idempotent(self):
        s = _settings(RUN_USER)
        uid, gid = ensure_run_user(s)
        self.assertIsNotNone(uid)
        self.assertIsNotNone(gid)
        # Idempotent: a second call returns the same uid/gid, without errors or duplicates
        uid2, gid2 = ensure_run_user(s)
        self.assertEqual(uid, uid2)
        self.assertEqual(gid, gid2)

    def test_root_user_forced_to_runner(self):
        """Root is forbidden: CLEARFLIGHT_RUN_USER=root is forced back to clearflight-runner."""
        s = _settings("root")
        self.assertTrue(s.demote_enabled)
        self.assertEqual(s.effective_run_user, "clearflight-runner")
        uid, _ = ensure_run_user(s)
        self.assertIsNotNone(uid)

    def test_step_runs_as_runner_and_sudo_blocked(self):
        s = _settings(RUN_USER)
        ensure_run_user(s)
        repos = _local_repos(s)
        wf = load_workflow_dict({
            "name": "demote-probe", "trigger": "auto",
            "stages": [{"name": "s1", "steps": [
                {"name": "who", "module": "shell", "args": {"cmd": "whoami"}},
                {"name": "uid", "module": "shell", "args": {"cmd": "id -u"}},
                {"name": "sudo-up", "module": "shell", "args": {"cmd": "sudo whoami"}},
            ]}],
        })
        engine = Engine(backend="local", settings=s, repos=repos)
        run = engine.run_sync(wf)

        who = _step(repos, run["id"], "who")
        uid = _step(repos, run["id"], "uid")
        sudo_up = _step(repos, run["id"], "sudo-up")
        # Privilege drop: runs as a non-root identity
        self.assertEqual((who.get("stdout") or "").strip(), RUN_USER)
        self.assertNotEqual((uid.get("stdout") or "").strip(), "0")
        # sudo forbidden: the step is rejected with a "not allowed" error
        self.assertEqual(sudo_up["status"], "failed")
        self.assertIn("not allowed", sudo_up["message"] or "")
        engine.shutdown()


if __name__ == "__main__":
    unittest.main(verbosity=2)
