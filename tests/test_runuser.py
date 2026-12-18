"""Privilege drop specifics: create clearflight-runner automatically, force the privilege drop, and
forbid root and sudo escalation.

Requires root + useradd; environments that are non-root / lack useradd skip automatically (a
minimal CI environment is unaffected). This file builds its own Settings object instead of
using the _harness global settings (where the privilege drop is disabled).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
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
        # These cases pin the legacy single-run-user behaviour; per-application UID
        # isolation has its own file (test_app_uid_isolation.py).
        app_uid_isolation=False,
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


class _JenkinsStub(BaseHTTPRequestHandler):
    """Just enough of Jenkins for clearflight_jenkins_executor to finish a build."""

    def log_message(self, *args):
        pass

    def _send(self, body, status=200, content_type="application/json", headers=None):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path.startswith("/crumbIssuer/api/json"):
            return self._send(json.dumps({"crumb": "abc123", "crumbRequestField": "Jenkins-Crumb"}),
                              headers={"Set-Cookie": "JSESSIONID=xyz; Path=/"})
        if path.startswith("/queue/item/"):
            return self._send(json.dumps({"executable": {"number": 42, "url": "http://jk/build/42"}}))
        if path.endswith("/consoleText"):
            return self._send("started\nFinished: SUCCESS\n", content_type="text/plain")
        if "/job/" in path and path.endswith("/api/json"):
            return self._send(json.dumps({"building": False, "result": "SUCCESS", "duration": 12,
                                          "timestamp": 1700000000000, "url": "http://jk/build/42"}))
        return self._send(json.dumps({"message": "not found"}), status=404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self._send("{}", status=201, headers={"Location": "/queue/item/7/"})


def _jenkins_stub() -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _JenkinsStub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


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

    def test_rerun_hands_a_legacy_workspace_to_the_runner(self):
        """A rerun reuses the previous attempt's workspace. If that workspace is still owned
        by root (it predates the privilege drop, or the run user changed), the first write
        from a demoted step fails with Permission denied -- the exact failure seen when the
        jenkins module tried to create `<workspace>/jenkins`. Rerun must hand the tree over."""
        s = _settings(RUN_USER)
        uid, gid = ensure_run_user(s)
        self.assertIsNotNone(uid)
        tmp = Path(s.data_dir).parent
        self.addCleanup(shutil.rmtree, str(tmp), True)
        # The demo tree under /tmp is created 0700 by mkdtemp; the runner needs to traverse it
        # (the same shape install.sh produces for /var/lib/clearflight).
        os.chown(tmp, 0, gid)
        os.chmod(tmp, 0o750)
        repos = _local_repos(s)
        wf = load_workflow_dict({
            "name": "rerun-workspace", "trigger": "auto",
            "stages": [{"name": "s1", "steps": [{
                "name": "write",
                "module": "shell",
                "args": {
                    "cmd": "mkdir -p \"$CLEARFLIGHT_WORKSPACE/jenkins\" && "
                           "echo ok > \"$CLEARFLIGHT_WORKSPACE/jenkins/out.txt\" && id -un",
                },
            }]}],
        })
        engine = Engine(backend="local", settings=s, repos=repos)
        try:
            run = engine.run_sync(wf)
            step = _step(repos, run["id"], "write")
            self.assertEqual(step["status"], "success", step.get("message"))
            self.assertEqual((step.get("stdout") or "").strip(), RUN_USER)

            workspace = Path(s.workspace_dir(run["id"]))
            # Simulate a workspace created before the privilege drop: everything root-owned.
            for path in [workspace, *workspace.rglob("*")]:
                os.chown(path, 0, 0)

            first_finished = step.get("finished_at")
            self.assertTrue(engine.submit_rerun(wf, run["id"], "s1", "write"))
            deadline = time.time() + 20
            while time.time() < deadline:
                row = _step(repos, run["id"], "write") or {}
                if row.get("status") == "success" and row.get("finished_at") != first_finished:
                    break
                time.sleep(0.1)
            row = _step(repos, run["id"], "write") or {}
            self.assertEqual(row.get("status"), "success", row.get("message"))
            self.assertEqual((row.get("stdout") or "").strip(), RUN_USER)
            out = workspace / "jenkins" / "out.txt"
            self.assertTrue(out.is_file())
            self.assertEqual(out.stat().st_uid, uid)
        finally:
            engine.shutdown()

    def test_shallow_handover_fixes_a_root_owned_subdirectory(self):
        """The per-step safety net: only the root and direct children are scanned, but a
        mismatch in a child is handed over recursively. This is the path a resumed run (after
        a restart or an approval) takes -- it never calls _prepare or _rerun, so a leftover
        root-owned `jenkins/` would still fail the module's first `mkdir`."""
        s = _settings(RUN_USER)
        uid, gid = ensure_run_user(s)
        self.assertIsNotNone(uid)
        tmp = Path(s.data_dir).parent
        self.addCleanup(shutil.rmtree, str(tmp), True)
        os.chown(tmp, 0, gid)
        os.chmod(tmp, 0o750)
        repos = _local_repos(s)
        workspace = Path(s.workspace_dir("resume-probe"))
        workspace.mkdir(parents=True, exist_ok=True)
        os.chown(workspace, uid, gid)
        jenkins = workspace / "jenkins"
        jenkins.mkdir()
        stale = jenkins / "old" / "build.log"
        stale.parent.mkdir()
        stale.write_text("old", encoding="utf-8")
        for path in (jenkins, stale.parent, stale):
            os.chown(path, 0, 0)
        os.chmod(jenkins, 0o755)

        engine = Engine(backend="local", settings=s, repos=repos)
        try:
            engine._ensure_workspace(workspace, shallow=True)
            for path in (workspace, jenkins, stale.parent, stale):
                self.assertEqual(path.stat().st_uid, uid, str(path))
        finally:
            engine.shutdown()

    def test_runner_can_traverse_data_parents_created_under_umask_027(self):
        """Settings.ensure_dirs creates data/workspaces/runs under the service's umask. With
        `umask 027` those parents are 0750 root:root: the runner-owned workspace below cannot
        be entered, so `mkdir workspace/jenkins` fails with EACCES on that path even though the
        workspace itself is 0755 clearflight-runner. The engine must hand the parents to the
        runner's group (0750 root:run-gid) just like install.sh does for the data dir."""
        s = _settings(RUN_USER)
        uid, gid = ensure_run_user(s)
        self.assertIsNotNone(uid)
        tmp = Path(s.data_dir).parent
        self.addCleanup(shutil.rmtree, str(tmp), True)
        os.chown(tmp, 0, gid)
        os.chmod(tmp, 0o750)
        # Reproduce `umask 027` for the dirs ensure_dirs() just created.
        for d in (s.data_dir, s.logs_dir, s.runs_dir, s.workspaces_dir):
            os.chown(d, 0, 0)
            os.chmod(d, 0o750)
        repos = _local_repos(s)
        wf = load_workflow_dict({
            "name": "umask-workspace", "trigger": "auto",
            "stages": [{"name": "s1", "steps": [{
                "name": "write", "module": "shell",
                "args": {"cmd": "mkdir -p \"$CLEARFLIGHT_WORKSPACE/jenkins\" && "
                               "echo ok > \"$CLEARFLIGHT_WORKSPACE/jenkins/out.txt\" && id -un"},
            }]}],
        })
        engine = Engine(backend="local", settings=s, repos=repos)
        try:
            for d in (s.data_dir, s.logs_dir, s.runs_dir, s.workspaces_dir):
                self.assertEqual(d.stat().st_gid, gid, str(d))
            run = engine.run_sync(wf)
            step = _step(repos, run["id"], "write")
            self.assertEqual(step["status"], "success", step.get("message"))
            self.assertEqual((step.get("stdout") or "").strip(), RUN_USER)
        finally:
            engine.shutdown()

    def test_a_jenkins_step_writes_and_collects_artifacts_as_the_runner(self):
        """The Jenkins step under the deployment shape: module tree root:runner 750/640, the
        module runs as clearflight-runner, and it writes its console log + report into the
        runner-owned workspace. Also covers a rerun whose previous outputs are owned by root
        (from an attempt that ran before the privilege drop worked): overwriting them must not
        fail, and the step's `artifacts:` must collect the fresh files."""
        from clearflight import modules
        from clearflight.core.config import get_settings, set_settings

        s = _settings(RUN_USER)
        uid, gid = ensure_run_user(s)
        self.assertIsNotNone(uid)
        interp = _runner_python()
        tmp = Path(s.data_dir).parent
        self.addCleanup(shutil.rmtree, str(tmp), True)

        mod_dir = Path(s.module_dirs[0])
        mod = mod_dir / "clearflight_jenkins_executor.py"
        shutil.copyfile(ROOT / "modules" / "clearflight_jenkins_executor.py", mod)
        os.chown(mod, 0, gid)
        os.chmod(mod, 0o640)
        os.chown(mod_dir, 0, gid)
        os.chmod(mod_dir, 0o750)
        os.chown(tmp, 0, gid)
        os.chmod(tmp, 0o750)

        saved = get_settings()
        set_settings(s)
        self.addCleanup(set_settings, saved)
        modules.service(refresh=True)
        self.addCleanup(lambda: modules.service(refresh=True))

        srv = _jenkins_stub()
        self.addCleanup(srv.shutdown)
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        wf = load_workflow_dict({
            "name": "demote-jenkins", "trigger": "auto",
            "stages": [{"name": "ci", "steps": [{
                "name": "remote",
                "module": "clearflight_jenkins_executor",
                "args": {"url": base, "job": "platform/payments/service",
                         "user": "ci", "api_token": "tok-123",
                         "poll_interval": 1, "queue_timeout": 10, "build_timeout": 10},
                "artifacts": [{"name": "console", "path": "jenkins/*.log"},
                              {"name": "status", "path": "jenkins/*.json"}],
            }]}],
        })
        repos = _local_repos(s)
        with mock.patch.object(sys, "executable", interp):
            engine = Engine(backend="local", settings=s, repos=repos)
            try:
                run = engine.run_sync(wf)
                step = _step(repos, run["id"], "remote")
                self.assertEqual(step["status"], "success", step.get("message"))
                rows = repos.artifacts.list_by_run(run["id"])
                self.assertEqual({r["label"] for r in rows}, {"console", "status"})
                ws = Path(s.workspace_dir(run["id"]))
                log = ws / "jenkins" / "platform-payments-service-42.log"
                report = ws / "jenkins" / "platform-payments-service-42.json"
                for path in (log, report):
                    self.assertTrue(path.is_file(), path)
                    self.assertEqual(path.stat().st_uid, uid, str(path))

                # Previous outputs owned by root but inside a runner-owned directory: the
                # per-step shallow check leaves them; the module's atomic replace must still
                # succeed on rerun.
                for path in (log, report):
                    os.chown(path, 0, 0)
                    os.chmod(path, 0o644)
                first_finished = step.get("finished_at")
                self.assertTrue(engine.submit_rerun(wf, run["id"], "ci", "remote"))
                deadline = time.time() + 20
                while time.time() < deadline:
                    row = _step(repos, run["id"], "remote") or {}
                    if (row.get("status") == "success"
                            and row.get("finished_at") != first_finished):
                        break
                    time.sleep(0.1)
                row = _step(repos, run["id"], "remote") or {}
                self.assertEqual(row["status"], "success", row.get("message"))
                self.assertEqual(log.stat().st_uid, uid)
                self.assertEqual(report.stat().st_uid, uid)
                # Artifacts are collected just after the step row turns success; wait for the
                # rows instead of racing the collector.
                labels = set()
                deadline = time.time() + 10
                while time.time() < deadline:
                    labels = {r["label"] for r in repos.artifacts.list_by_run(run["id"])}
                    if labels == {"console", "status"}:
                        break
                    time.sleep(0.05)
                self.assertEqual(labels, {"console", "status"})
            finally:
                engine.shutdown()

    def test_a_python_script_step_runs_end_to_end_as_the_runner(self):
        """The deployment shape for a script step: the module tree is root:runner 750/640, the
        module runs as clearflight-runner, and the checkout and the user script run inside a
        runner-owned workspace.

        The in-process script tests run as root with `_harness` (privilege drop off), and the
        module probe above bypasses discovery and the workspace. This case connects them.
        """
        s = _settings(RUN_USER)
        s.py_script_allowed_hosts = "file"
        uid, gid = ensure_run_user(s)
        self.assertIsNotNone(uid)
        interp = _runner_python()
        tmp = Path(s.data_dir).parent
        self.addCleanup(shutil.rmtree, str(tmp), True)

        # The module tree in the shape install.sh produces.
        mod_dir = Path(s.module_dirs[0])
        mod = mod_dir / "clearflight_python_script.py"
        shutil.copyfile(ROOT / "modules" / "clearflight_python_script.py", mod)
        os.chown(mod, 0, gid)
        os.chmod(mod, 0o640)
        os.chown(mod_dir, 0, gid)
        os.chmod(mod_dir, 0o750)
        os.chown(tmp, 0, gid)
        os.chmod(tmp, 0o750)

        # A local repository the runner can fetch from, holding one script that reports its uid.
        repo = tmp / "script-repo"
        (repo / "scripts").mkdir(parents=True)
        (repo / "scripts" / "whoami.py").write_text(
            "import os\nprint('uid=%d' % os.getuid())\n", encoding="utf-8")
        for cmd in (["git", "init", "-q", "-b", "main"],
                    ["git", "config", "user.email", "t@example.com"],
                    ["git", "config", "user.name", "t"],
                    ["git", "add", "-A"],
                    ["git", "commit", "-qm", "one"]):
            subprocess.run(cmd, cwd=repo, check=True, capture_output=True)
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True,
                             capture_output=True, text=True).stdout.strip()
        for dirpath, dirnames, filenames in os.walk(repo):
            os.chown(dirpath, uid, gid)
            for name in [*dirnames, *filenames]:
                os.chown(os.path.join(dirpath, name), uid, gid)
        s.py_script_repo = f"file://{repo}"

        from clearflight.core.config import get_settings, set_settings
        saved = get_settings()
        set_settings(s)
        self.addCleanup(set_settings, saved)

        wf = load_workflow_dict({
            "name": "demote-py-script", "trigger": "auto",
            "stages": [{"name": "s1", "steps": [{
                "name": "script",
                "module": "clearflight_python_script",
                "args": {
                    "ref": sha,
                    "script": "scripts/whoami.py",
                    # The test host's unprivileged account has no CAP_SYS_ADMIN and cannot
                    # create unprivileged user namespaces, so the mount namespace cannot be
                    # built here; the namespace itself is exercised by test_python_script.py.
                    "protect_system": False,
                },
            }]}],
        })
        repos = _local_repos(s)
        # install.sh gives the service a venv the runner can execute; the test process runs on
        # a pyenv under /root, which it cannot. Point the service interpreter at one it can.
        with mock.patch.object(sys, "executable", interp):
            engine = Engine(backend="local", settings=s, repos=repos)
            try:
                run = engine.run_sync(wf)
            finally:
                engine.shutdown()

        step = _step(repos, run["id"], "script")
        self.assertEqual(run["status"], "success", run.get("message"))
        self.assertEqual(step["status"], "success", step.get("message"))
        data = step.get("result") or {}
        self.assertIn("uid=%d" % uid, data.get("stdout") or "")
        self.assertTrue(any("protect_system is false" in w
                            for w in data.get("security_warnings") or []),
                        data.get("security_warnings"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
