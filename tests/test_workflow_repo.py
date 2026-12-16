"""git source for workflows: give a repository at registration -> sync creates the rev ->
the list comes from the repository -> editing the source only takes effect after a new sync.

Runs real git subprocesses (no mocks): the most important behaviour of the sync service
(rev pinning, errors kept on failure, no automatic pull) all lives on git interaction
boundaries, and mocking them would test nothing. Repositories are local paths, so no network
is needed.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos  # noqa: E402

from clearflight.services.applications import ApplicationService  # noqa: E402
from clearflight.services.errors import AppError  # noqa: E402
from clearflight.services.workflow_source import (app_settings, current_rev, repo_dir,  # noqa: E402
                                                  source_kind, validate_repo_url)
from clearflight.services.workflow_sync import WorkflowSyncService  # noqa: E402

WF_V1 = """
name: repo-wf
stages:
  - name: build
    steps:
      - {name: echo, module: command, args: {cmd: "echo v1"}}
"""

WF_V2 = """
name: repo-wf
stages:
  - name: build
    steps:
      - {name: echo, module: command, args: {cmd: "echo v2"}}
"""

# subdirectory case: the workflows in the repository are not at the root
WF_SUB = """
name: sub-wf
stages:
  - name: build
    steps:
      - {name: echo, module: command, args: {cmd: "echo sub"}}
"""

APP_A = "700000000000001"
APP_B = "700000000000002"
APP_C = "700000000000003"


def _git(args, cwd):
    subprocess.run(args, cwd=str(cwd), check=True, capture_output=True, text=True)


def _rev(cwd):
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(cwd),
                          capture_output=True, text=True, check=True).stdout.strip()


def make_repo(root: Path, files: dict, branch: str = "main") -> str:
    """Create a local git repository and make the first commit, return the HEAD rev."""
    root.mkdir(parents=True, exist_ok=True)
    _git(["git", "init", "-q", "-b", branch], root)
    _git(["git", "config", "user.email", "test@example.com"], root)
    _git(["git", "config", "user.name", "test"], root)
    _git(["git", "config", "commit.gpgsign", "false"], root)
    for name, text in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    _git(["git", "add", "-A"], root)
    _git(["git", "commit", "-q", "-m", "init"], root)
    return _rev(root)


def commit(root: Path, files: dict, message: str = "update") -> str:
    for name, text in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    _git(["git", "add", "-A"], root)
    _git(["git", "commit", "-q", "-m", message, "--no-verify"], root)
    return _rev(root)


class RepoTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="af-repo-test-"))
        cls.svc = ApplicationService(repos=repos(), settings=SETTINGS)

    def setUp(self):
        self._apps = []

    def tearDown(self):
        for app_id in self._apps:
            try:
                repos().audit.delete_by_target(app_id)
            except Exception:
                pass
            repos().applications.delete(app_id)

    def register(self, app_id: str, name: str, **kw):
        self._apps.append(app_id)
        return self.svc.register(app_id, name, actor="tester", **kw)


class TestSyncFromRepo(RepoTestCase):
    def test_register_with_repo_syncs_and_pins_rev(self):
        src = self.tmp / "src-a"
        rev = make_repo(src, {"repo-wf.yml": WF_V1})

        app = self.register(APP_A, "app-a", workflow_repo=str(src))
        self.assertEqual(app["workflow_repo"], str(src))
        self.assertEqual(app["workflow_branch"], "main")
        self.assertEqual(app["workflow_rev"], rev, "registration should sync and pin the rev")
        self.assertEqual(app["workflow_sync_error"], "")

        # the workflow list comes from the checkout directory, no longer from local workflows/
        from clearflight.services.workflows import WorkflowService

        s = app_settings(SETTINGS, APP_A, repos())
        names = [w["name"] for w in WorkflowService(s).list(refresh=True)]
        self.assertIn("repo-wf", names)

        checkout = repo_dir(SETTINGS, APP_A)
        self.assertTrue((checkout / ".git").exists())
        self.assertEqual((checkout / "repo-wf.yml").read_text(encoding="utf-8"), WF_V1)

    def test_source_change_needs_explicit_sync(self):
        """Core: a repository change does not automatically affect the application -- an
        explicit sync is required."""
        src = self.tmp / "src-b"
        rev1 = make_repo(src, {"repo-wf.yml": WF_V1})
        self.register(APP_B, "app-b", workflow_repo=str(src))

        rev2 = commit(src, {"repo-wf.yml": WF_V2})
        self.assertNotEqual(rev1, rev2)

        # no sync yet: both the rev and the checkout content are still the old ones
        app = self.svc.get(APP_B)
        self.assertEqual(app["workflow_rev"], rev1)
        checkout = repo_dir(SETTINGS, APP_B)
        self.assertEqual((checkout / "repo-wf.yml").read_text(encoding="utf-8"), WF_V1)

        # only after syncing is it the new one
        self.svc.sync(APP_B, actor="tester")
        app = self.svc.get(APP_B)
        self.assertEqual(app["workflow_rev"], rev2)
        self.assertEqual((checkout / "repo-wf.yml").read_text(encoding="utf-8"), WF_V2)

    def test_subdir(self):
        src = self.tmp / "src-c"
        make_repo(src, {"workflows/sub-wf.yml": WF_SUB, "README.md": "hi"})
        self.register(APP_C, "app-c", workflow_repo=str(src), workflow_subdir="workflows")

        from clearflight.services.workflows import WorkflowService

        s = app_settings(SETTINGS, APP_C, repos())
        names = [w["name"] for w in WorkflowService(s).list(refresh=True)]
        self.assertIn("sub-wf", names)
        self.assertEqual(source_kind(self.svc.get(APP_C)), "git")
        self.assertTrue(current_rev(APP_C, repos()))

    def test_changing_the_repository_is_actually_followed(self):
        """Re-point origin when the URL changes.

        The checkout directory survives a source change, and the old code only ran `git fetch`
        against whatever origin was configured at clone time -- so switching to another
        repository reported "saved and synced" while the working copy stayed on the old one.
        """
        app_id = "700000000000016"
        src_a = self.tmp / "src-switch-a"
        make_repo(src_a, {"repo-wf.yml": WF_V1})
        self.register(app_id, "switch-repo", workflow_repo=str(src_a))

        src_b = self.tmp / "src-switch-b"
        rev_b = make_repo(src_b, {"repo-wf.yml": WF_V2})

        app = self.svc.update_workflow_source(
            app_id, actor="tester", workflow_repo=str(src_b), workflow_branch="main")
        self.assertEqual(app["workflow_repo"], str(src_b))
        self.assertEqual(app["workflow_sync_error"], "")
        self.assertEqual(app["workflow_rev"], rev_b, "the new repository was not checked out")
        self.assertEqual((repo_dir(SETTINGS, app_id) / "repo-wf.yml").read_text(encoding="utf-8"),
                         WF_V2)


class TestRestoreMissingCheckout(RepoTestCase):
    """A new instance has the database but an empty local disk: the checkout must come back
    by itself, at the recorded rev, without a manual sync."""

    def test_missing_checkout_is_restored_at_the_pinned_rev(self):
        import shutil

        from clearflight.services.workflows import WorkflowService

        src = self.tmp / "src-restore"
        rev1 = make_repo(src, {"repo-wf.yml": WF_V1})
        app_id = "700000000000017"
        self.register(app_id, "restore-app", workflow_repo=str(src))
        rev2 = commit(src, {"repo-wf.yml": WF_V2})
        self.assertNotEqual(rev1, rev2)

        # simulate moving the service to a fresh instance: checkout directory gone
        shutil.rmtree(repo_dir(SETTINGS, app_id))

        s = app_settings(SETTINGS, app_id, repos())
        workflows = WorkflowService(s).list()
        self.assertIn("repo-wf", [w["name"] for w in workflows])
        # restored content is the pinned commit, not the repository's current HEAD
        self.assertEqual((repo_dir(SETTINGS, app_id) / "repo-wf.yml").read_text(encoding="utf-8"),
                         WF_V1)
        self.assertEqual(self.svc.get(app_id)["workflow_rev"], rev1)

    def test_unavailable_pinned_rev_falls_back_to_branch_head(self):
        import shutil

        from clearflight.services.workflows import WorkflowService

        src = self.tmp / "src-restore-fallback"
        make_repo(src, {"repo-wf.yml": WF_V1})
        app_id = "700000000000018"
        self.register(app_id, "restore-fallback", workflow_repo=str(src))
        rev2 = commit(src, {"repo-wf.yml": WF_V2})
        shutil.rmtree(repo_dir(SETTINGS, app_id))
        # a rev that does not exist in the repository (e.g. history was rewritten)
        repos().applications.update(app_id, workflow_rev="0" * 40)

        s = app_settings(SETTINGS, app_id, repos())
        names = [w["name"] for w in WorkflowService(s).list()]
        self.assertIn("repo-wf", names)
        self.assertEqual((repo_dir(SETTINGS, app_id) / "repo-wf.yml").read_text(encoding="utf-8"),
                         WF_V2)
        self.assertEqual(self.svc.get(app_id)["workflow_rev"], rev2)


class TestSyncFailures(RepoTestCase):
    def test_bad_url_rejected(self):
        with self.assertRaises(AppError) as ctx:
            self.register("700000000000011", "bad-url", workflow_repo="ext::sh -c id")
        self.assertIn("ext::", str(ctx.exception))

    def test_dash_url_rejected(self):
        with self.assertRaises(AppError):
            self.register("700000000000012", "dash-url",
                          workflow_repo="--upload-pack=touch /tmp/x")

    def test_plain_word_rejected(self):
        with self.assertRaises(AppError):
            self.register("700000000000013", "plain", workflow_repo="not-a-repo")

    def test_sync_failure_records_error_and_clears_rev(self):
        src = self.tmp / "src-d"
        make_repo(src, {"repo-wf.yml": WF_V1})
        app_id = "700000000000014"
        self._apps.append(app_id)
        # create a healthy one first (register syncs), then move the repository away, to
        # simulate "cannot pull during sync"
        self.svc.register(app_id, "app-d", actor="tester", workflow_repo=str(src))
        self.assertEqual(self.svc.get(app_id)["workflow_rev"], current_rev(app_id, repos()))
        self.assertTrue(self.svc.get(app_id)["workflow_rev"])

        src.rename(self.tmp / "src-d-moved")
        out = self.svc.sync(app_id, actor="tester")
        self.assertFalse(out["ok"])
        self.assertTrue(out["error"])
        self.assertEqual(self.svc.get(app_id)["workflow_rev"], "",
                         "a failed sync must clear the rev, never keep the old rev pretending "
                         "to be new content")

    def test_sync_without_repo_rejected(self):
        app_id = "700000000000015"
        self._apps.append(app_id)
        self.svc.register(app_id, "local-app", actor="tester")
        with self.assertRaises(AppError) as ctx:
            WorkflowSyncService(repos(), SETTINGS).sync(app_id)
        self.assertIn("no workflow repository configured", str(ctx.exception))

    def test_unknown_app_rejected(self):
        with self.assertRaises(AppError):
            WorkflowSyncService(repos(), SETTINGS).sync("000000000000000")


class TestSourceSwitch(RepoTestCase):
    def test_clear_source_returns_to_local(self):
        src = self.tmp / "src-e"
        make_repo(src, {"repo-wf.yml": WF_V1})
        app_id = "700000000000016"
        self._apps.append(app_id)
        self.svc.register(app_id, "app-e", actor="tester", workflow_repo=str(src))
        self.assertEqual(source_kind(self.svc.get(app_id)), "git")

        self.svc.update_workflow_source(app_id, actor="tester", workflow_repo="")
        app = self.svc.get(app_id)
        self.assertEqual(source_kind(app), "local")
        # clearing the source must also clear branch/subdir/credential, leaving no half state
        self.assertEqual(app["workflow_branch"], "main")
        self.assertEqual(app["workflow_subdir"], "")
        self.assertEqual(app["scm_credential"], "")
        self.assertEqual(app["workflow_rev"], "")
        self.assertEqual(current_rev(app_id, repos()), "")


class TestUrlValidation(unittest.TestCase):
    def test_accepts_common_forms(self):
        for url in ("https://example.com/a.git", "git@github.com:o/r.git",
                    "ssh://git@h/p.git", "git://host/p.git", "/srv/repos/wf.git"):
            self.assertEqual(validate_repo_url(url), url, url)

    def test_rejects_dangerous(self):
        for url in ("", "ext::sh -c 'id'", "  --upload-pack=x", "hello"):
            with self.assertRaises(ValueError, msg=url):
                validate_repo_url(url)


class TestRepoApi(RepoTestCase):
    """HTTP layer: register with a repository, sync, snapshot endpoint."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from fastapi.testclient import TestClient

        from clearflight.api.app import create_app
        from clearflight.repositories import bootstrap

        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()
        cls._bootstrap = bootstrap

    @classmethod
    def tearDownClass(cls):
        try:
            cls.client.__exit__(None, None, None)
        finally:
            cls._bootstrap(SETTINGS)

    def test_register_with_repo_over_http(self):
        src = self.tmp / "api-src"
        rev = make_repo(src, {"repo-api.yml": WF_V1})
        app_id = "700000000000021"
        r = self.client.post("/api/v1/applications", json={
            "id": app_id, "name": "repo-api-app", "workflow_repo": str(src)})
        self.assertEqual(r.status_code, 201, r.text)
        js = r.json()
        self._apps.append(app_id)

        self.assertEqual(js["workflow_source"], "git")
        self.assertEqual(js["workflow_rev"], rev)
        self.assertEqual(js["workflow_sync_error"], "")

        # the workflows in the repository are visible to this application
        got = self.client.get("/api/v1/workflows",
                              headers={"X-Application-ID": app_id}).json()
        self.assertIn("repo-wf", [w["name"] for w in got])

        # sync endpoint
        r = self.client.post(f"/api/v1/applications/{app_id}/workflow-sync")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["ok"])
        self.assertEqual(r.json()["rev"], rev)

    def test_bad_repo_url_returns_400(self):
        r = self.client.post("/api/v1/applications", json={
            "id": "700000000000022", "name": "bad", "workflow_repo": "ext::sh -c id"})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("ext::", r.json()["error"]["message"])

    def test_run_workflow_snapshot_endpoint(self):
        """Run once, change the source, and the snapshot endpoint still returns the content as
        submitted."""
        from _harness import wait_until, write_workflow

        path = write_workflow(WF_V1.replace("repo-wf", "snap-api-wf"),
                              name="snap-api-wf")
        try:
            r = self.client.post("/api/v1/runs", json={"workflow": "snap-api-wf"})
            self.assertEqual(r.status_code, 201, r.text)
            run_id = r.json()["id"]
            wait_until(lambda: (repos().runs.get(run_id) or {}).get("status")
                       if (repos().runs.get(run_id) or {}).get("status")
                       not in ("pending", "running") else None)

            Path(path).write_text(WF_V2.replace("repo-wf", "snap-api-wf"),
                                  encoding="utf-8")
            got = self.client.get(f"/api/v1/runs/{run_id}/workflow")
            self.assertEqual(got.status_code, 200, got.text)
            js = got.json()
            self.assertTrue(js["has_snapshot"])
            self.assertIn("echo v1", js["content"], "the snapshot must be the content as submitted")
            self.assertNotIn("echo v2", js["content"])
            self.assertTrue(js["sha256"])

            # the coordinates are visible in the run detail too
            detail = self.client.get(f"/api/v1/runs/{run_id}").json()
            self.assertEqual(detail["workflow_sha256"], js["sha256"])
        finally:
            Path(path).write_text(WF_V1.replace("repo-wf", "snap-api-wf"),
                                  encoding="utf-8")

    def test_snapshot_missing_returns_404(self):
        r = self.client.get("/api/v1/runs/deadbeefcafe/workflow")
        self.assertEqual(r.status_code, 404, r.text)

    def test_static_contract(self):
        """A newly written endpoint must have rate limiting and an actor (like existing write
        endpoints)."""
        root = Path(__file__).resolve().parent.parent
        router = (root / "clearflight" / "api" / "routers" / "applications.py").read_text(
            encoding="utf-8")
        chunk = router.split('@router.post("/{app_id}/workflow-repo"')[1]
        self.assertIn("rate_limit_write", chunk)
        self.assertIn("require_actor", chunk)
        self.assertIn("rate_limit_write",
                      router.split('@router.post("/{app_id}/workflow-sync"')[1])


class TestConventions(unittest.TestCase):
    """Static conventions: directory injection must be funnelled, nobody may bypass it with
    for_application directly."""

    def test_for_application_stays_pure(self):
        src = Path("clearflight/core/config.py").read_text(encoding="utf-8")
        body = src.split("def for_application", 1)[1].split("\n    @property", 1)[0]
        self.assertNotIn("repositor", body.lower(),
                         "for_application must stay a pure function, it may not read the database")

    def test_app_settings_used_by_callers(self):
        for rel in ("clearflight/api/deps.py", "clearflight/api/routers/workflows.py",
                    "clearflight/services/runs.py", "clearflight/services/components.py"):
            text = Path(rel).read_text(encoding="utf-8")
            self.assertIn("app_settings(", text, rel)
            self.assertNotIn("for_application(", text.replace(
                "def for_application", ""), f"{rel} should use app_settings")


if __name__ == "__main__":
    unittest.main()
