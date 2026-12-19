"""Per-application execution UID: allocation, account materialization and cross-app isolation.

Requires root + useradd (same gate as test_runuser.py). The suite harness disables privilege
drop globally; this file builds its own Settings with `demote=True` and `app_uid_isolation=True`.
"""
from __future__ import annotations

import os
import pwd
import grp
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _pg import create_database  # noqa: E402

from clearflight.core.config import Settings  # noqa: E402
from clearflight.core.db import ConnectionPool, migrate  # noqa: E402
from clearflight.core import runuser  # noqa: E402
from clearflight.engine import Engine  # noqa: E402
from clearflight.repositories import Repositories  # noqa: E402
from clearflight.schema import load_workflow_dict  # noqa: E402

RUN_USER = "clearflight-runner"
ROOT_AND_USERADD = (os.geteuid() == 0 and shutil.which("useradd") is not None
                    and shutil.which("groupadd") is not None)


def _settings(*, isolation: bool = True, tmp: Path | None = None) -> Settings:
    tmp = tmp or Path(tempfile.mkdtemp(prefix="clearflight-appuid-"))
    s = Settings(
        data_dir=tmp / "var",
        workflow_dirs=[tmp / "wf"],
        module_dirs=[tmp / "mod"],
        log_dir=tmp / "logs",
        demote=True,
        run_user=RUN_USER,
        app_uid_isolation=isolation,
        # The test sandbox runs inside a user namespace that maps only 0-65535; the
        # production default is 2,000,000-2,999,999. Keep the same logic, smaller numbers.
        app_uid_min=50000,
        app_uid_max=59999,
        configure_sudo=False,
        backend="local",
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


class TestUidAllocation(unittest.TestCase):
    """The mapping is database state: creation allocates from the reserved range, legacy rows
    are backfilled on demand, and a racing ensure never hands out two different values."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="clearflight-uidalloc-"))
        self.settings = Settings(
            data_dir=self.tmp / "var", workflow_dirs=[self.tmp / "wf"],
            log_dir=self.tmp / "logs", cleanup_enabled=False,
            app_uid_min=50000, app_uid_max=59999)
        self.settings.ensure_dirs()
        self.settings.db_url = create_database("cf_uid")
        self.pool = ConnectionPool(self.settings.db_url, pool_size=4)
        migrate(self.pool, self.settings)
        self.repos = Repositories(self.pool)

    def tearDown(self):
        self.pool.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_create_allocates_unique_uids_in_reserved_range(self):
        uids = []
        for i in range(5):
            app_id = f"81000{i}"
            self.repos.applications.create(app_id, f"app-{i}")
            row = self.repos.applications.get(app_id)
            self.assertIsNotNone(row["runner_uid"])
            uids.append(int(row["runner_uid"]))
        self.assertEqual(len(set(uids)), len(uids))
        for uid in uids:
            self.assertGreaterEqual(uid, 50000)
            self.assertLessEqual(uid, 59999)

    def test_legacy_null_row_is_backfilled_once(self):
        with self.pool.transaction() as conn:
            conn.execute(
                "INSERT INTO applications(id, name, created_at) VALUES(%s,%s,%s)",
                ("820001", "legacy", "2026-01-01T00:00:00+00:00"))
        self.assertIsNone(self.repos.applications.get("820001")["runner_uid"])
        first = self.repos.applications.ensure_runner_uid("820001")
        self.assertGreaterEqual(first, 50000)
        self.assertEqual(self.repos.applications.ensure_runner_uid("820001"), first)
        self.assertEqual(int(self.repos.applications.get("820001")["runner_uid"]), first)


@unittest.skipUnless(ROOT_AND_USERADD, "requires root + useradd to run app UID tests")
class TestAppUidIsolation(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="clearflight-appuid-"))
        self.settings = _settings(isolation=True, tmp=self.tmp)
        self.settings.db_url = create_database("cf_appuid")
        runuser.ensure_run_user(self.settings)
        _name, self.runtime_gid = runuser.runtime_group(self.settings)
        # mkdtemp is 0700 root:root; every per-app account reaches the data dir through the
        # shared runtime group, exactly like /var/lib/clearflight after install.sh.
        os.chown(self.tmp, 0, self.runtime_gid)
        os.chmod(self.tmp, 0o750)
        self.pool = ConnectionPool(self.settings.db_url, pool_size=4)
        migrate(self.pool, self.settings)
        self.repos = Repositories(self.pool)
        self.apps: list[tuple[str, int]] = []
        self.engine: Engine | None = None

    def tearDown(self):
        if self.engine is not None:
            try:
                self.engine.shutdown()
            except Exception:
                pass
        for app_id, uid in self.apps:
            runuser.remove_app_user(app_id, uid, self.settings)
        self.pool.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_app(self, app_id: str, name: str) -> int:
        self.repos.applications.create(app_id, name)
        uid = int(self.repos.applications.get(app_id)["runner_uid"])
        self.apps.append((app_id, uid))
        return uid

    def test_account_is_confined_to_its_own_group_and_runtime_group(self):
        uid = self._make_app("830001", "confined")
        name, got_uid, gid = runuser.ensure_app_user("830001", uid, self.settings)
        self.assertEqual(name, "cf-830001")
        self.assertEqual(got_uid, uid)
        self.assertEqual(gid, uid)
        pw = pwd.getpwnam(name)
        self.assertEqual(pw.pw_uid, uid)
        self.assertEqual(pw.pw_gid, uid)
        # Idempotent
        self.assertEqual(runuser.ensure_app_user("830001", uid, self.settings), (name, uid, uid))
        groups = {gr.gr_name for gr in grp.getgrall() if name in gr.gr_mem}
        self.assertEqual(groups, {RUN_USER})
        self.assertNotIn("docker", groups)
        # home is private
        home = self.settings.data_dir / "app-home" / name
        self.assertTrue(home.is_dir())
        self.assertEqual(home.stat().st_uid, uid)
        self.assertEqual(home.stat().st_mode & 0o777, 0o700)

    def test_ensure_app_user_rejects_wrong_uid_for_existing_account(self):
        uid = self._make_app("830002", "mismatch")
        runuser.ensure_app_user("830002", uid, self.settings)
        with self.assertRaises(RuntimeError):
            runuser.ensure_app_user("830002", uid + 1, self.settings)

    def test_two_applications_run_as_different_uids_and_cannot_read_each_other(self):
        uid_a = self._make_app("840001", "tenant-a")
        uid_b = self._make_app("840002", "tenant-b")
        self.assertNotEqual(uid_a, uid_b)

        wf_a = load_workflow_dict({
            "name": "app-a-write", "trigger": "auto",
            "stages": [{"name": "s1", "steps": [{
                "name": "write",
                "module": "shell",
                "args": {"cmd": "umask 077; echo app-a-secret > \"$CLEARFLIGHT_WORKSPACE/secret.txt\"; "
                               "id -u; id -G"},
                "artifacts": [{"name": "secret", "path": "secret.txt"}],
            }]}],
        })
        wf_b = load_workflow_dict({
            "name": "app-b-probe", "trigger": "auto",
            "stages": [{"name": "s1", "steps": [{
                "name": "probe",
                "module": "shell",
                "args": {"cmd": "id -u; id -G"},
            }]}],
        })
        self.engine = Engine(backend="local", settings=self.settings, repos=self.repos)
        run_a = self.engine.run_sync(wf_a, application_id="840001")
        step_a = _step(self.repos, run_a["id"], "write")
        self.assertEqual(step_a["status"], "success", step_a.get("message"))
        lines_a = (step_a.get("stdout") or "").split()
        self.assertIn(str(uid_a), lines_a)

        ws_a = Path(self.settings.workspace_dir(run_a["id"]))
        secret = ws_a / "secret.txt"
        self.assertTrue(secret.is_file())
        self.assertEqual(secret.stat().st_uid, uid_a)

        # artifact copies are owned by A and owner-only, and the script-context directory is
        # private to A as well
        rows = []
        deadline = time.time() + 10
        while time.time() < deadline:
            rows = self.repos.artifacts.list_by_run(run_a["id"])
            if rows:
                break
            time.sleep(0.05)
        self.assertTrue(rows, "artifact was not collected")
        artifact = Path(self.settings.artifacts_dir(run_a["id"])) / rows[0]["rel_path"]
        self.assertEqual(artifact.stat().st_uid, uid_a)
        self.assertEqual(artifact.stat().st_mode & 0o777, 0o600)
        self.assertEqual(Path(self.settings.artifacts_dir(run_a["id"])).stat().st_mode & 0o777,
                         0o700)

        ctx_root = Path(self.settings.run_dir(run_a["id"])) / "script-context"
        if ctx_root.exists():
            self.assertEqual(ctx_root.stat().st_mode & 0o777, 0o700)

        # B tries to read A's workspace, artifact and context (all paths are known to B here)
        probe_cmd = (
            f"if cat '{secret}' >/dev/null 2>&1; then echo LEAK-WS; else echo DENIED-WS; fi; "
            f"if cat '{artifact}' >/dev/null 2>&1; then echo LEAK-ART; else echo DENIED-ART; fi; "
            f"if ls '{ctx_root}' >/dev/null 2>&1; then echo LEAK-CTX; else echo DENIED-CTX; fi; "
            "id -u; id -G"
        )
        wf_b.stages[0].steps[0].args["cmd"] = probe_cmd
        run_b = self.engine.run_sync(wf_b, application_id="840002")
        step_b = _step(self.repos, run_b["id"], "probe")
        self.assertEqual(step_b["status"], "success", step_b.get("message"))
        out = (step_b.get("stdout") or "").strip().splitlines()
        self.assertEqual(out[:3], ["DENIED-WS", "DENIED-ART", "DENIED-CTX"])
        self.assertEqual(out[3], str(uid_b))
        groups_b = {int(x) for x in out[4].split()}
        self.assertIn(uid_b, groups_b)
        self.assertIn(self.runtime_gid, groups_b)
        self.assertNotIn(uid_a, groups_b)
        ws_b = Path(self.settings.workspace_dir(run_b["id"]))
        self.assertEqual(ws_b.stat().st_uid, uid_b)

    def test_step_can_read_its_own_workspace_and_context(self):
        uid = self._make_app("850001", "owner")
        wf = load_workflow_dict({
            "name": "own-files", "trigger": "auto",
            "stages": [{"name": "s1", "steps": [{
                "name": "own",
                "module": "shell",
                "args": {"cmd": "echo secret > \"$CLEARFLIGHT_WORKSPACE/mine.txt\"; "
                               "cat \"$CLEARFLIGHT_WORKSPACE/mine.txt\"; id -u"},
                "artifacts": [{"name": "mine", "path": "mine.txt"}],
            }]}],
        })
        self.engine = Engine(backend="local", settings=self.settings, repos=self.repos)
        run = self.engine.run_sync(wf, application_id="850001")
        step = _step(self.repos, run["id"], "own")
        self.assertEqual(step["status"], "success", step.get("message"))
        self.assertIn("secret", step.get("stdout") or "")
        self.assertIn(str(uid), step.get("stdout") or "")


@unittest.skipUnless(ROOT_AND_USERADD, "requires root + useradd to run app UID tests")
class TestUidReconcile(unittest.TestCase):
    """Instance-level convergence: startup/periodic reconcile creates missing accounts and
    repairs stale ones left on a node by deleted or recreated applications."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="clearflight-uidreconcile-"))
        self.settings = _settings(isolation=True, tmp=self.tmp)
        self.settings.db_url = create_database("cf_uidrec")
        runuser.ensure_run_user(self.settings)
        _name, self.runtime_gid = runuser.runtime_group(self.settings)
        os.chown(self.tmp, 0, self.runtime_gid)
        os.chmod(self.tmp, 0o750)
        self.pool = ConnectionPool(self.settings.db_url, pool_size=4)
        migrate(self.pool, self.settings)
        self.repos = Repositories(self.pool)
        self.touched: list[str] = []

    def tearDown(self):
        for app_id in self.touched:
            try:
                pw = pwd.getpwnam(runuser.app_user_name(app_id))
                runuser.remove_app_user(app_id, pw.pw_uid, self.settings)
            except (KeyError, Exception):
                pass
        self.pool.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _app(self, app_id: str, name: str) -> int:
        self.repos.applications.create(app_id, name)
        self.touched.append(app_id)
        return int(self.repos.applications.get(app_id)["runner_uid"])

    def test_reconcile_creates_missing_accounts_for_all_applications(self):
        uid_a = self._app("870001", "rec-a")
        uid_b = self._app("870002", "rec-b")
        for app_id in ("870001", "870002"):
            name = runuser.app_user_name(app_id)
            try:
                old = pwd.getpwnam(name)
            except KeyError:
                old = None
            if old is not None:
                runuser.remove_app_user(app_id, old.pw_uid, self.settings)

        summary = runuser.reconcile_app_users(self.repos, self.settings)
        self.assertEqual(summary["failed"], {})
        self.assertEqual(summary["skipped"], "")
        self.assertGreaterEqual(summary["created"], 2)
        for app_id, uid in (("870001", uid_a), ("870002", uid_b)):
            pw = pwd.getpwnam(runuser.app_user_name(app_id))
            self.assertEqual(pw.pw_uid, uid)
            self.assertEqual(pw.pw_gid, uid)
        # idempotent: a second pass creates nothing and removes nothing
        again = runuser.reconcile_app_users(self.repos, self.settings)
        self.assertEqual(again["created"], 0)
        self.assertEqual(again["fixed"], 0)
        self.assertEqual(again["removed"], 0)
        self.assertEqual(again["failed"], {})

    def test_reconcile_removes_account_of_deleted_application(self):
        uid = self._app("880001", "to-delete")
        runuser.ensure_app_user("880001", uid, self.settings)
        name = runuser.app_user_name("880001")
        self.assertEqual(pwd.getpwnam(name).pw_uid, uid)

        # The application was deleted in the database (possibly through another instance);
        # this node still has its local account.
        self.repos.applications.delete("880001")
        summary = runuser.reconcile_app_users(self.repos, self.settings)
        self.assertEqual(summary["failed"], {})
        self.assertGreaterEqual(summary["removed"], 1)
        with self.assertRaises(KeyError):
            pwd.getpwnam(name)
        self.assertFalse((self.settings.data_dir / "app-home" / name).exists())

    def test_reconcile_replaces_account_with_mismatched_uid(self):
        uid_old = self._app("890001", "recreated")
        runuser.ensure_app_user("890001", uid_old, self.settings)
        # Delete and recreate with the same application id: the sequence allocates a new UID.
        self.repos.applications.delete("890001")
        self.repos.applications.create("890001", "recreated-again")
        uid_new = int(self.repos.applications.get("890001")["runner_uid"])
        self.assertNotEqual(uid_new, uid_old)

        summary = runuser.reconcile_app_users(self.repos, self.settings)
        self.assertEqual(summary["failed"], {})
        self.assertGreaterEqual(summary["fixed"], 1)
        pw = pwd.getpwnam(runuser.app_user_name("890001"))
        self.assertEqual(pw.pw_uid, uid_new)
        self.assertEqual(pw.pw_gid, uid_new)


if __name__ == "__main__":
    unittest.main()
