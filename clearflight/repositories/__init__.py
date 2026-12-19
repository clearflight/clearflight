"""Aggregate entry point for the repository layer: one Repositories object holds all repositories.

Usage:
    repos = bootstrap()          # once at process start: build pool + run migrations
    repos.runs.create(...)
"""
from __future__ import annotations

import threading
from typing import Optional

from ..core.config import Settings, get_settings
from ..core.db import ConnectionPool, migrate
from .applications import ApplicationRepository
from .artifacts import ArtifactRepository
from .audit import AuditRepository
from .clients import ClientRepository
from .components import ComponentRepository
from .component_templates import ComponentTemplateRepository
from .contexts import ContextRepository
from .controls import ControlRepository
from .credentials import CredentialRepository, CredentialTypeRepository
from .ledger_templates import LedgerTemplateRepository
from .logs import LogRepository
from .members import MemberRepository
from .releases import LedgerColumnRepository, ReleaseRepository
from .roles import RoleRepository
from .runs import RunRepository, StageRepository, StepRepository
from .schedules import ScheduleRepository
from .step_reports import StepReportRepository
from .users import UserRepository

__all__ = [
    "Repositories", "get_repositories", "reset_repositories", "bootstrap", "get_pool",
    "RunRepository", "StageRepository", "StepRepository",
    "ArtifactRepository", "AuditRepository", "ReleaseRepository",
    "LedgerColumnRepository", "StepReportRepository",
    "CredentialRepository", "CredentialTypeRepository", "ContextRepository",
    "ApplicationRepository", "UserRepository", "MemberRepository",
    "ControlRepository", "ClientRepository", "ScheduleRepository",
    "RoleRepository", "ComponentRepository", "ComponentTemplateRepository",
    "LedgerTemplateRepository", "LogRepository",
]

_lock = threading.Lock()
_repos: Optional["Repositories"] = None
_pool: Optional[ConnectionPool] = None


class Repositories:
    def __init__(self, pool: ConnectionPool, settings: Optional[Settings] = None):
        self.pool = pool
        self.settings = settings or get_settings()
        self.runs = RunRepository(pool)
        self.stages = StageRepository(pool)
        self.steps = StepRepository(pool)
        self.artifacts = ArtifactRepository(pool, self.settings)
        self.audit = AuditRepository(pool)
        self.releases = ReleaseRepository(pool)
        self.ledger_columns = LedgerColumnRepository(pool)
        self.step_reports = StepReportRepository(pool)
        self.logs = LogRepository(pool)
        self.credential_types = CredentialTypeRepository(pool)
        self.credentials = CredentialRepository(pool)
        self.contexts = ContextRepository(pool)
        self.applications = ApplicationRepository(pool)
        self.users = UserRepository(pool)
        self.members = MemberRepository(pool)
        self.controls = ControlRepository(pool)
        self.clients = ClientRepository(pool)
        self.schedules = ScheduleRepository(pool)
        self.roles = RoleRepository(pool)
        self.components = ComponentRepository(pool)
        self.component_templates = ComponentTemplateRepository(pool)
        self.ledger_templates = LedgerTemplateRepository(pool)


def ensure_default_app(repos: "Repositories") -> None:
    """Seed the `default` application and its two built-in roles when the DB is empty.

    This is not a "migration": applications and roles are **data**, not schema. Doing it in
    bootstrap keeps it idempotent and self-healing, and avoids duplicating the role text in
    the schema creation scripts.
    """
    try:
        if repos.applications.get("default") is None:
            repos.applications.create("default", "default", created_by="system")
        repos.roles.ensure_builtin("default")
    except Exception as exc:      # freshly created app/role tables must not block startup here
        from ..core.logging import get_logger

        get_logger("clearflight.repositories").warning(
            "Failed to initialize default application: %s", exc)


def bootstrap(settings: Optional[Settings] = None, pool_size: int = 0) -> "Repositories":
    """Build pool -> run migrations -> seed default application -> return repository aggregate."""
    global _repos, _pool
    settings = settings or get_settings()
    settings.ensure_dirs()
    with _lock:
        if _repos is not None and _pool is not None and _pool.dsn == settings.db_url:
            return _repos
        if _pool is not None:
            _pool.close()
        # Refuse to start when a key file exists but cannot be used: silently generating a
        # new key would make every stored credential undecryptable. Checked before touching
        # the pool so the failure is a clean startup error, not a half-initialized service.
        from ..core import crypto

        crypto.verify_key_file(settings)
        pool = ConnectionPool(settings.db_url, pool_size=pool_size or settings.db_pool_size,
                              connect_timeout=settings.db_connect_timeout)
        applied = migrate(pool, settings)
        if applied:
            pool.maintain()
        _pool, _repos = pool, Repositories(pool, settings)
        ensure_default_app(_repos)
        return _repos


def get_repositories() -> "Repositories":
    if _repos is None:
        return bootstrap()
    return _repos


def get_pool() -> Optional[ConnectionPool]:
    return _pool


def reset_repositories() -> None:
    global _repos, _pool
    with _lock:
        if _pool is not None:
            _pool.close()
        _pool, _repos = None, None
