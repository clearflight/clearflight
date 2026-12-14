"""Privilege drop specifics: create clearflight-runner automatically, force the privilege drop, and
forbid root and sudo escalation.

Requires root + useradd; environments that are non-root / lack useradd skip automatically (a
minimal CI environment is unaffected). This file builds its own Settings object instead of
using the _harness global settings (where the privilege drop is disabled).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _pg import create_database  # noqa: E402

from clearflight import backend_local  # noqa: E402
from clearflight.backend_local import ExecContext  # noqa: E402
from clearflight.core.config import Settings  # noqa: E402
from clearflight.core.db import ConnectionPool, migrate  # noqa: E402
from clearflight.core.runuser import ensure_run_user  # noqa: E402
from clearflight.engine import Engine  # noqa: E402
from clearflight.repositories import Repositories  # noqa: E402
from clearflight.schema import load_workflow_dict  # noqa: E402

RUN_USER = "clearflight-runner"

ROOT_AND_USERADD = (os.geteuid() == 0 and shutil.which("useradd") is not None
                    and shutil.which("runuser") is not None)

#: Minimal module in the ansible protocol (args on stdin, one JSON object on stdout). It reports
#: the identity it runs under, which is the whole point of the case below.
_UID_MODULE = '''\
import json
import os
import sys

raw = sys.stdin.read()
args = json.loads(raw).get("ANSIBLE_MODULE_ARGS", {}) if raw.strip() else {}
print(json.dumps({"changed": False,
                  "msg": "uid=%d" % os.getuid(),
                  "gid": os.getgid(),
                  "args": args}))
'''


def _runner_python() -> str:
    """A Python 3.7+ the run user can actually execute, or skip.

    The test process itself may live under /root (a pyenv install), which the run user cannot
    traverse -- and that is exactly why the deployment needs its own check. Probing here keeps
    the case honest: it runs the same binary the step would, as the same user.
    """
    for candidate in (sys.executable, "/usr/bin/python3", "/usr/local/bin/python3"):
        if not os.path.exists(candidate):
            continue
        probe = subprocess.run(
            ["runuser", "-u", RUN_USER, "--", candidate, "-c",
             "import sys; raise SystemExit(0 if sys.version_info >= (3, 7) else 1)"],
            capture_output=True, timeout=30)
        if probe.returncode == 0:
            return candidate
    raise unittest.SkipTest("no Python >= 3.7 that %s can execute on this host" % RUN_USER)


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

    def test_a_python_module_runs_as_the_runner(self):
        """The combination the deployment actually uses: a python module, started by the
        demoted user, from a tree only root and that user can reach.

        Neither existing layer covers it: `_harness` disables the privilege drop for the whole
        suite, and the jenkins module tests import the module in-process. Both production
        failures lived in this gap -- a shebang naming python 3.6, and a `.venv/bin/python` the
        runner could not reach.
        """
        s = _settings(RUN_USER)
        uid, gid = ensure_run_user(s)
        self.assertIsNotNone(uid)
        interp = _runner_python()
        tmp = Path(s.data_dir).parent
        self.addCleanup(shutil.rmtree, str(tmp), True)
        mod_dir = Path(s.module_dirs[0])
        mod = mod_dir / "cf_demote_probe.py"
        mod.write_text(_UID_MODULE, encoding="utf-8")

        # The shape install.sh produces: root owns the tree, the run user reads and traverses it.
        os.chown(mod, 0, gid)
        os.chmod(mod, 0o640)
        os.chown(mod_dir, 0, gid)
        os.chmod(mod_dir, 0o750)
        os.chown(tmp, 0, gid)
        os.chmod(tmp, 0o750)
        ws = tmp / "ws"
        ws.mkdir(exist_ok=True)
        os.chown(ws, uid, gid)
        os.chmod(ws, 0o700)

        ctx = ExecContext(run_id="demote-module", workspace=str(ws), timeout=60,
                          run_user=RUN_USER, run_group=RUN_USER)
        res = backend_local._run_module_file(str(mod), {"probe": 1}, ctx, interpreter=interp)

        self.assertFalse(res.failed, res.msg)
        self.assertEqual(res.rc, 0)
        # The module really ran -- as the runner, not as the root test process
        self.assertEqual(res.msg, "uid=%d" % uid)
        self.assertEqual(res.data.get("gid"), gid)
        self.assertEqual(res.data.get("args"), {"probe": 1})


if __name__ == "__main__":
    unittest.main(verbosity=2)
