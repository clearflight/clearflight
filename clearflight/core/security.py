"""Security and governance: optional API token, path allowlist, quota and rate limiting.

Design principles:
- Allow everything when CLEARFLIGHT_AUTH_TOKEN is not configured (local dev / POC experience)
- When a token is configured, require `Authorization: Bearer <token>`, compared in
  constant time
- Every "path supplied by the user" must fall inside safe_roots, or resolve relative to a
  run workspace
- Quota: concurrent runs, queue length; rate limiting: requests per client per minute
"""
from __future__ import annotations

import hmac
import threading
import time
from collections import deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Deque, Dict, List, Optional, Tuple

from .config import Settings, get_settings


class SecurityError(Exception):
    """Security check failed."""

    def __init__(self, message: str, code: str = "forbidden", status: int = 403):
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class Principal:
    """Identity of the current request.

    **In-app roles are not a property of a person**: `app_roles` maps "person x
    application", and `app_role` is the role in the application of the current request
    (filled in by middleware once the application is resolved).

    System level has a single boolean: `is_system_admin` -- whether the caller can manage
    system-wide policies and system-level resources. It is not a superset of app roles;
    the two never imply each other: a system administrator need not be a member of an
    app first, and an app admin does not automatically gain system rights.

    source:
      - `session`   user login session
      - `token`    operational CLEARFLIGHT_AUTH_TOKEN (cross-tenant, equivalent to admin of every app)
      - `anonymous` zero-config mode when the database has no users (also cross-tenant)

    `authenticated=False` can only be the last one.
    """

    username: str
    user_id: str = ""
    source: str = "anonymous"
    authenticated: bool = False
    app_role: str = ""                      # role in the current app, "" = not a member
    app_roles: Dict[str, str] = field(default_factory=dict)   # app_id -> role
    client_id: str = ""                     # client_id when source=client (for audit)
    is_operator: bool = False               # token / anonymous: skip member checks
    is_system_admin: bool = False           # person: can manage system-wide policies and resources

    @property
    def skips_secret(self) -> bool:
        """Whether to skip application access key validation.

        Operational tokens and API clients skip it: they are credentials themselves, and
        requiring an app access key too would force automation scripts to carry two layers
        of secrets. Zero-config anonymous is cross-tenant but is "not an identity" --
        letting it skip the key would leave every app that has a key wide open on an empty
        database.
        """
        return self.source in ("token", "client")

    @property
    def skips_tenant(self) -> bool:
        """Can see across applications.

        Three kinds: operational token (machine), zero-config anonymous (owner of an empty
        database), system administrator (person). Do **not** use this to mean "has more
        permissions" -- write access inside an app is still decided by membership.
        """
        return self.is_operator or self.is_system_admin

    @property
    def role(self) -> str:
        """Compatibility for old call sites: equivalent to the role in the current app."""
        return self.app_role

    @property
    def is_admin(self) -> bool:
        """Administrator in the current app (always true for cross-tenant channels)."""
        return self.skips_tenant or self.app_role == "admin"

    @property
    def can_create_app(self) -> bool:
        """Can create a new app <=> is admin in any app.

        A system administrator can of course create one too (allowed since v0.2), but the
        create-app permission was **not** tightened: any app admin can still create one,
        so upgrades do not break existing workflows.
        """
        return self.skips_tenant or "admin" in self.app_roles.values()

    def for_app(self, app_id: str) -> "Principal":
        """Bind the identity to an application: fill app_role. Empty when not a member."""
        if self.skips_tenant:
            role = "admin"
        else:
            role = self.app_roles.get(app_id, "")
        return replace(self, app_role=role)


# ------------------------------------------------------------------ authentication


def auth_required(settings: Optional[Settings] = None) -> bool:
    return bool((settings or get_settings()).auth_token)


def check_token(authorization: Optional[str], settings: Optional[Settings] = None) -> str:
    """Validate a Bearer token and return the actor name. Returns anonymous when auth is
    not enabled.

    Raises SecurityError(401) on failure.
    """
    settings = settings or get_settings()
    if not settings.auth_token:
        return "anonymous"
    if not authorization:
        raise SecurityError("Missing Authorization header", "unauthorized", 401)
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise SecurityError("Authorization must be Bearer <token>", "unauthorized", 401)
    if not hmac.compare_digest(token.strip(), settings.auth_token):
        raise SecurityError("Invalid token", "unauthorized", 401)
    return "token"


def check_app_secret(provided: Optional[str], expected: str) -> None:
    """Validate the application access key (tenant boundary).

    - expected empty: this application has no key, allow (backward compatible with local/POC).
    - expected set: a matching key must be provided, compared in constant time;
      raises 403 on failure.
    """
    if not expected:
        return
    if not provided or not hmac.compare_digest(provided.strip(), expected):
        raise SecurityError("Application access key missing or invalid", "tenant_forbidden", 403)


# ------------------------------------------------------------------ paths


class PathPolicy:
    """Path allowlist validation.

    - `within(path)`: a (possibly relative) path, once resolved, must fall inside a safe root
    - `under(base, rel)`: rel, once resolved, must still be inside base (blocks ../ traversal)
    """

    def __init__(self, settings: Optional[Settings] = None):
        self.settings = settings or get_settings()

    def roots(self) -> List[Path]:
        return [Path(r).resolve() for r in self.settings.safe_roots()]

    def within(self, path: str | Path, *, must_exist: bool = False,
               label: str = "path") -> Path:
        raw = Path(str(path)).expanduser()
        target = raw.resolve() if raw.is_absolute() else (Path.cwd() / raw).resolve()
        for root in self.roots():
            if target == root or root in target.parents:
                if must_exist and not target.exists():
                    raise SecurityError(f"{label} not found: {target}", "not_found", 404)
                return target
        raise SecurityError(
            f"{label} is outside the allowed range: {target} "
            f"(allowed roots: {', '.join(str(r) for r in self.roots())})"
        )

    @staticmethod
    def under(base: str | Path, rel: str, *, label: str = "path") -> Path:
        base_p = Path(base).resolve()
        target = (base_p / rel).resolve()
        if target != base_p and base_p not in target.parents:
            raise SecurityError(f"{label} traversal: {rel}")
        return target

    def workflow_file(self, path: str) -> Path:
        """workflow YAML: must exist, fall inside the allowlist, and have a valid extension."""
        p = self.within(path, must_exist=True, label="workflow file")
        if p.suffix.lower() not in (".yml", ".yaml"):
            raise SecurityError(f"workflow file must be .yml/.yaml: {p}", "bad_request", 400)
        return p


# ------------------------------------------------------------------ quota and rate limiting


class Quota:
    """Concurrency/queue quota. The actual concurrency count comes from the repository so
    counts do not drift after a restart."""

    def __init__(self, settings: Optional[Settings] = None):
        self.settings = settings or get_settings()

    def check_new_run(self, active: int) -> None:
        if active >= self.settings.max_active_runs:
            raise SecurityError(
                f"Concurrent runs have reached the limit {self.settings.max_active_runs}, "
                "try again later",
                "quota_exceeded", 429,
            )

    def check_queue(self, queued: int) -> None:
        if queued >= self.settings.queue_max:
            raise SecurityError(
                f"Wait queue is full ({self.settings.queue_max}), try again later",
                "queue_full", 429,
            )


class RateLimiter:
    """Sliding-window rate limiting: N requests per client per minute (600 by default;
    the caller decides whether it applies only to write operations)."""

    def __init__(self, limit: int = 600, window: float = 60.0):
        self.limit = max(1, limit)
        self.window = window
        self._hits: Dict[str, Deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, key: str) -> Tuple[bool, int]:
        now = time.monotonic()
        with self._lock:
            bucket = self._hits.setdefault(key, deque())
            while bucket and now - bucket[0] > self.window:
                bucket.popleft()
            if len(bucket) >= self.limit:
                return False, len(bucket)
            bucket.append(now)
            return True, len(bucket)

    def enforce(self, key: str) -> None:
        ok, used = self.check(key)
        if not ok:
            raise SecurityError(
                f"Too many requests ({used}/{self.limit} per {int(self.window)} seconds)",
                "rate_limited", 429,
            )

    def reset(self) -> None:
        """Clear all counter buckets. For ops troubleshooting (recover right after an
        accidental rate limit) and tests."""
        with self._lock:
            self._hits.clear()

    def sweep(self, max_idle: float = 600.0) -> int:
        """Drop long-idle buckets to avoid a memory leak."""
        now = time.monotonic()
        with self._lock:
            stale = [k for k, v in self._hits.items()
                     if not v or now - v[-1] > max_idle]
            for k in stale:
                self._hits.pop(k, None)
            return len(stale)


# ------------------------------------------------------------------ input validation


def safe_run_id(value: str, what: str = "run") -> str:
    """Normalise a short hex resource id taken from the URL path.

    The character check exists so that a path parameter can never reach the filesystem
    (`..`, `/`, a NUL, an absolute path). What it must not do is turn "there is no such
    thing" into "your request is malformed": a value that cannot be one of our ids also
    cannot name an existing resource, so the answer is **404 not_found**.

    That distinction is not cosmetic - clients branch on the status class. 400 says "fix
    your request", 404 says "it is not here"; retry and alerting policies ride on it, and
    a mistyped link is not a broken client (BB-215-03). `what` keeps the message honest
    for releases, which share the id shape but were being reported as `run_id`.
    """
    v = (value or "").strip()
    if not v or len(v) > 64 or any(c not in "0123456789abcdefABCDEF-" for c in v):
        raise SecurityError(f"No such {what}: {value!r}", "not_found", 404)
    return v
