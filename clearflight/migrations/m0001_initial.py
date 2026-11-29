"""The schema, in PostgreSQL, in one place.

The product has not shipped, so there is no upgrade path to keep and no reason to accumulate
`ALTER TABLE` migrations: changing the schema means editing this file and rebuilding the
database. `schema_migrations` still records the checksum, which is what turns "you are running
new code against an old database" into a startup error instead of a mystery at the first
INSERT.

Three decisions that look like type choices but are really API choices:

* **timestamps stay `TEXT`** in ISO-8601 with a `+00:00` suffix. Every comparison in the
  repository layer is a string comparison (`lease_until < ?`, `ORDER BY created_at DESC`),
  which is correct because every writer produces the same offset, and the exact text is what
  the UI shows. `TIMESTAMPTZ` would move that conversion into psycopg and change the format
  every consumer sees.
* **booleans stay `INTEGER ... CHECK (x IN (0,1))`**. The JSON payloads carry `1`/`0` and the
  frontend compares against those; `BOOLEAN` would silently change the wire format.
* **JSON stays `TEXT` with a `::jsonb` cast in the CHECK**. The columns are opaque documents --
  nothing queries inside them -- so storing the exact bytes the service produced keeps reads
  and writes free of a serialisation boundary, while the cast still rejects malformed input.

`BIGINT` is used wherever SQLite's 64-bit `INTEGER` was load-bearing: `components.updated_ns`
holds nanoseconds since the epoch (~1.8e18) and would overflow PostgreSQL's 32-bit `INTEGER`
on the first insert, and `artifacts.size` can pass 2 GiB.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, List

from ..core.config import Settings

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    from ..core.db import Connection

VERSION = 1
NAME = "0001_initial"

#: Tables in foreign-key dependency order -- PostgreSQL validates a reference at CREATE time,
#: so `artifacts` cannot come before `stage_runs`.
_TABLES: List[str] = [
    """CREATE TABLE applications (
    id                  TEXT PRIMARY KEY,
    name                TEXT NOT NULL UNIQUE,
    secret              TEXT NOT NULL DEFAULT '',
    created_at          TEXT NOT NULL,
    created_by          TEXT NOT NULL DEFAULT '',
    workflow_repo       TEXT NOT NULL DEFAULT '',
    workflow_branch     TEXT NOT NULL DEFAULT 'main',
    workflow_subdir     TEXT NOT NULL DEFAULT '',
    workflow_credential TEXT NOT NULL DEFAULT '',
    workflow_rev        TEXT NOT NULL DEFAULT '',
    workflow_synced_at  TEXT NOT NULL DEFAULT '',
    workflow_sync_error TEXT NOT NULL DEFAULT ''
)""",
    """CREATE TABLE users (
    id              TEXT PRIMARY KEY,
    username        TEXT NOT NULL UNIQUE,
    display_name    TEXT NOT NULL DEFAULT '',
    password_hash   TEXT NOT NULL,
    disabled        INTEGER NOT NULL DEFAULT 0 CHECK(disabled IN (0,1)),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    last_login_at   TEXT NOT NULL DEFAULT '',
    is_system_admin INTEGER NOT NULL DEFAULT 0 CHECK(is_system_admin IN (0,1))
)""",
    """CREATE TABLE user_sessions (
    token_hash   TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    last_seen_at TEXT NOT NULL DEFAULT '',
    user_agent   TEXT NOT NULL DEFAULT '',
    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
)""",
    """CREATE TABLE application_clients (
    id             TEXT PRIMARY KEY,
    application_id TEXT NOT NULL,
    name           TEXT NOT NULL DEFAULT '',
    secret_hash    TEXT NOT NULL,
    secret_hint    TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL,
    created_by     TEXT NOT NULL DEFAULT '',
    last_used_at   TEXT NOT NULL DEFAULT '',
    revoked_at     TEXT NOT NULL DEFAULT ''
)""",
    """CREATE TABLE application_roles (
    application_id TEXT NOT NULL,
    name           TEXT NOT NULL,
    display        TEXT NOT NULL DEFAULT '',
    description    TEXT NOT NULL DEFAULT '',
    builtin        INTEGER NOT NULL DEFAULT 0 CHECK(builtin IN (0,1)),
    created_at     TEXT NOT NULL,
    created_by     TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(application_id, name),
    FOREIGN KEY(application_id) REFERENCES applications(id) ON DELETE CASCADE
)""",
    """CREATE TABLE application_members (
    application_id TEXT NOT NULL,
    user_id        TEXT NOT NULL,
    role           TEXT NOT NULL DEFAULT 'developer'
                   CHECK(role IN ('admin','developer')),
    created_at     TEXT NOT NULL,
    created_by     TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(application_id, user_id),
    FOREIGN KEY(application_id) REFERENCES applications(id) ON DELETE CASCADE,
    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
)""",
    """CREATE TABLE application_member_roles (
    application_id TEXT NOT NULL,
    user_id        TEXT NOT NULL,
    role           TEXT NOT NULL,
    granted_at     TEXT NOT NULL,
    granted_by     TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(application_id, user_id, role),
    FOREIGN KEY(application_id, user_id)
        REFERENCES application_members(application_id, user_id) ON DELETE CASCADE,
    FOREIGN KEY(application_id, role)
        REFERENCES application_roles(application_id, name) ON DELETE CASCADE
)""",
    """CREATE TABLE credential_types (
    id             TEXT PRIMARY KEY,
    name           TEXT NOT NULL UNIQUE,
    kind           TEXT NOT NULL DEFAULT 'custom'
                   CHECK(kind IN ('ssh','vault','cloud','scm','api','custom')),
    display        TEXT NOT NULL DEFAULT '',
    description    TEXT NOT NULL DEFAULT '',
    inputs_json    TEXT NOT NULL DEFAULT '{"fields":[],"required":[]}'
                   CHECK(inputs_json::jsonb IS NOT NULL),
    injectors_json TEXT NOT NULL DEFAULT '{}'
                   CHECK(injectors_json::jsonb IS NOT NULL),
    managed        INTEGER NOT NULL DEFAULT 0 CHECK(managed IN (0,1)),
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    created_by     TEXT NOT NULL DEFAULT ''
)""",
    """CREATE TABLE credentials (
    id             TEXT PRIMARY KEY,
    application_id TEXT NOT NULL DEFAULT 'default',
    name           TEXT NOT NULL,
    type_id        TEXT,
    type_name      TEXT NOT NULL,
    description    TEXT NOT NULL DEFAULT '',
    inputs_json    TEXT NOT NULL DEFAULT '{}'
                   CHECK(inputs_json::jsonb IS NOT NULL),
    encrypted      INTEGER NOT NULL DEFAULT 0 CHECK(encrypted IN (0,1)),
    key_id         TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    created_by     TEXT NOT NULL DEFAULT '',
    UNIQUE(application_id, name),
    FOREIGN KEY(type_id) REFERENCES credential_types(id) ON DELETE RESTRICT
)""",
    """CREATE TABLE components (
    id              TEXT PRIMARY KEY,
    application_id  TEXT NOT NULL DEFAULT 'default',
    name            TEXT NOT NULL,
    display         TEXT NOT NULL DEFAULT '',
    description     TEXT NOT NULL DEFAULT '',
    repo            TEXT NOT NULL DEFAULT '',
    branch          TEXT NOT NULL DEFAULT '',
    owner           TEXT NOT NULL DEFAULT '',
    tags_json       TEXT NOT NULL DEFAULT '[]' CHECK(tags_json::jsonb IS NOT NULL),
    default_version TEXT NOT NULL DEFAULT '0.1.0',
    file_path       TEXT NOT NULL DEFAULT '',
    file_sig        TEXT NOT NULL DEFAULT '',
    file_state      TEXT NOT NULL DEFAULT 'synced'
                    CHECK(file_state IN ('synced','pending','detached')),
    origin          TEXT NOT NULL DEFAULT 'ui'
                    CHECK(origin IN ('ui','file','seed','import')),
    rev             INTEGER NOT NULL DEFAULT 1 CHECK(rev >= 1),
    updated_ns      BIGINT NOT NULL,
    created_at      TEXT NOT NULL,
    created_by      TEXT NOT NULL DEFAULT '',
    updated_at      TEXT NOT NULL,
    updated_by      TEXT NOT NULL DEFAULT '',
    UNIQUE(application_id, name)
)""",
    """CREATE TABLE component_pipelines (
    component_id TEXT NOT NULL,
    ref_id       TEXT NOT NULL,
    position     INTEGER NOT NULL DEFAULT 0 CHECK(position >= 0),
    name         TEXT NOT NULL DEFAULT '',
    path         TEXT NOT NULL DEFAULT '',
    env          TEXT NOT NULL DEFAULT 'default',
    display      TEXT NOT NULL DEFAULT '',
    params_json  TEXT NOT NULL DEFAULT '{}' CHECK(params_json::jsonb IS NOT NULL),
    is_default   INTEGER NOT NULL DEFAULT 0 CHECK(is_default IN (0,1)),
    PRIMARY KEY(component_id, ref_id),
    FOREIGN KEY(component_id) REFERENCES components(id) ON DELETE CASCADE
)""",
    """CREATE TABLE release_ledger_columns (
    application_id TEXT NOT NULL,
    name           TEXT NOT NULL,
    label          TEXT NOT NULL DEFAULT '',
    position       INTEGER NOT NULL CHECK(position >= 0),
    visible        INTEGER NOT NULL DEFAULT 1 CHECK(visible IN (0,1)),
    updated_at     TEXT NOT NULL,
    updated_by     TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(application_id, name),
    UNIQUE(application_id, position)
)""",
    """CREATE TABLE runs (
    id             TEXT PRIMARY KEY,
    application_id TEXT NOT NULL DEFAULT 'default',
    workflow       TEXT NOT NULL,
    workflow_path  TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'pending'
                   CHECK(status IN ('pending','running','success','failed','skipped','canceled','timed_out')),
    backend        TEXT NOT NULL DEFAULT 'local' CHECK(backend IN ('ansible','local')),
    params_json    TEXT NOT NULL DEFAULT '{}' CHECK(params_json::jsonb IS NOT NULL),
    created_at     TEXT NOT NULL,
    started_at     TEXT,
    finished_at    TEXT,
    duration_ms    INTEGER CHECK(duration_ms IS NULL OR duration_ms >= 0),
    message        TEXT NOT NULL DEFAULT '',
    request_id     TEXT,
    workflow_rev   TEXT NOT NULL DEFAULT '',
    workflow_sha256 TEXT NOT NULL DEFAULT '',
    auto_approve   INTEGER NOT NULL DEFAULT 1 CHECK(auto_approve IN (0,1)),
    actor          TEXT NOT NULL DEFAULT '',
    actor_id       TEXT NOT NULL DEFAULT '',
    actor_source   TEXT NOT NULL DEFAULT '',
    -- Scheduling state: how far the run got, which process is driving it, and the two
    -- requests that used to live only in memory (cancel / timeout).
    phase          TEXT NOT NULL DEFAULT 'created'
                   CHECK(phase IN ('created','prepared','executing','finalizing','finished')),
    owner          TEXT NOT NULL DEFAULT '',
    lease_until    TEXT NOT NULL DEFAULT '',
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
    timed_out      INTEGER NOT NULL DEFAULT 0 CHECK(timed_out IN (0,1)),
    -- Insertion order. The run list pages with `seq < cursor`, which is why it exists instead
    -- of `created_at`: ISO strings with offsets only sort by time within one zone, and a
    -- server that changes zone used to skip rows across a page boundary.
    seq            BIGINT GENERATED BY DEFAULT AS IDENTITY
)""",
    """CREATE TABLE stage_runs (
    id          TEXT PRIMARY KEY,
    run_id      TEXT NOT NULL,
    name        TEXT NOT NULL,
    display     TEXT NOT NULL DEFAULT '',
    position    INTEGER NOT NULL CHECK(position >= 0),
    status      TEXT NOT NULL DEFAULT 'pending'
                CHECK(status IN ('pending','running','success','failed','skipped','canceled','timed_out','manual')),
    started_at  TEXT,
    finished_at TEXT,
    duration_ms INTEGER CHECK(duration_ms IS NULL OR duration_ms >= 0),
    message     TEXT NOT NULL DEFAULT '',
    UNIQUE(run_id, id),
    UNIQUE(run_id, name),
    UNIQUE(run_id, position),
    FOREIGN KEY(run_id) REFERENCES runs(id) ON DELETE CASCADE
)""",
    """CREATE TABLE step_runs (
    id          TEXT PRIMARY KEY,
    run_id      TEXT NOT NULL,
    stage_id    TEXT NOT NULL,
    name        TEXT NOT NULL,
    module      TEXT NOT NULL DEFAULT '',
    args_json   TEXT NOT NULL DEFAULT '{}' CHECK(args_json::jsonb IS NOT NULL),
    position    INTEGER NOT NULL CHECK(position >= 0),
    status      TEXT NOT NULL DEFAULT 'pending'
                CHECK(status IN ('pending','running','success','failed','skipped','canceled','timed_out','manual')),
    backend     TEXT CHECK(backend IS NULL OR backend IN ('ansible','local')),
    attempt     INTEGER NOT NULL DEFAULT 1 CHECK(attempt >= 1),
    rc          INTEGER,
    changed     INTEGER CHECK(changed IS NULL OR changed IN (0,1)),
    started_at  TEXT,
    finished_at TEXT,
    duration_ms INTEGER CHECK(duration_ms IS NULL OR duration_ms >= 0),
    stdout      TEXT NOT NULL DEFAULT '',
    stderr      TEXT NOT NULL DEFAULT '',
    result_json TEXT CHECK(result_json IS NULL OR result_json::jsonb IS NOT NULL),
    message     TEXT NOT NULL DEFAULT '',
    -- Approval gate and execution lease. `status='manual'` means "waiting for a person"; these
    -- columns are what the scheduler reads instead of a thread parked on a condition variable.
    gate_deadline TEXT NOT NULL DEFAULT '',
    approved_at   TEXT NOT NULL DEFAULT '',
    approved_by   TEXT NOT NULL DEFAULT '',
    owner         TEXT NOT NULL DEFAULT '',
    lease_until   TEXT NOT NULL DEFAULT '',
    UNIQUE(run_id, id),
    UNIQUE(stage_id, name),
    UNIQUE(stage_id, position),
    FOREIGN KEY(run_id, stage_id) REFERENCES stage_runs(run_id, id) ON DELETE CASCADE
)""",
    """CREATE TABLE run_contexts (
    id         TEXT PRIMARY KEY,
    run_id     TEXT NOT NULL,
    scope      TEXT NOT NULL CHECK(scope IN ('var','step','input')),
    key        TEXT NOT NULL,
    stage      TEXT NOT NULL DEFAULT '',
    step       TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL DEFAULT ''
               CHECK(status IN ('','success','failed','skipped','canceled','ignored')),
    seq        INTEGER NOT NULL,
    value_json TEXT NOT NULL DEFAULT 'null' CHECK(value_json::jsonb IS NOT NULL),
    updated_at TEXT NOT NULL,
    FOREIGN KEY(run_id) REFERENCES runs(id) ON DELETE CASCADE
)""",
    """CREATE TABLE artifacts (
    id          TEXT PRIMARY KEY,
    run_id      TEXT NOT NULL,
    stage_id    TEXT,
    step_id     TEXT,
    name        TEXT NOT NULL,
    rel_path    TEXT NOT NULL,
    size        BIGINT NOT NULL DEFAULT 0 CHECK(size >= 0),
    sha256      TEXT,
    kind        TEXT NOT NULL DEFAULT 'binary'
                CHECK(kind IN ('text','image','archive','binary')),
    created_at  TEXT NOT NULL,
    UNIQUE(run_id, rel_path),
    FOREIGN KEY(run_id) REFERENCES runs(id) ON DELETE CASCADE,
    FOREIGN KEY(run_id, stage_id) REFERENCES stage_runs(run_id, id) ON DELETE CASCADE,
    FOREIGN KEY(run_id, step_id) REFERENCES step_runs(run_id, id) ON DELETE CASCADE
)""",
    """CREATE TABLE step_reports (
    run_id      TEXT NOT NULL,
    stage_id    TEXT NOT NULL,
    step_id     TEXT NOT NULL DEFAULT '',
    summary     TEXT NOT NULL DEFAULT '',
    fields_json TEXT NOT NULL DEFAULT '[]' CHECK(fields_json::jsonb IS NOT NULL),
    updated_at  TEXT NOT NULL,
    PRIMARY KEY(run_id, stage_id, step_id),
    FOREIGN KEY(run_id)           REFERENCES runs(id)                ON DELETE CASCADE,
    FOREIGN KEY(run_id, stage_id) REFERENCES stage_runs(run_id, id)  ON DELETE CASCADE
)""",
    """CREATE TABLE audit_logs (
    id             BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    created_at     TEXT NOT NULL,
    request_id     TEXT NOT NULL DEFAULT '',
    actor          TEXT NOT NULL DEFAULT '',
    action         TEXT NOT NULL,
    target_type    TEXT NOT NULL DEFAULT '',
    target_id      TEXT,
    client_ip      TEXT,
    outcome        TEXT NOT NULL CHECK(outcome IN ('success','denied','failure')),
    details_json   TEXT NOT NULL DEFAULT '{}' CHECK(details_json::jsonb IS NOT NULL),
    application_id TEXT NOT NULL DEFAULT 'default'
)""",
    """CREATE TABLE releases (
    id            TEXT PRIMARY KEY,
    component     TEXT NOT NULL,
    version       TEXT NOT NULL,
    env           TEXT NOT NULL DEFAULT 'default',
    workflow      TEXT NOT NULL,
    workflow_path TEXT NOT NULL DEFAULT '',
    run_id        TEXT UNIQUE,
    status        TEXT NOT NULL DEFAULT 'pending'
                  CHECK(status IN ('pending','running','success','failed','skipped','canceled','timed_out')),
    message       TEXT NOT NULL DEFAULT '',
    params_json   TEXT NOT NULL DEFAULT '{}' CHECK(params_json::jsonb IS NOT NULL),
    stage_total   INTEGER NOT NULL DEFAULT 0 CHECK(stage_total >= 0),
    stage_done    INTEGER NOT NULL DEFAULT 0 CHECK(stage_done >= 0),
    created_at    TEXT NOT NULL,
    finished_at   TEXT,
    duration_ms   INTEGER CHECK(duration_ms IS NULL OR duration_ms >= 0),
    created_by    TEXT NOT NULL DEFAULT '',
    request_id    TEXT,
    application_id TEXT NOT NULL DEFAULT 'default',
    -- Same reason as `runs.seq`: "the newest release of this component" cannot be answered by
    -- `created_at` (microsecond collisions) or `id` (random hex), and PostgreSQL has no rowid.
    seq           BIGINT GENERATED BY DEFAULT AS IDENTITY,
    FOREIGN KEY(run_id) REFERENCES runs(id) ON DELETE SET NULL
)""",
    """CREATE TABLE schedules (
    id             TEXT PRIMARY KEY,
    application_id TEXT NOT NULL,
    name           TEXT NOT NULL,
    enabled        INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
    kind           TEXT NOT NULL DEFAULT 'release' CHECK(kind IN ('release','run')),
    component      TEXT NOT NULL DEFAULT '',
    pipeline       TEXT NOT NULL DEFAULT '',
    pipeline_id    TEXT NOT NULL DEFAULT '',
    version_mode   TEXT NOT NULL DEFAULT 'patch' CHECK(version_mode IN ('patch','fixed')),
    version        TEXT NOT NULL DEFAULT '',
    workflow       TEXT NOT NULL DEFAULT '',
    workflow_path  TEXT NOT NULL DEFAULT '',
    params_json    TEXT NOT NULL DEFAULT '{}',
    cron           TEXT NOT NULL,
    next_run_at    TEXT NOT NULL DEFAULT '',
    last_run_at    TEXT NOT NULL DEFAULT '',
    last_run_id    TEXT NOT NULL DEFAULT '',
    last_status    TEXT NOT NULL DEFAULT '',
    last_error     TEXT NOT NULL DEFAULT '',
    created_by     TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    CHECK(kind != 'release' OR component != '')
)""",
    """CREATE TABLE workflow_templates (
    id          TEXT PRIMARY KEY,
    scope_key   TEXT NOT NULL DEFAULT 'global',
    name        TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    version     INTEGER NOT NULL DEFAULT 1,
    enabled     INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
    enforcement TEXT NOT NULL DEFAULT 'off' CHECK(enforcement IN ('off','warn','block')),
    rules_json  TEXT NOT NULL DEFAULT '[]',
    created_by  TEXT NOT NULL DEFAULT '',
    updated_by  TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    UNIQUE (scope_key)
)""",
]

_INDEXES: List[str] = [
    "CREATE INDEX idx_app_clients_app ON application_clients(application_id, created_at)",
    "CREATE INDEX idx_app_members_user ON application_members(user_id)",
    "CREATE INDEX idx_member_roles_role ON application_member_roles(application_id, role)",
    "CREATE INDEX idx_schedules_app ON schedules(application_id, created_at)",
    "CREATE INDEX idx_schedules_due ON schedules(enabled, next_run_at)",
    "CREATE INDEX idx_user_sessions_expires ON user_sessions(expires_at)",
    "CREATE INDEX idx_user_sessions_user ON user_sessions(user_id)",
    "CREATE INDEX idx_wf_templates_scope ON workflow_templates(scope_key)",
    "CREATE INDEX ix_artifacts_run_created ON artifacts(run_id, created_at DESC)",
    "CREATE INDEX ix_audit_action_created ON audit_logs(action, created_at DESC)",
    "CREATE INDEX ix_audit_app_id ON audit_logs(application_id, id DESC)",
    "CREATE INDEX ix_audit_created ON audit_logs(created_at DESC, id DESC)",
    "CREATE INDEX ix_credential_types_created ON credential_types(created_at DESC, id DESC)",
    "CREATE INDEX ix_credential_types_kind_created ON credential_types(kind, created_at DESC)",
    "CREATE INDEX ix_credentials_app_created"
    " ON credentials(application_id, created_at DESC, id DESC)",
    "CREATE INDEX ix_credentials_created ON credentials(created_at DESC, id DESC)",
    "CREATE INDEX ix_credentials_type ON credentials(type_id)",
    "CREATE INDEX ix_credentials_type_name ON credentials(type_name)",
    # "Latest release of this component" and the ledger's component filter, in one index:
    # `seq` is monotonic per insert, so it orders exactly like `created_at` without ties.
    "CREATE INDEX ix_releases_app_component_seq"
    " ON releases(application_id, component, seq DESC)",
    "CREATE INDEX ix_releases_component_created ON releases(component, created_at DESC)",
    "CREATE INDEX ix_releases_created ON releases(created_at DESC, id DESC)",
    "CREATE INDEX ix_releases_env_created ON releases(env, created_at DESC)",
    "CREATE INDEX ix_releases_status_created ON releases(status, created_at DESC)",
    "CREATE INDEX ix_run_contexts_flat ON run_contexts(run_id, key, seq DESC)",
    "CREATE INDEX ix_run_contexts_stage ON run_contexts(run_id, stage, step)",
    "CREATE INDEX ix_runs_app_created ON runs(application_id, created_at DESC)",
    "CREATE INDEX ix_runs_app_seq ON runs(application_id, seq DESC)",
    "CREATE INDEX ix_runs_created ON runs(created_at DESC, id DESC)",
    "CREATE INDEX ix_runs_status ON runs(status)",
    "CREATE INDEX ix_runs_workflow_created ON runs(workflow, created_at DESC)",
    # The scheduler's hot query -- "which runs are alive and unowned (or lease lapsed)" -- and
    # the expired-approval scan. Both replace a polling thread.
    "CREATE INDEX idx_runs_sched ON runs(status, lease_until)",
    "CREATE INDEX idx_steps_gate ON step_runs(status, gate_deadline)",
    "CREATE INDEX ix_stages_run_position ON stage_runs(run_id, position)",
    "CREATE INDEX ix_steps_run_status ON step_runs(run_id, status)",
    "CREATE INDEX ix_steps_stage_position ON step_runs(stage_id, position)",
    "CREATE INDEX idx_step_reports_run ON step_reports(run_id)",
    "CREATE INDEX idx_components_app ON components(application_id, name)",
    "CREATE INDEX idx_component_pipelines_pos ON component_pipelines(component_id, position)",
    "CREATE INDEX idx_ledger_cols_app_pos ON release_ledger_columns(application_id, position)",
    "CREATE UNIQUE INDEX ux_run_contexts_slot"
    " ON run_contexts(run_id, scope, stage, step, key)",
]

_DDL: List[str] = _TABLES + _INDEXES

CHECKSUM_SOURCE = "\n".join(_DDL)


def upgrade(conn: "Connection", settings: Settings) -> None:  # noqa: ARG001
    """Run the DDL in order, inside the migration transaction."""
    for statement in _DDL:
        conn.execute(statement)
