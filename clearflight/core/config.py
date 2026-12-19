"""Runtime configuration: environment variables + config.yaml, reloadable
(no longer fixed at import time).

Precedence: **environment variables > config.yaml > built-in defaults**
(see the `config_file` module).

Every field uses `default_factory` because a dataclass scalar default is
evaluated once at import time, which means `reload_settings()` would still get
the old value -- we hit this pitfall on `stage_parallel_default`, so now all
fields use factory functions.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

from . import config_file as cf
from . import hostenv

ROOT = Path(__file__).resolve().parent.parent.parent
WEB_DIR = ROOT / "web"
# Reference material only: nothing scans this directory at runtime, and no example is installed
# into an application automatically. Copy the file you want into that application's workflow
# directory (or your own git repository) to use it.
EXAMPLES_DIR = ROOT / "examples"
MODULES_DIR = ROOT / "modules"

_log = logging.getLogger("clearflight.config")
_warned_unknown = False
_warned_legacy_env = False

#: The 2.8.x names. 2.9.0 reads neither of them, and that is exactly the hazard: a site that
#: upgrades without touching its env file connects to a different (empty) database and a
#: service that looks perfectly healthy. The prefix exists only so the startup check below can
#: *name* what it is looking for.
LEGACY_ENV_PREFIX = "AF_"

#: Where the service looks for PostgreSQL when `CLEARFLIGHT_DB_URL` is not set. Local socket,
#: database named after the service -- the `install.sh` default, and what a developer gets from
#: `createdb clearflight`.
DEFAULT_DB_URL = "postgresql://127.0.0.1:5432/clearflight"


def _env(name: str, default: str = "") -> str:
    """Read an environment variable only (kept for the few cases not using yaml)."""
    return os.environ.get(name, default)


def _host() -> str:
    """CLEARFLIGHT_HOST > HOST > config.yaml > 127.0.0.1.

    Register first, read second: `unknown_keys()` runs in `Settings.__post_init__` and calls
    anything unregistered a typo. Returning early on an env var skips `cf.as_str()`, which is
    what normally registers the key -- so with `--host`/`PORT` set, a perfectly valid
    `server.host` in config.yaml was reported as unrecognized on every boot.
    """
    cf.register("server.host", "CLEARFLIGHT_HOST")
    for name in ("CLEARFLIGHT_HOST", "HOST"):
        raw = os.environ.get(name, "").strip()
        if raw:
            return raw
    return cf.as_str("server.host", "CLEARFLIGHT_HOST", "127.0.0.1")


def _port() -> int:
    """CLEARFLIGHT_PORT > PORT > config.yaml > 8899. Registration note: see `_host`."""
    cf.register("server.port", "CLEARFLIGHT_PORT")
    for name in ("CLEARFLIGHT_PORT", "PORT"):
        raw = os.environ.get(name, "").strip()
        if not raw:
            continue
        try:
            return int(raw)
        except ValueError:
            raise cf.ConfigError(
                f"Environment variable {name} must be an integer port, got {raw!r}") from None
    return cf.as_int("server.port", "CLEARFLIGHT_PORT", 8899)


def _log_dir() -> Path:
    """An empty string means "use data_dir/logs".

    Note we cannot express empty with `Path("")` -- that is `.` and would put
    logs in the current directory. We use `Path()` and detect it explicitly in
    `logs_dir`.
    """
    raw = cf.as_str("logging.log_dir", "CLEARFLIGHT_LOG_DIR", "").strip()
    return Path(raw).expanduser() if raw else Path()


@dataclass
class Settings:
    """Global settings. Call reload() after changing environment variables or config.yaml."""

    root: Path = ROOT

    # Data directory
    data_dir: Path = field(default_factory=lambda: cf.as_path(
        "paths.data_dir", "CLEARFLIGHT_DATA_DIR", ROOT / "var"))
    # Artifact object store: `local` (files under data_dir/runs/<run>/artifacts, the default)
    # or `gcs` (Google Cloud Storage; a local copy is kept as a read cache). GCS credentials
    # come from Application Default Credentials, never from this config.
    artifact_store: str = field(default_factory=lambda: cf.as_str(
        "storage.backend", "CLEARFLIGHT_ARTIFACT_STORE", "local").lower())
    gcs_bucket: str = field(default_factory=lambda: cf.as_str(
        "storage.gcs.bucket", "CLEARFLIGHT_GCS_BUCKET", ""))
    gcs_prefix: str = field(default_factory=lambda: cf.as_str(
        "storage.gcs.prefix", "CLEARFLIGHT_GCS_PREFIX", ""))
    # Multi-tenant: the current application (default is `default`). for_application()
    # derives a copy with an app-specific directory.
    app_id: str = "default"
    # Workflow scan directories. The default application keeps its own directory next to its
    # data, like every other application; `examples/` is documentation, not a live workflow dir.
    workflow_dirs: List[Path] = field(default_factory=lambda: cf.as_paths(
        "paths.workflow_dirs", "CLEARFLIGHT_WORKFLOW_DIRS", [ROOT / "var" / "workflows"]))
    # Custom module directories (modules/*.py|*.sh, scanned read-only and run on demand)
    module_dirs: List[Path] = field(default_factory=lambda: cf.as_paths(
        "paths.module_dirs", "CLEARFLIGHT_MODULE_DIRS", [MODULES_DIR]))

    # Which git hosts `clearflight_python_script` may fetch from (comma / space separated, `*.corp.com`
    # and `*` accepted, the literal `file` enables file:// for test instances).
    #
    # Empty means **nothing is allowed** -- the opposite of "no restriction". That module clones
    # third-party code and runs it; a fresh installation should not be able to do that just
    # because someone typed `module: clearflight_python_script`. The value is handed to the module process
    # as CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS: the local backend scrubs CLEARFLIGHT_* from
    # child envs, so a normal environment variable would never reach it.
    py_script_allowed_hosts: str = field(default_factory=lambda: cf.as_str(
        "modules.python_script.allowed_hosts", "CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS", ""))

    # The one git repository every `clearflight_python_script` step fetches from (the review
    # gate: users add scripts to this repository under normal code review, workflows only name
    # `ref` + `script`). Empty means no script step can run. Handed to the module process as
    # CLEARFLIGHT_PY_SCRIPT_REPO, like the allowlist above.
    py_script_repo: str = field(default_factory=lambda: cf.as_str(
        "modules.python_script.repo", "CLEARFLIGHT_PY_SCRIPT_REPO", ""))

    # Execution
    backend: str = field(default_factory=lambda: cf.as_str(
        "execution.backend", "CLEARFLIGHT_BACKEND", "auto").lower())
    max_active_runs: int = field(default_factory=lambda: cf.as_int(
        "execution.max_active_runs", "CLEARFLIGHT_MAX_ACTIVE_RUNS", 8))
    max_parallel_steps: int = field(default_factory=lambda: cf.as_int(
        "execution.max_parallel_steps", "CLEARFLIGHT_MAX_PARALLEL_STEPS", 4))
    # Whether steps within a stage run in parallel by default (used when
    # `parallel` is not declared). Turning it off restores the old behavior of
    # existing workflows: serial in declaration order, downstream skipped on upstream failure.
    stage_parallel_default: bool = field(default_factory=lambda: cf.as_bool(
        "execution.stage_parallel_default", "CLEARFLIGHT_STAGE_PARALLEL_DEFAULT", True))
    queue_max: int = field(default_factory=lambda: cf.as_int(
        "execution.queue_max", "CLEARFLIGHT_QUEUE_MAX", 64))
    default_step_timeout: int = field(default_factory=lambda: cf.as_int(
        "execution.step_timeout", "CLEARFLIGHT_STEP_TIMEOUT", 600))
    # Wait timeout for the manual approval gate (trigger=manual), in seconds:
    # 0 = wait forever until explicitly triggered or cancelled
    manual_gate_timeout: int = field(default_factory=lambda: cf.as_int(
        "execution.manual_gate_timeout", "CLEARFLIGHT_MANUAL_GATE_TIMEOUT", 0))
    max_output_bytes: int = field(default_factory=lambda: cf.as_int(
        "execution.max_output_bytes", "CLEARFLIGHT_MAX_OUTPUT_BYTES", 1024 * 1024))

    # Timeout (seconds) for a single clone/fetch of a workflow's git source
    workflow_sync_timeout: int = field(default_factory=lambda: cf.as_int(
        "execution.workflow_sync_timeout", "CLEARFLIGHT_WORKFLOW_SYNC_TIMEOUT", 300))

    # Privilege drop for execution (lightweight CI posture): step subprocesses are
    # forced down to a low-privilege user, arbitrary commands may not run as root,
    # and sudo/su privilege escalation is blocked. When CLEARFLIGHT_RUN_USER is empty or
    # "root" we also force the default clearflight-runner (no root escape hatch).
    demote: bool = field(default_factory=lambda: cf.as_bool(
        "execution.demote", "CLEARFLIGHT_DEMOTE", True))
    run_user: str = field(default_factory=lambda: cf.as_str(
        "execution.run_user", "CLEARFLIGHT_RUN_USER", "clearflight-runner"))
    run_group: str = field(default_factory=lambda: cf.as_str(
        "execution.run_group", "CLEARFLIGHT_RUN_GROUP", ""))
    # Per-application UID: each application gets a database-assigned system account
    # (`cf-<app_id>`, UID 2,000,000-2,999,999) and its steps run as that UID. Workspaces,
    # artifacts and temporary credentials stay owned by the application's UID, so another
    # application cannot read them. Same-app concurrent runs still share one UID; this is
    # tenant isolation, not a sandbox. `run_user` remains the shared read-only runtime group
    # (`/opt/clearflight`, modules, .venv) and the fallback identity when this is false.
    app_uid_isolation: bool = field(default_factory=lambda: cf.as_bool(
        "execution.app_uid_isolation", "CLEARFLIGHT_APP_UID_ISOLATION", True))
    # UID range for per-application accounts. The defaults avoid system accounts and normal
    # login users and fit signed 32-bit ids; the database sequence created by migration 0012
    # uses these values on a fresh database. Change only before first start (or recreate the
    # sequence) -- existing accounts keep their allocated UID.
    app_uid_min: int = field(default_factory=lambda: cf.as_int(
        "execution.app_uid_min", "CLEARFLIGHT_APP_UID_MIN", 2_000_000))
    app_uid_max: int = field(default_factory=lambda: cf.as_int(
        "execution.app_uid_max", "CLEARFLIGHT_APP_UID_MAX", 2_999_999))
    # How often each instance reconciles local `cf-<app_id>` accounts against
    # `applications.runner_uid` (seconds). Startup runs one pass before the scheduler starts,
    # then the background thread repeats it; `0` disables reconciliation (accounts are then
    # only created lazily before an application's first run, and stale ones are never swept).
    app_uid_reconcile_interval: int = field(default_factory=lambda: cf.as_int(
        "execution.app_uid_reconcile_interval",
        "CLEARFLIGHT_APP_UID_RECONCILE_INTERVAL", 60))
    # Whether to write /etc/sudoers.d NOPASSWD for the demoted user. Default
    # false: sudo privilege escalation is disallowed.
    configure_sudo: bool = field(default_factory=lambda: cf.as_bool(
        "execution.run_sudo", "CLEARFLIGHT_RUN_SUDO", False))

    # Extra host environment variables passed through to steps (both backends).
    #
    # A step only gets the basics needed for a command to run (PATH / HOME / LANG /
    # proxies / CA) and inherits nothing else -- the service process environment often holds
    # CLEARFLIGHT_DB_URL / CLEARFLIGHT_SECRET_KEY / CLEARFLIGHT_AUTH_TOKEN / cloud provider
    # keys, and inheriting it once hands them to any workflow (`env | sort > env.txt` plus
    # `artifacts:` turns them into an artifact). Declare business variables such as
    # AWS_PROFILE / JAVA_HOME explicitly:
    #   CLEARFLIGHT_ENV_PASSTHROUGH=AWS_PROFILE,JAVA_HOME
    # Note: the CLEARFLIGHT_ prefix is a platform-reserved namespace and is never passed
    # through even when named explicitly (see core/child_env.py).
    env_passthrough: List[str] = field(default_factory=lambda: [
        item.strip()
        for item in cf.as_str("execution.env_passthrough",
                              "CLEARFLIGHT_ENV_PASSTHROUGH", "").split(",")
        if item.strip()])

    # Server
    # PORT is a common generic port variable on PaaS / containers, used as a fallback for CLEARFLIGHT_PORT
    host: str = field(default_factory=_host)
    port: int = field(default_factory=_port)
    # All requests are allowed when unset; once set, Authorization: Bearer <token> is required
    auth_token: str = field(default_factory=lambda: cf.as_str(
        "server.auth_token", "CLEARFLIGHT_AUTH_TOKEN", ""))
    # Master key for encryption of credentials at rest: either a Fernet key or any
    # passphrase (the passphrase is derived via PBKDF2)
    secret_key: str = field(default_factory=lambda: cf.as_str(
        "server.secret_key", "CLEARFLIGHT_SECRET_KEY", ""))
    # Signing key for application API client tokens (`cfc1.`). Independent of the credential
    # master key on purpose: a missing credential key (plain mode, no cryptography installed)
    # must never degrade token signatures to a public constant. Left empty, a random key is
    # generated and written next to `secret.key`; multi-replica deployments must set this
    # explicitly so every instance accepts the same tokens.
    client_token_key: str = field(default_factory=lambda: cf.as_str(
        "server.client_token_key", "CLEARFLIGHT_CLIENT_TOKEN_KEY", ""))

    # Logging and retention policy
    log_dir: Path = field(default_factory=lambda: _log_dir())
    log_rotate_bytes: int = field(default_factory=lambda: cf.as_int(
        "logging.rotate_bytes", "CLEARFLIGHT_LOG_ROTATE_BYTES", 10 * 1024 * 1024))
    log_rotate_count: int = field(default_factory=lambda: cf.as_int(
        "logging.rotate_count", "CLEARFLIGHT_LOG_ROTATE_COUNT", 5))
    run_log_rotate_bytes: int = field(default_factory=lambda: cf.as_int(
        "logging.run_rotate_bytes", "CLEARFLIGHT_RUN_LOG_ROTATE_BYTES", 10 * 1024 * 1024))
    run_log_rotate_count: int = field(default_factory=lambda: cf.as_int(
        "logging.run_rotate_count", "CLEARFLIGHT_RUN_LOG_ROTATE_COUNT", 5))
    retention_days: int = field(default_factory=lambda: cf.as_int(
        "logging.retention_days", "CLEARFLIGHT_RETENTION_DAYS", 14))
    retention_max_runs: int = field(default_factory=lambda: cf.as_int(
        "logging.retention_max_runs", "CLEARFLIGHT_RETENTION_MAX_RUNS", 200))
    cleanup_enabled: bool = field(default_factory=lambda: cf.as_bool(
        "logging.cleanup_enabled", "CLEARFLIGHT_CLEANUP_ENABLED", True))
    cleanup_interval_hours: int = field(default_factory=lambda: cf.as_int(
        "logging.cleanup_interval_hours", "CLEARFLIGHT_CLEANUP_INTERVAL_HOURS", 24))

    # Database
    #: PostgreSQL DSN, e.g. `postgresql://clearflight:secret@db.host:5432/clearflight`.
    #: Also settable as `database.url` in config.yaml.
    db_url: str = field(default_factory=lambda: cf.as_str(
        "database.url", "CLEARFLIGHT_DB_URL", DEFAULT_DB_URL))
    db_pool_size: int = field(default_factory=lambda: cf.as_int(
        "database.pool_size", "CLEARFLIGHT_DB_POOL_SIZE", 8))
    db_connect_timeout: int = field(default_factory=lambda: cf.as_int(
        "database.connect_timeout", "CLEARFLIGHT_DB_CONNECT_TIMEOUT", 10))

    # Notification egress (P1-2): global fallback channel applied to every workflow;
    # a workflow can still declare its own top-level `notify:` (the two are merged)
    notify_on: str = field(default_factory=lambda: cf.as_str(
        "notify.when", "CLEARFLIGHT_NOTIFY_ON", "failure"))
    notify_webhook: str = field(default_factory=lambda: cf.as_str(
        "notify.webhook", "CLEARFLIGHT_NOTIFY_WEBHOOK", ""))
    notify_smtp_host: str = field(default_factory=lambda: cf.as_str(
        "notify.smtp.host", "CLEARFLIGHT_NOTIFY_SMTP_HOST", ""))
    notify_smtp_port: int = field(default_factory=lambda: cf.as_int(
        "notify.smtp.port", "CLEARFLIGHT_NOTIFY_SMTP_PORT", 587))
    notify_smtp_user: str = field(default_factory=lambda: cf.as_str(
        "notify.smtp.user", "CLEARFLIGHT_NOTIFY_SMTP_USER", ""))
    notify_smtp_password: str = field(default_factory=lambda: cf.as_str(
        "notify.smtp.password", "CLEARFLIGHT_NOTIFY_SMTP_PASSWORD", ""))
    notify_smtp_from: str = field(default_factory=lambda: cf.as_str(
        "notify.smtp.from", "CLEARFLIGHT_NOTIFY_SMTP_FROM", ""))
    notify_smtp_tls: bool = field(default_factory=lambda: cf.as_bool(
        "notify.smtp.tls", "CLEARFLIGHT_NOTIFY_SMTP_TLS", True))
    notify_smtp_timeout: int = field(default_factory=lambda: cf.as_int(
        "notify.smtp.timeout", "CLEARFLIGHT_NOTIFY_SMTP_TIMEOUT", 10))
    notify_email_to: str = field(default_factory=lambda: cf.as_str(
        "notify.email_to", "CLEARFLIGHT_NOTIFY_EMAIL_TO", ""))
    notify_subject_prefix: str = field(default_factory=lambda: cf.as_str(
        "notify.subject_prefix", "CLEARFLIGHT_NOTIFY_SUBJECT_PREFIX", "[clearflight]"))
    #: Allow webhook notifications to reach private / loopback / link-local addresses.
    #: Off by default: out-of-the-box the notifier cannot read cloud metadata or probe the
    #: local subnet. Turn on only for on-premises deployments whose webhook is internal.
    notify_allow_private: bool = field(default_factory=lambda: cf.as_bool(
        "notify.allow_private", "CLEARFLIGHT_NOTIFY_ALLOW_PRIVATE", False))

    # Reverse proxy: when enabled, rate limiting and audit use the first hop of
    # X-Forwarded-For as the client IP. Off by default -- without a trusted proxy
    # anyone can forge this header, which effectively disables rate limiting.
    trust_proxy: bool = field(default_factory=lambda: cf.as_bool(
        "security.trust_proxy", "CLEARFLIGHT_TRUST_PROXY", False))

    # Who may put this app in a frame. The app itself is a normal page, so the answer is
    # "'self'" -- third-party sites must not be able to clickjack it. Some hosting platforms
    # embed the app in their own preview panel and strip X-Frame-Options to make that work;
    # in that case widen this to the platform origin, e.g.
    # "'self' https://panel.example.com". A bare `*` is **ignored** (see
    # `csp_frame_ancestors`): it means "any site may frame us", which is the same as no
    # clickjacking protection at all, and it silently cancelled the "'self'" next to it in
    # the 2.3.0 deployment.
    frame_ancestors: str = field(default_factory=lambda: cf.as_str(
        "security.frame_ancestors", "CLEARFLIGHT_FRAME_ANCESTORS", "'self'"))

    # Browser origins allowed to call the API from another site. Empty by default, which
    # means "same origin only": the UI is served by this same service, so nothing needs
    # CORS. Earlier versions answered `*` whenever no operator token was configured, and
    # reflected the caller's Origin -- harmless while credentials stayed off, one line away
    # from being a cross-site data leak the day somebody enabled them. List exact origins
    # here (comma separated) if an external dashboard really has to call the API.
    cors_origins: str = field(default_factory=lambda: cf.as_str(
        "security.cors_origins", "CLEARFLIGHT_CORS_ORIGINS", ""))

    # CSRF double-submit is the real check from 2.4.0: the page sends back the `clearflight_csrf`
    # cookie value, which is per-session and unreadable by another site. The historical
    # constant `X-ClearFlight-CSRF: 1` is still accepted while this is true, because machine clients
    # and integrations written against 2.3 and earlier send it. Set to 0 once they all send
    # the cookie value; the constant then stops working.
    csrf_legacy_constant: bool = field(default_factory=lambda: cf.as_bool(
        "security.csrf_legacy_constant", "CLEARFLIGHT_CSRF_LEGACY_CONSTANT", True))

    # Schedule trigger: when off, due schedules are not triggered (manual
    # "run now" still works). In multi-replica deployments only one process **may**
    # enable it: the claim mechanism catches most double fires, but two schedulers
    # racing on the same tick is not something to rely on.
    scheduler_enabled: bool = field(default_factory=lambda: cf.as_bool(
        "execution.scheduler_enabled", "CLEARFLIGHT_SCHEDULER_ENABLED", True))
    # Check interval (seconds): 20 seconds means triggers can be up to 20 seconds
    # late. Lowering it increases idle queries.
    scheduler_interval: int = field(default_factory=lambda: cf.as_int(
        "execution.scheduler_interval", "CLEARFLIGHT_SCHEDULER_INTERVAL", 20))

    # Master switch for the release policy (Control). On by default, but the
    # template default tier is off, so upgrade behavior is unchanged; set 0 to
    # bypass in an emergency (e.g. a bad template blocking every release).
    policy_enforce: bool = field(default_factory=lambda: cf.as_bool(
        "security.policy_enforce", "CLEARFLIGHT_POLICY_ENFORCE", True))

    # Security: all file reads and writes must stay within these roots
    trusted_roots: List[Path] = field(default_factory=lambda: cf.as_paths(
        "paths.trusted_roots", "CLEARFLIGHT_TRUSTED_ROOTS", []))

    #: Problems found while checking the config file itself (2.16.7). Populated in
    #: `__post_init__`; surfaced to operators through `/system/info`. Empty is the normal case.
    config_warnings: List[str] = field(default_factory=list)

    # ---------------------------------------------------------------- derived paths

    @property
    def runs_dir(self) -> Path:
        return self.data_dir / "runs"

    @property
    def workspaces_dir(self) -> Path:
        return self.data_dir / "workspaces"

    @property
    def trash_dir(self) -> Path:
        return self.data_dir / "trash"

    @property
    def logs_dir(self) -> Path:
        # str(Path()) is ".", so checking for an empty string alone is not enough
        return self.log_dir if str(self.log_dir) not in ("", ".") else self.data_dir / "logs"

    def run_dir(self, run_id: str) -> Path:
        return self.runs_dir / run_id

    def artifacts_dir(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "artifacts"

    def workspace_dir(self, run_id: str) -> Path:
        return self.workspaces_dir / run_id

    @property
    def secret_key_path(self) -> Path:
        """On-disk location of the credential encryption key (used when CLEARFLIGHT_SECRET_KEY
        is not set)."""
        return self.data_dir / "secret.key"

    @property
    def client_token_key_path(self) -> Path:
        """On-disk location of the client-token signing key (used when
        CLEARFLIGHT_CLIENT_TOKEN_KEY is not set)."""
        return self.data_dir / "client_token.key"

    def credentials_dir(self, run_id: str) -> Path:
        """Per-run temporary credential file directory (0700); cleaned up with the run directory."""
        return self.run_dir(run_id) / "credentials"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.runs_dir, self.workspaces_dir, self.logs_dir):
            d.mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------------- multi-tenant

    @property
    def apps_dir(self) -> Path:
        return self.data_dir / "apps"

    def app_dir(self, app_id: str) -> Path:
        return self.apps_dir / app_id

    def for_application(self, app_id: str) -> "Settings":
        """Derive a settings copy pointing at the given application directory
        (sharing the same database).

        `default` uses the configured directories directly (`CLEARFLIGHT_WORKFLOW_DIRS` /
        the repo's `examples/`); other apps point at `data_dir/apps/<app_id>/workflows`;
        modules and the database remain global. Components live only in the database, so
        there is no per-app component directory any more.
        """
        if not app_id or app_id == "default":
            return self
        import copy

        s = copy.copy(self)
        s.app_id = app_id
        base = self.app_dir(app_id)
        s.workflow_dirs = [base / "workflows"]
        return s

    @property
    def demote_enabled(self) -> bool:
        """Whether privilege drop is enabled: CLEARFLIGHT_DEMOTE=true and started as root
        (required for setuid/useradd).

        A non-root start cannot drop privileges, so it keeps the current identity
        (already non-root, hence safe). Windows has no equivalent and always answers False --
        `os.geteuid` does not exist there, and steps run as the account that started the
        service (see `install.bat`, which says so before it installs anything).
        """
        return self.demote and hostenv.can_demote()

    @property
    def effective_run_user(self) -> str:
        """Effective run user: when run_user is empty or "root", fall back to clearflight-runner
        (root is banned)."""
        name = (self.run_user or "").strip()
        if not name or name == "root":
            return "clearflight-runner"
        return name

    def safe_roots(self) -> List[Path]:
        """Root directories allowed for reads and writes (data dir + workflow dirs +
        project root)."""
        roots = list(self.trusted_roots) + [
            self.data_dir, *self.workflow_dirs, *self.module_dirs, self.root]
        seen, out = set(), []
        for r in roots:
            rp = str(r)
            if rp not in seen:
                seen.add(rp)
                out.append(r)
        return out

    def public_dict(self) -> dict:
        """Settings that are safe to expose to the frontend."""
        mode = cf.file_mode()
        return {
            "backend": self.backend,
            "max_active_runs": self.max_active_runs,
            "max_parallel_steps": self.max_parallel_steps,
            "stage_parallel_default": self.stage_parallel_default,
            "queue_max": self.queue_max,
            "default_step_timeout": self.default_step_timeout,
            "retention_days": self.retention_days,
            "retention_max_runs": self.retention_max_runs,
            "cleanup_enabled": self.cleanup_enabled,
            "auth_required": bool(self.auth_token),
            "credential_secret_configured": bool(self.secret_key),
            "data_dir": str(self.data_dir),
            "workflow_dirs": [str(d) for d in self.workflow_dirs],
            "module_dirs": [str(d) for d in self.module_dirs],
            # Which file the values above came from, how readable it is, and whether it
            # contains a secret that could not be protected (2.16.7). Operators need this to
            # answer "why can a step read my database password".
            "config_file": str(cf.config_path()),
            "config_file_mode": f"{mode:04o}" if mode is not None else None,
            "config_warnings": list(self.config_warnings),
        }

    def cors_origin_list(self) -> List[str]:
        """Explicit origins allowed to call the API cross-origin (empty = same origin only)."""
        raw = str(getattr(self, "cors_origins", "") or "").replace(";", " ").replace(",", " ")
        return [o.strip().rstrip("/") for o in raw.split() if o.strip()]

    def csp_frame_ancestors(self) -> str:
        """The `frame-ancestors` value actually sent, with wildcards removed.

        `*` (and `http:` / `https:` / `file:`) admit every site or every site of a scheme,
        which makes clickjacking protection meaningless -- and, worse, `'self' *` reads as
        "only ourselves" to a human while the browser obeys the wildcard. A deployment
        inherited exactly that value from an environment variable, so the header looked
        present while doing nothing. Never send it: drop the token, keep what is explicit,
        and fall back to `'self'` when nothing is left.
        """
        raw = str(getattr(self, "frame_ancestors", "") or "").strip()
        keep = []
        for token in raw.replace(",", " ").split():
            bare = token.strip("'\"").lower()
            if bare in {"*", "http:", "https:", "file:", "data:"}:
                continue
            keep.append(token)
        value = " ".join(keep).strip()
        if value.lower() in {"'none'", "none"}:
            # 'none' is the strictest explicit choice; keep it as written
            return value
        return value or "'self'"

    def __post_init__(self) -> None:
        """Warn once about misspelled keys in the config file -- silently ignoring
        them would make people think the setting took effect.

        Also checks whether the config file itself is readable by the sandbox user. That is
        not a typo, but it has the same failure mode: everything looks configured while a step
        can read the database password with `cat config.yaml`.
        """
        try:
            self.config_warnings = cf.harden_secrets()
        except Exception as exc:            # noqa: BLE001 - never block startup on a stat()
            self.config_warnings = []
            _log.debug("config permission check failed: %s", exc)
        for message in self.config_warnings:
            _log.warning("%s", message)
        if str(self.frame_ancestors or "").strip() != self.csp_frame_ancestors():
            _log.warning(
                "security.frame_ancestors=%r contains a wildcard and is being reduced to %r; "
                "list the exact origins that may frame this app instead",
                self.frame_ancestors, self.csp_frame_ancestors())
        global _warned_unknown
        if _warned_unknown:
            return
        _warned_unknown = True
        try:
            extra = cf.unknown_keys()
        except Exception:                  # a broken config file has its own error path
            extra = []
        if extra:
            _log.warning(
                "config.yaml has unrecognized settings (typos are ignored): %s",
                ", ".join(sorted(extra)))


_settings: Settings | None = None


def _warn_legacy_env() -> None:
    """Say it out loud when the process still carries `AF_*` variables.

    That is almost always "the env file was never migrated", and the consequence is silent: the
    service runs on defaults (a different data dir, a different secret key), so the operator sees
    an empty instance rather than an error. A warning in the log is the difference between a
    five-minute fix and a restore from backup.

    The warning is **not** suppressed by a partial migration any more. It used to be: setting
    `CLEARFLIGHT_SECRET_KEY` alone (the one line an operator adds when told "give the new version a
    key") silenced everything, including the fact that `AF_DATA_DIR` still pointed at the real
    database (2.9.3 review 🟡5). The message names the variables that decide which instance the
    process is about to serve.

    Note the check is about *presence*, not about values — the old variables are never read.
    """
    global _warned_legacy_env
    if _warned_legacy_env:
        return
    _warned_legacy_env = True
    legacy = sorted(k for k in os.environ if k.startswith(LEGACY_ENV_PREFIX))
    if not legacy:
        return
    # Built from the prefix constant on purpose: `test_rename_281` forbids the quoted legacy
    # names in this module, and that rule is right -- a literal here is how "read it as a setting"
    # sneaks back in. These are only ever *named*, never read.
    decisive = [k for k in (LEGACY_ENV_PREFIX + "DATA_DIR", LEGACY_ENV_PREFIX + "SECRET_KEY",
                            LEGACY_ENV_PREFIX + "AUTH_TOKEN") if k in os.environ]
    shown = ", ".join(legacy[:6]) + (" ..." if len(legacy) > 6 else "")
    hint = ""
    if os.environ.get("CLEARFLIGHT_DATA_DIR") or os.environ.get("CLEARFLIGHT_SECRET_KEY"):
        hint = (" A CLEARFLIGHT_* counterpart is set, so this process is using the new values -- "
                "make sure they point at the same data directory and key.")
    if decisive:
        hint += (f" {', '.join(decisive)} decide which instance this process serves and are "
                 "ignored under these names; rename them or set the CLEARFLIGHT_* equivalent.")
    _log.warning(
        "%d %s* environment variable(s) are set, but 2.9 only reads CLEARFLIGHT_*: %s.%s "
        "See docs/UPGRADE.md; the old names will not come back.",
        len(legacy), LEGACY_ENV_PREFIX, shown, hint)


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _warn_legacy_env()
        _settings = Settings()
    return _settings


def reload_settings() -> Settings:
    """Re-read environment variables and config.yaml (cache is invalidated by mtime,
    here we force a re-read)."""
    global _settings
    cf.load(force=True)
    _warn_legacy_env()
    _settings = Settings()
    return _settings


def set_settings(s: Settings) -> None:
    global _settings
    _settings = s


#: Values of these keys must never appear in terminals / logs / screenshots
def __getattr__(name: str):
    """Lazily export `settings`.

    Assigning `settings = get_settings()` at module top level would read the config
    file at **import time**: with a bad config even importing this module would raise and
    the friendly error message would never get a chance to run. PEP 562's
    module-level `__getattr__` keeps `from clearflight.core.config import settings` working
    while constructing it only when actually used.
    """
    if name == "settings":
        return get_settings()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
