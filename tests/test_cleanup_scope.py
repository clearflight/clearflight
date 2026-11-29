"""Retention scope and terminal statuses (regression for Phase-1 review issues 4 and 5).

1. `CleanupService.plan()` must cover **every** application — both queries used to
   omit `application_id`, so the repository layer defaulted to "default", no history
   run of any other application was scanned, and the ops page still showed
   `scanned=0`, looking perfectly healthy.
2. The terminal status list must include `timed_out` — it used to be
   `('success','failed','canceled')`, so long-running jobs killed by timeout (whose
   logs and artifacts are usually the largest) were never reclaimed.

Uses a standalone database: cleanup tests create many cross-application runs, which
must not pollute the shared test database.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _pg import create_database  # noqa: E402

from clearflight.core.config import Settings  # noqa: E402
from clearflight.core.db import ConnectionPool, migrate  # noqa: E402
from clearflight.repositories import Repositories  # noqa: E402
from clearflight.services.cleanup import CleanupService  # noqa: E402

APP_OTHER = "999999999999999"


def _setup(retention_days: int = 14, retention_max_runs: int = 200):
    tmp = Path(tempfile.mkdtemp(prefix="af-cleanup-"))
    s = Settings(
        data_dir=tmp / "var",
        workflow_dirs=[tmp / "wf"],
        module_dirs=[tmp / "mod"],
        log_dir=tmp / "logs",
        cleanup_enabled=False,
        retention_days=retention_days,
        retention_max_runs=retention_max_runs,
    )
    s.ensure_dirs()
    for d in (tmp / "wf", tmp / "comp", tmp / "mod"):
        d.mkdir(parents=True, exist_ok=True)
    pool = ConnectionPool(create_database(), pool_size=2)
    migrate(pool, s)
    return s, Repositories(pool)


def _old(days: int = 999) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


class _Base(unittest.TestCase):
    def setUp(self):
        self.settings, self.repos = _setup()
        self.svc = CleanupService(self.repos, self.settings)

    def _run(self, status: str, application_id: str = "default", days_old: int = 999) -> str:
        rid = uuid.uuid4().hex[:12]
        iso = _old(days_old)
        self.repos.runs.create(rid, "wf", "", {}, "local", application_id=application_id)
        self.repos.runs.update(rid, status=status, created_at=iso, finished_at=iso)
        return rid


class TestPlanCoversEveryApplication(_Base):
    def test_other_application_runs_are_scanned(self):
        """Expired runs of non-default applications must also appear in the cleanup plan."""
        default_run = self._run("success", "default")
        other_run = self._run("success", APP_OTHER)
        other_canceled = self._run("canceled", APP_OTHER)

        targets = self.svc.plan()["targets"]
        self.assertIn(default_run, targets)
        self.assertIn(other_run, targets, "Expired runs of other applications were missed")
        self.assertIn(other_canceled, targets)

    def test_dry_run_reports_them(self):
        """The ops page `scanned` count must follow too (it used to stay 0, which looked fine)."""
        self._run("success", "default")
        self._run("success", APP_OTHER)
        result = self.svc.run(dry_run=True)
        self.assertEqual(result["scanned"], 2)
        self.assertEqual(result["deleted"], [])

    def test_application_deleted_but_runs_remain(self):
        """Runs must also be scanned when the application is gone.

        Fall back to the application_ids still present in the database.
        """
        orphan = self._run("success", "app-gone")
        self.assertNotIn("app-gone", [a["id"] for a in self.repos.applications.list()])
        self.assertIn(orphan, self.svc.plan()["targets"])


class TestTimedOutIsCleanable(_Base):
    def test_timed_out_is_a_terminal_status(self):
        """A timed_out run must be reclaimable (the terminal status list used to omit it)."""
        rid = self._run("timed_out", "default")
        self.assertIn(rid, self.svc.plan()["targets"])
        # query the repository directly: both the expiry and the overflow paths must include it
        self.assertIn(rid, self.repos.runs.expired(_old(1)))
        self.assertIn(rid, self.repos.runs.oldest_overflow(0, "default"))

    def test_non_terminal_are_never_cleaned(self):
        """A running run must never be cleaned — the terminal check must not be relaxed."""
        running = self._run("running", "default")
        pending = self._run("pending", "default")
        targets = self.svc.plan()["targets"]
        self.assertNotIn(running, targets)
        self.assertNotIn(pending, targets)


class TestKeepLatestIsPerApplication(_Base):
    def test_each_application_keeps_its_own_quota(self):
        """The count quota is per application.

        One busy application must not push out everyone else's history.
        """
        self.settings.retention_max_runs = 1
        svc = CleanupService(self.repos, self.settings)
        # two applications with two terminal runs each
        for app in ("default", APP_OTHER):
            for _ in range(2):
                self._run("success", app)

        by_count = svc.plan()["by_count"]
        per_app = {}
        for rid in by_count:
            app = (self.repos.runs.get(rid) or {}).get("application_id")
            per_app[app] = per_app.get(app, 0) + 1
        self.assertEqual(per_app, {"default": 1, APP_OTHER: 1},
                         "Each application should keep one run and clean one")


if __name__ == "__main__":
    unittest.main()
