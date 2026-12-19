"""Database tests: building tables on a fresh DB, migration idempotency, schema constraints
(CHECK / UNIQUE / FK cascade).

Since 2.15.2 the baseline is frozen and databases in the wild exist, so the incremental path
matters as much as the fresh one: `TestUpgradeFromFrozenBaseline` builds a 2.15.1 database
(`m0001` only), then migrates it and checks the rows survived.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from psycopg import errors as pg_errors

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _pg import create_database  # noqa: E402
from clearflight.core.config import Settings  # noqa: E402
from clearflight.core.db import ConnectionPool, IntegrityError, columns_of, migrate  # noqa: E402
from clearflight.migrations import LATEST_VERSION, MIGRATIONS  # noqa: E402


def make_settings(tmp: str) -> Settings:
    s = Settings(data_dir=Path(tmp) / "var", workflow_dirs=[Path(tmp) / "wf"],
                 log_dir=Path(tmp) / "logs", cleanup_enabled=False)
    s.ensure_dirs()
    return s


class _Case(unittest.TestCase):
    """One independent empty DB per test case."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="af-mig-")
        self.settings = make_settings(self.tmp)
        self.settings.db_url = create_database("cf_mig")
        self.pool = ConnectionPool(self.settings.db_url, pool_size=4)

    def tearDown(self):
        self.pool.close()


class TestSchema(_Case):
    #: Full list of tables and indexes. When the baseline DDL changes, this must change too —
    #: otherwise "a table silently went missing" only blows up at runtime.
    EXPECTED_TABLES = {
        "application_clients", "application_member_roles", "application_members",
        "application_roles", "applications", "artifacts", "audit_logs",
        "credential_types", "credentials", "releases", "run_contexts", "runs",
        "schedules", "stage_runs", "step_runs", "user_sessions", "users",
        "workflow_templates", "components", "component_pipelines",
        "release_ledger_columns", "step_reports",
        # m0005 (3.2.0): an application's own field schema for its components
        "component_templates",
        # m0006 (3.3.0): one ledger schema per pipeline; values are never stored
        "ledger_templates",
        # m0008: single-row gate so "first registration" happens exactly once
        "system_bootstrap",
        # m0014: run logs persisted in PostgreSQL (shared across instances)
        "run_logs",
    }
    EXPECTED_INDEXES = {
        "idx_app_clients_app", "idx_app_members_user", "idx_member_roles_role",
        "idx_schedules_app", "idx_schedules_due", "idx_user_sessions_expires",
        "idx_user_sessions_user", "idx_wf_templates_scope", "ix_artifacts_run_created",
        "ix_audit_action_created", "ix_audit_app_id", "ix_audit_created",
        "ix_credential_types_created", "ix_credential_types_kind_created",
        "ix_credentials_app_created", "ix_credentials_created", "ix_credentials_type",
        "ix_credentials_type_name", "ix_releases_app_component_seq",
        "ix_releases_component_created", "ix_releases_created", "ix_releases_env_created",
        "ix_releases_status_created", "ix_run_contexts_flat", "ix_run_contexts_stage",
        "ix_runs_app_created", "ix_runs_created", "ix_runs_status",
        "ix_runs_workflow_created", "ix_stages_run_position", "ix_steps_run_status",
        "ix_steps_stage_position", "ux_run_contexts_slot", "idx_artifacts_run_label",
        "idx_components_app", "idx_component_pipelines_pos",
        "idx_ledger_cols_app_pos", "idx_step_reports_run",
        # folded into the 2.15 baseline: the scheduler's two scans -- "which runs can I take" and
        # "which gates expired"
        "idx_runs_sched", "idx_steps_gate",
        # m0006 (3.3.0): listing one application's ledgers
        "idx_ledger_templates_app",
        # m0007 (3.3.x): one credential name per application and one per person; the unique
        # constraint it replaces could not say "per owner", so it is two partial indexes
        "ux_credentials_app_name", "ux_credentials_user_name", "idx_credentials_owner",
        # runs and releases carry an explicit ordering column instead of SQLite's rowid
        "ix_runs_app_seq",
        # m0005: "which components follow this template" -- the usage count and the impact check
        "idx_component_templates_app", "idx_components_template",
        # m0012: one execution UID per application
        "ux_applications_runner_uid",
        # m0014: run logs read/filter/order by run and time
        "ix_run_logs_run_ts",
    }

    def test_builds_current_schema_from_empty_db(self):
        applied = migrate(self.pool, self.settings)
        self.assertEqual(applied, [m.name for m in MIGRATIONS])
        self.assertEqual(len(applied), LATEST_VERSION)

        with self.pool.acquire() as conn:
            cols = columns_of(conn, "runs")
            for col in ("params_json", "application_id", "workflow_sha256",
                        "workflow_yaml", "auto_approve", "actor", "actor_id", "actor_source"):
                self.assertIn(col, cols)
            self.assertNotIn("params", cols)

            art_cols = columns_of(conn, "artifacts")
            self.assertIn("sha256", art_cols)
            self.assertNotIn("legacy_sha1", art_cols, "legacy_sha1 is a leftover v0 column")

            # m0010 renames the SCM credential column so the name matches its wider role.
            app_cols = columns_of(conn, "applications")
            self.assertIn("scm_credential", app_cols)
            self.assertNotIn("workflow_credential", app_cols,
                             "m0010 must rename workflow_credential to scm_credential")
            self.assertIn("runner_uid", app_cols,
                          "m0012 must add the per-application execution UID")
            log_cols = columns_of(conn, "run_logs")
            for col in ("seq", "run_id", "ts", "level", "stage", "step", "message",
                        "record_json"):
                self.assertIn(col, log_cols)

            tables = {r["table_name"] for r in conn.execute(
                "SELECT table_name FROM information_schema.tables"
                " WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'"
                " AND table_name != 'schema_migrations'")}
            self.assertEqual(tables, self.EXPECTED_TABLES)

            # Only indexes we created by hand: PostgreSQL names the ones backing PRIMARY KEY /
            # UNIQUE constraints after the constraint, and those are covered by the table's
            # definition (SQLite hid them behind `sqlite_autoindex_%`).
            indexes = {r["indexname"] for r in conn.execute(
                "SELECT ic.relname AS indexname"
                " FROM pg_index x"
                " JOIN pg_class ic ON ic.oid = x.indexrelid"
                " JOIN pg_class tc ON tc.oid = x.indrelid"
                " JOIN pg_namespace n ON n.oid = tc.relnamespace"
                " LEFT JOIN pg_constraint c ON c.conindid = x.indexrelid"
                " WHERE n.nspname = current_schema() AND c.oid IS NULL")}
            self.assertEqual(indexes, self.EXPECTED_INDEXES)

    def test_idempotent(self):
        first = migrate(self.pool, self.settings)
        second = migrate(self.pool, self.settings)
        self.assertTrue(first)
        self.assertEqual(second, [], "The second migration must have no side effects")
        with self.pool.acquire() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) c FROM schema_migrations").fetchone()["c"], len(MIGRATIONS))


class TestUpgradeFromFrozenBaseline(_Case):
    """The first migration after the baseline was frozen.

    2.15.1 databases were built by `m0001_initial` alone. 2.15.2 adds `runs.attempt_started_at`
    -- additive, defaulted -- so an existing database must gain the column **in place**, with
    every row (runs, and by cascade nothing else) intact. If this ever turns into "point it at
    an empty database", deployments lose their history for a bug fix.
    """

    def test_2151_database_gains_the_column_and_keeps_its_rows(self):
        from clearflight.migrations import m0001_initial

        base = MIGRATIONS[0]
        with self.pool.transaction() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations("
                " version INTEGER PRIMARY KEY,"
                " name TEXT NOT NULL UNIQUE,"
                " checksum TEXT NOT NULL,"
                " applied_at TEXT NOT NULL DEFAULT '')")
            m0001_initial.upgrade(conn, self.settings)
            conn.execute(
                "INSERT INTO schema_migrations(version, name, checksum) VALUES(%s,%s,%s)",
                (base.version, base.name, base.checksum))
            conn.execute(
                "INSERT INTO runs(id, workflow, status, backend, created_at)"
                " VALUES('r-old','legacy','success','local','2026-11-01T00:00:00+00:00')")

        applied = migrate(self.pool, self.settings)
        self.assertEqual(applied, [m.name for m in MIGRATIONS[1:]],
                         "only the migrations after the frozen baseline should run")

        with self.pool.acquire() as conn:
            self.assertIn("attempt_started_at", columns_of(conn, "runs"))
            self.assertIn("label", columns_of(conn, "artifacts"),
                          "m0003 must add the artifact label in place")
            self.assertIn("scm_credential", columns_of(conn, "applications"),
                          "m0010 must rename workflow_credential in place")
            self.assertNotIn("workflow_credential", columns_of(conn, "applications"))
            row = conn.execute(
                "SELECT workflow, attempt_started_at FROM runs WHERE id='r-old'").fetchone()
            self.assertEqual(row["workflow"], "legacy")
            # '' means "no attempt recorded": the deadline falls back to started_at, which is
            # exactly how rows written before 2.15.2 must behave.
            self.assertEqual(row["attempt_started_at"], "")


class TestConstraints(_Case):
    """Schema constraints: invalid statuses / duplicate unique keys / orphan foreign keys must
    all be rejected."""

    def setUp(self):
        super().setUp()
        migrate(self.pool, self.settings)

    def _seed(self, conn):
        conn.execute("INSERT INTO runs(id, workflow, status, backend, created_at)"
                     " VALUES('r1','w','success','local','2026-01-01T00:00:00+00:00')")
        conn.execute("INSERT INTO stage_runs(id, run_id, name, position, status)"
                     " VALUES('s1','r1','build',0,'success')")

    def test_bad_status_rejected(self):
        with self.pool.acquire() as conn:
            with self.assertRaises(IntegrityError):
                conn.execute("INSERT INTO runs(id, workflow, status, created_at)"
                             " VALUES('r2','w','weird','2026-01-01T00:00:00+00:00')")

    def test_bad_json_rejected(self):
        # The CHECK is `params_json::jsonb IS NOT NULL`; a malformed document fails the cast,
        # which PostgreSQL reports as a data error rather than a constraint violation.
        with self.pool.acquire() as conn:
            with self.assertRaises((IntegrityError, pg_errors.DataError)):
                conn.execute("INSERT INTO runs(id, workflow, params_json, created_at)"
                             " VALUES('r3','w','{not json','2026-01-01T00:00:00+00:00')")

    def test_duplicate_stage_name_rejected(self):
        with self.pool.acquire() as conn:
            self._seed(conn)
            with self.assertRaises(IntegrityError):
                conn.execute("INSERT INTO stage_runs(id, run_id, name, position)"
                             " VALUES('s2','r1','build',1)")

    def test_orphan_step_rejected(self):
        with self.pool.acquire() as conn:
            self._seed(conn)
            with self.assertRaises(IntegrityError):
                conn.execute("INSERT INTO step_runs(id, run_id, stage_id, name, position)"
                             " VALUES('t1','r1','nope','x',0)")

    def test_cascade_delete(self):
        with self.pool.acquire() as conn:
            self._seed(conn)
            conn.execute("INSERT INTO step_runs(id, run_id, stage_id, name, position)"
                         " VALUES('t1','r1','s1','make',0)")
            conn.execute("INSERT INTO artifacts(id, run_id, stage_id, step_id, name,"
                         " rel_path, created_at) VALUES('a1','r1','s1','t1','x','x',"
                         "'2026-01-01T00:00:00+00:00')")
            conn.execute("DELETE FROM runs WHERE id='r1'")
            self.assertEqual(conn.execute("SELECT COUNT(*) c FROM stage_runs").fetchone()["c"], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) c FROM step_runs").fetchone()["c"], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) c FROM artifacts").fetchone()["c"], 0)

    def test_bootstrap_gate_is_single_row(self):
        with self.pool.acquire() as conn:
            conn.execute("INSERT INTO system_bootstrap(id, completed_at, username)"
                         " VALUES(1,'','alice')")
            # The primary key makes a second bootstrap impossible...
            with self.assertRaises(IntegrityError):
                conn.execute("INSERT INTO system_bootstrap(id, completed_at, username)"
                             " VALUES(1,'','bob')")
            # ...and the CHECK caps the id at 1, so nothing sneaks in under another key.
            with self.assertRaises(IntegrityError):
                conn.execute("INSERT INTO system_bootstrap(id, completed_at, username)"
                             " VALUES(2,'','carol')")


if __name__ == "__main__":
    unittest.main(verbosity=2)
